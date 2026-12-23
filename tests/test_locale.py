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
        ("zh-Hant", "zh_Hant"),
        ("zh-TW", "zh_Hant"),
        ("zh-HK", "zh_Hant"),
        ("zh-MO", "zh_Hant"),
        ("zh-CN", "zh_Hans"),
        ("zh-SG", "zh_Hans"),
        ("ZH-hk", "zh_Hant"),
        ("en;q=0.4, zh-HK;q=0.9", "zh_Hant"),
        ("zh-HK;q=0.4, en;q=0.9", "en"),
        ("zh-HK;q=0, en;q=0.8", "en"),
        ("zh-CN;q=0.4, zh-TW;q=0.9", "zh_Hant"),
        ("zh-Hant;q=0.4, zh-SG;q=0.9", "zh_Hans"),
        ("xx", "en"),
        ("", "en"),
    ],
)
def test_get_locale_matches_accept_language(locale_app, accept_language, expected):
    with locale_app.test_request_context(headers={"Accept-Language": accept_language}):
        assert str(babel_get_locale()) == expected


@pytest.mark.parametrize("accept_language", ["*", "zh-HK"])
def test_get_locale_prefers_session_language(locale_app, accept_language):
    locale_app.secret_key = "test"
    with locale_app.test_request_context(headers={"Accept-Language": accept_language}):
        session["language"] = "ja"
        assert str(babel_get_locale()) == "ja"


@pytest.mark.parametrize(
    "header, configured, expected",
    [
        ("zh-HK", {"US": "en", "CN": "zh_Hans"}, None),
        ("zh-SG", {"US": "en", "TW": "zh_Hant"}, None),
        ("zh-HK", {"HK": "zh_HK", "TW": "zh_Hant"}, "zh_HK"),
        ("zh-HK;q=0, *;q=0.8", {"TW": "zh_Hant", "US": "en"}, "en"),
    ],
)
def test_get_locale_respects_configured_languages(locale_app, header, configured, expected):
    locale_app.config["OTS_LANGUAGES"] = {
        key: {"name": code, "language_code": code} for key, code in configured.items()
    }
    with locale_app.test_request_context(headers={"Accept-Language": header}):
        assert get_locale() == expected
        if expected is None:
            assert str(babel_get_locale()) == "en"


def test_get_locale_for_http_request(locale_app):
    @locale_app.get("/")
    def locale():
        return str(babel_get_locale())

    response = locale_app.test_client().get("/", headers={"Accept-Language": "zh-MO, en;q=0.5"})
    assert response.status_code == 200
    assert response.get_data(as_text=True) == "zh_Hant"
