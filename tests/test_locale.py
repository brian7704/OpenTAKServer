import pytest
from flask import Flask, session
from flask_babel import Babel
from flask_babel import get_locale as babel_get_locale

from opentakserver.app import get_locale
from opentakserver.defaultconfig import DefaultConfig


@pytest.fixture
def locale_app():
    app = Flask(__name__)
    app.config["OTS_LANGUAGES"] = DefaultConfig.OTS_LANGUAGES
    Babel(app, locale_selector=get_locale)
    return app


@pytest.mark.parametrize(
    "accept_language, expected",
    [
        ("*", "en"),
        ("da", "da"),
        ("ja,en;q=0.5", "ja"),
        ("de-DE,de;q=0.9", "de"),
        ("fr;q=0.1, *;q=0.5", "en"),
        ("pt-BR", "pt_BR"),
        ("zh-Hans", "zh_Hans"),
        ("xx", "en"),
        ("", "en"),
    ],
)
def test_get_locale_matches_accept_language(locale_app, accept_language, expected):
    with locale_app.test_request_context(headers={"Accept-Language": accept_language}):
        assert str(babel_get_locale()) == expected


def test_get_locale_prefers_session_language(locale_app):
    locale_app.secret_key = "test"
    with locale_app.test_request_context(headers={"Accept-Language": "*"}):
        session["language"] = "ja"
        assert str(babel_get_locale()) == "ja"
