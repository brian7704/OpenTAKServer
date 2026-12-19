import datetime

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from opentakserver.fed_client.tls import channel_options, tls_target_name


def ca_pem(common_name: str) -> bytes:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    return certificate.public_bytes(serialization.Encoding.PEM)


def test_ca_common_name_is_not_used_as_target_name():
    assert tls_target_name(ca_pem("Federation Hub CA"), "Federation Hub CA") is None
    assert channel_options(ca_pem("Federation Hub CA"), "Federation Hub CA") == ()


def test_ca_common_name_in_a_bundle_is_not_used_as_target_name():
    bundle = ca_pem("Root CA") + ca_pem("Intermediate CA")
    assert tls_target_name(bundle, "Intermediate CA") is None


def test_explicit_common_name_is_used_as_target_name():
    assert tls_target_name(ca_pem("Federation Hub CA"), "fedhub.example.com") == (
        "fedhub.example.com"
    )
    assert channel_options(ca_pem("Federation Hub CA"), "fedhub.example.com") == (
        ("grpc.ssl_target_name_override", "fedhub.example.com"),
    )


@pytest.mark.parametrize("common_name", [None, ""])
def test_missing_common_name_uses_address(common_name):
    assert tls_target_name(ca_pem("Federation Hub CA"), common_name) is None


def test_unparsable_certificate_keeps_common_name():
    assert tls_target_name(b"not a certificate", "fedhub.example.com") == "fedhub.example.com"
