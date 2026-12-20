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


def test_get_locale_prefers_session_language(locale_app):
    locale_app.secret_key = "test"
    with locale_app.test_request_context(headers={"Accept-Language": "*"}):
        session["language"] = "ja"
        assert str(babel_get_locale()) == "ja"


@pytest.mark.parametrize("tag, unavailable", [("zh-HK", "zh_Hant"), ("zh-SG", "zh_Hans")])
def test_get_locale_does_not_map_to_unconfigured_script(locale_app, tag, unavailable):
    locale_app.config["OTS_LANGUAGES"] = {
        key: language
        for key, language in locale_app.config["OTS_LANGUAGES"].items()
        if language["language_code"] != unavailable
    }
    with locale_app.test_request_context(headers={"Accept-Language": tag}):
        assert get_locale() is None
        assert str(babel_get_locale()) == "en"


def test_get_locale_prefers_configured_regional_locale(locale_app):
    locale_app.config["OTS_LANGUAGES"] = {
        **locale_app.config["OTS_LANGUAGES"],
        "HK": {"name": "繁體中文（香港）", "language_code": "zh_HK"},
    }
    with locale_app.test_request_context(headers={"Accept-Language": "zh-HK"}):
        assert get_locale() == "zh_HK"


def test_get_locale_respects_rejected_alias_with_wildcard(locale_app):
    locale_app.config["OTS_LANGUAGES"] = {
        "TW": locale_app.config["OTS_LANGUAGES"]["TW"],
        "US": locale_app.config["OTS_LANGUAGES"]["US"],
    }
    with locale_app.test_request_context(headers={"Accept-Language": "zh-HK;q=0, *;q=0.8"}):
        assert str(babel_get_locale()) == "en"


def test_get_locale_prefers_session_language_over_chinese_alias(locale_app):
    locale_app.secret_key = "test"
    with locale_app.test_request_context(headers={"Accept-Language": "zh-HK"}):
        session["language"] = "ja"
        assert str(babel_get_locale()) == "ja"


def test_get_locale_for_http_request(locale_app):
    @locale_app.get("/")
    def locale():
        return str(babel_get_locale())

    response = locale_app.test_client().get("/", headers={"Accept-Language": "zh-MO, en;q=0.5"})
    assert response.status_code == 200
    assert response.get_data(as_text=True) == "zh_Hant"
