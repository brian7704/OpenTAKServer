import logging
import os
import zipfile

import pytest
import yaml
from flask import Flask

from opentakserver.certificate_authority import CertificateAuthority
from opentakserver.functions import get_server_address, normalize_server_address


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("atak.1shepherd.org", "atak.1shepherd.org"),
        ("ATAK.1SHEPHERD.ORG", "atak.1shepherd.org"),
        ("  atak.1shepherd.org.  ", "atak.1shepherd.org"),
        ("localhost", "localhost"),
        ("192.168.1.50", "192.168.1.50"),
        ("2001:db8::1", "2001:db8::1"),
        ("[2001:db8::1]", "2001:db8::1"),
        ("[::1]:8089", "::1"),
        ("atak.1shepherd.org:8089", "atak.1shepherd.org"),
        ("https://atak.1shepherd.org:8443/", "atak.1shepherd.org"),
        ("http://atak.1shepherd.org", "atak.1shepherd.org"),
        ("ssl://atak.1shepherd.org:8089", "atak.1shepherd.org"),
        ("tcp://10.0.0.5:8088", "10.0.0.5"),
        (None, None),
        ("", None),
        ("   ", None),
    ],
)
def test_normalize_server_address_valid(raw, expected):
    assert normalize_server_address(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "bad host",
        "atak.1shepherd.org\nX-Injected: true",
        "atak.1shepherd.org<script>",
        "user@atak.1shepherd.org",
        "user:pass@atak.1shepherd.org",
        "atak.1shepherd.org/path",
        "http://atak.1shepherd.org?a=1",
        "http://atak.1shepherd.org#frag",
        "ftp://atak.1shepherd.org",
        "://atak.1shepherd.org",
        "atak.1shepherd.org:99999",
        "atak.1shepherd.org:notaport",
        "///",
        "http:///",
        "-invalid.example.com",
        "invalid-.example.com",
        123,
    ],
)
def test_normalize_server_address_invalid(raw):
    with pytest.raises(ValueError):
        normalize_server_address(raw)


def test_get_server_address_precedence():
    app = Flask(__name__)

    # Override beats config and request
    app.config["OTS_SERVER_ADDRESS"] = "config.1shepherd.org"
    with app.test_request_context(base_url="https://ots.1shepherd.org"):
        assert get_server_address("override.1shepherd.org", app.config) == "override.1shepherd.org"

    # Config beats request
    with app.test_request_context(base_url="https://ots.1shepherd.org"):
        assert get_server_address(None, app.config) == "config.1shepherd.org"
        assert get_server_address("   ", app.config) == "config.1shepherd.org"

    # Works outside request context when configured
    with app.app_context():
        assert get_server_address(config=app.config) == "config.1shepherd.org"

    # Unset config falls back to request hostname
    app.config["OTS_SERVER_ADDRESS"] = None
    with app.test_request_context(base_url="https://ots.1shepherd.org"):
        assert get_server_address(None, app.config) == "ots.1shepherd.org"

    # Empty string config falls back to request hostname
    app.config["OTS_SERVER_ADDRESS"] = ""
    with app.test_request_context(base_url="https://ots.1shepherd.org"):
        assert get_server_address(None, app.config) == "ots.1shepherd.org"

    # Invalid config value falls back to request hostname instead of crashing
    app.config["OTS_SERVER_ADDRESS"] = "not a valid host"
    with app.test_request_context(base_url="https://ots.1shepherd.org"):
        assert get_server_address(None, app.config) == "ots.1shepherd.org"

    # Invalid explicit override raises ValueError
    with app.test_request_context(base_url="https://ots.1shepherd.org"):
        with pytest.raises(ValueError):
            get_server_address("bad host!", app.config)

    # Outside both app and request context returns None
    assert get_server_address(config={}) is None

    # Explicit fallback_url works outside request context
    assert get_server_address(config={}, fallback_url="https://fallback.1shepherd.org:8443/") == (
        "fallback.1shepherd.org"
    )


def _prepare_dummy_ca(tmp_path, common_name="alice"):
    ca_dir = tmp_path / "ca"
    user_dir = ca_dir / "certs" / common_name
    user_dir.mkdir(parents=True)
    (ca_dir / "truststore-root.p12").write_bytes(b"dummy-truststore")
    (user_dir / f"{common_name}.p12").write_bytes(b"dummy-user-cert")
    return ca_dir, user_dir


