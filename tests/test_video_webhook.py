import json
from types import SimpleNamespace

import pytest
import sqlalchemy.exc
from flask import Flask
from flask_security.models import fsqla_v3 as fsqla

import opentakserver.app  # noqa: F401
from opentakserver.extensions import db

try:
    fsqla.FsModels.set_db_info(db)
except sqlalchemy.exc.InvalidRequestError:
    pass  # Another test module already did it

from opentakserver.blueprints.ots_api import mediamtx_api  # noqa: E402
from opentakserver.models.VideoStream import VideoStream  # noqa: E402

MEDIAMTX = "http://mediamtx/v3/"


@pytest.fixture
def client(tmp_path):
    app = Flask(__name__)
    app.config.update(
        SQLALCHEMY_DATABASE_URI=f"sqlite:///{tmp_path}/ots.db",
        SQLALCHEMY_ENGINE_OPTIONS={"plugins": []},  # geoalchemy2 needs SpatiaLite on SQLite
        OTS_MEDIAMTX_TOKEN="token",
        OTS_MEDIAMTX_API_ADDRESS="http://mediamtx",
    )
    db.init_app(app)
    app.register_blueprint(mediamtx_api.mediamtx_api_blueprint)
    with app.app_context():
        VideoStream.__table__.create(db.engine)
        # cot_parser adds the streams it finds in CoTs without mediamtx_settings
        db.session.add(VideoStream(path="drone"))
        db.session.add(VideoStream(path="office", mediamtx_settings=json.dumps({"record": True})))
        db.session.commit()
        yield app.test_client()
        db.session.remove()
        db.engine.dispose()


@pytest.fixture
def sent(monkeypatch):
    """The requests that would go to MediaMTX's API"""
    calls = []

    def method(name):
        def send(url, json=None):
            calls.append((name, url.removeprefix(MEDIAMTX), json))
            return SimpleNamespace(status_code=200, text="", json=lambda: {"items": []})

        return send

    fake = SimpleNamespace(get=method("GET"), post=method("POST"), patch=method("PATCH"))
    monkeypatch.setattr(mediamtx_api, "requests", fake)
    return calls


def webhook(client, **args):
    return client.get("/api/mediamtx/webhook", query_string={"token": "token", **args})


def test_init_adds_streams_without_settings(client, sent):
    response = webhook(client, event="init", rtsp_port="8554", path="startup")
    assert response.status_code == 200
    assert sent == [
        ("POST", "config/paths/add/drone", {}),
        ("POST", "config/paths/add/office", {"record": True}),
        ("GET", "paths/list", None),
    ]


@pytest.mark.parametrize("path, settings", [("drone", {}), ("office", {"record": True})])
def test_notready_patches_the_path(client, sent, path, settings):
    response = webhook(
        client,
        event="notready",
        rtsp_port="8554",
        path=path,
        query="",
        source_type="rtspSession",
        source_id="1",
    )
    assert response.status_code == 200
    assert sent == [("PATCH", f"config/paths/patch/{path}", settings)]