def _extract_config_texts(user_dir, common_name="alice"):
    texts = {}
    config_zip = user_dir / f"{common_name}_CONFIG.zip"
    itak_zip = user_dir / f"{common_name}_CONFIG_iTAK.zip"

    with zipfile.ZipFile(config_zip) as outer:
        texts["outer_manifest"] = outer.read("MANIFEST/manifest.xml").decode("utf-8")
        inner_name = f"80b828699e074a239066d454a76284eb/{common_name}.zip"
        inner_path = user_dir / f"_inner_{common_name}.zip"
        inner_path.write_bytes(outer.read(inner_name))
        with zipfile.ZipFile(inner_path) as inner:
            texts["inner_manifest"] = inner.read("MANIFEST/manifest.xml").decode("utf-8")
            texts["preference"] = inner.read(
                "5c2bfcae3d98c9f4d262172df99ebac5/preference.pref"
            ).decode("utf-8")
        inner_path.unlink()

    with zipfile.ZipFile(itak_zip) as itak:
        texts["itak_pref"] = itak.read("config.pref").decode("utf-8")

    return texts


@pytest.mark.parametrize(
    "configured_address, override_address, expected_host, forbidden_host",
    [
        (None, None, "ots.1shepherd.org", None),
        ("atak.1shepherd.org", None, "atak.1shepherd.org", "ots.1shepherd.org"),
        ("atak.1shepherd.org", "custom.1shepherd.org", "custom.1shepherd.org", "ots.1shepherd.org"),
    ],
)
def test_generate_zip_uses_expected_server_address(
    tmp_path, monkeypatch, configured_address, override_address, expected_host, forbidden_host
):
    ca_dir, user_dir = _prepare_dummy_ca(tmp_path)
    app = Flask(__name__)
    app.config.update(
        OTS_CA_FOLDER=str(ca_dir),
        OTS_CA_PASSWORD="atakatak",
        OTS_MARTI_HTTPS_PORT=8443,
        OTS_SSL_STREAMING_PORT=8089,
        OTS_SERVER_ADDRESS=configured_address,
    )
    ca = CertificateAuthority(logging.getLogger("test"), app)

    orig_cwd = os.getcwd()
    try:
        with app.test_request_context(base_url="https://ots.1shepherd.org"):
            filenames = ca.generate_zip("alice", server_address=override_address)
    finally:
        os.chdir(orig_cwd)

    assert filenames == ["alice_CONFIG.zip", "alice_CONFIG_iTAK.zip"]
    texts = _extract_config_texts(user_dir)
    for key, content in texts.items():
        assert expected_host in content, f"{expected_host} missing from {key}"
        if forbidden_host:
            assert forbidden_host not in content, f"{forbidden_host} unexpectedly found in {key}"
            assert "atak.1shepherd.org" not in content or expected_host == "atak.1shepherd.org"

    assert f"OpenTAKServer_{expected_host}_CONFIG" in texts["outer_manifest"]
    assert f"OpenTAKServer_{expected_host}" in texts["inner_manifest"]
    assert f"{expected_host}:8089:ssl" in texts["preference"]
    assert f"https://{expected_host}:8443/api/packages" in texts["preference"]
    assert f"{expected_host}:8089:ssl" in texts["itak_pref"]
    assert f"OpenTAKServer_{expected_host}" in texts["itak_pref"]


def test_server_address_routes(tmp_path, monkeypatch):
    pytest.importorskip("bleach")
    pytest.importorskip("flask_babel")
    pytest.importorskip("flask_security")
    pytest.importorskip("sqlalchemy")
    pytest.importorskip("psutil")
    from opentakserver.blueprints.ots_api import api as ots_api

    ca_dir = tmp_path / "ca"
    ca_dir.mkdir()
    (ca_dir / "truststore-root.p12").write_bytes(b"truststore-bytes")
    config_file = tmp_path / "config.yml"
    config_file.write_text("OTS_SSL_STREAMING_PORT: 8089\n", encoding="utf-8")

    app = Flask(__name__)
    app.config.update(
        OTS_DATA_FOLDER=str(tmp_path),
        OTS_CA_FOLDER=str(ca_dir),
        OTS_SERVER_ADDRESS=None,
        OTS_MARTI_HTTPS_PORT=8443,
        OTS_SSL_STREAMING_PORT=8089,
    )

    monkeypatch.setattr(ots_api, "gettext", lambda msg, **kw: msg % kw if kw else msg)

    # GET falls back to request hostname when unset
    with app.test_request_context("/api/server_address", base_url="https://ots.1shepherd.org"):
        resp = ots_api.get_configured_server_address.__wrapped__()
        assert resp.get_json() == {
            "server_address": "ots.1shepherd.org",
            "configured_server_address": None,
            "marti_https_port": 8443,
            "ssl_streaming_port": 8089,
        }

    # PUT validates and persists to config.yml
    with app.test_request_context(
        "/api/server_address",
        method="PUT",
        base_url="https://ots.1shepherd.org",
        json={"server_address": "https://ATAK.1SHEPHERD.ORG:8443/"},
    ):
        resp, status = ots_api.set_configured_server_address.__wrapped__()
        assert status == 200
        assert resp.get_json()["server_address"] == "atak.1shepherd.org"
        assert resp.get_json()["configured_server_address"] == "atak.1shepherd.org"
        assert app.config["OTS_SERVER_ADDRESS"] == "atak.1shepherd.org"
        saved = yaml.safe_load(config_file.read_text(encoding="utf-8"))
        assert saved["OTS_SERVER_ADDRESS"] == "atak.1shepherd.org"

    # GET /api/itak_qr_string uses configured address
    with app.test_request_context("/api/itak_qr_string", base_url="https://ots.1shepherd.org"):
        assert (
            ots_api.get_settings.__wrapped__()
            == "OpenTAKServer_atak.1shepherd.org,atak.1shepherd.org,8089,SSL"
        )

    # GET /api/truststore uses configured address in download filename
    with app.test_request_context("/api/truststore", base_url="https://ots.1shepherd.org"):
        resp = ots_api.get_truststore()
        assert "truststore_root_atak.1shepherd.org.p12" in resp.headers.get("Content-Disposition", "")

    # PUT rejects invalid address
    with app.test_request_context(
        "/api/server_address",
        method="PUT",
        base_url="https://ots.1shepherd.org",
        json={"server_address": "invalid host!"},
    ):
        resp, status = ots_api.set_configured_server_address.__wrapped__()
        assert status == 400
        assert resp.get_json()["success"] is False
        assert app.config["OTS_SERVER_ADDRESS"] == "atak.1shepherd.org"

    # PUT rejects missing server_address key
    with app.test_request_context(
        "/api/server_address",
        method="PUT",
        base_url="https://ots.1shepherd.org",
        json={},
    ):
        resp, status = ots_api.set_configured_server_address.__wrapped__()
        assert status == 400

    # PUT clears configured address with empty string / null
    with app.test_request_context(
        "/api/server_address",
        method="PUT",
        base_url="https://ots.1shepherd.org",
        json={"server_address": ""},
    ):
        resp, status = ots_api.set_configured_server_address.__wrapped__()
        assert status == 200
        assert resp.get_json()["configured_server_address"] is None
        assert resp.get_json()["server_address"] == "ots.1shepherd.org"
        saved = yaml.safe_load(config_file.read_text(encoding="utf-8"))
        assert saved["OTS_SERVER_ADDRESS"] is None

    # GET /api/itak_qr_string falls back to request hostname once cleared
    with app.test_request_context("/api/itak_qr_string", base_url="https://ots.1shepherd.org"):
        assert (
            ots_api.get_settings.__wrapped__()
            == "OpenTAKServer_ots.1shepherd.org,ots.1shepherd.org,8089,SSL"
        )

    # POST /api/certificate rejects invalid server_address with 400
    with app.test_request_context(
        "/api/certificate",
        method="POST",
        base_url="https://ots.1shepherd.org",
        json={"username": "alice", "server_address": "bad host!"},
    ):
        resp, status = ots_api.certificate.__wrapped__()
        assert status == 400
        assert resp.get_json()["success"] is False
