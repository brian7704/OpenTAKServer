from unittest import mock

import pytest
from werkzeug.datastructures import ImmutableMultiDict

# Models can only be imported after create_app() has set up Flask-Security,
# so the modules under test are imported inside the fixtures and tests.

BASE_FORM = {
    "display_name": "hub",
    "address": "fedhub.example.com",
    "port": 9102,
    "federate_id": 1,
}


def connection_from(app, extra):
    from opentakserver.forms.FederationConnectionForm import FederationConnectionForm
    from opentakserver.models.FederationConnection import FederationConnection

    with app.test_request_context():
        app.config["WTF_CSRF_ENABLED"] = False
        form = FederationConnectionForm(formdata=ImmutableMultiDict({**BASE_FORM, **extra}))
        assert form.validate(), form.errors
        connection = FederationConnection()
        connection.from_wtforms(form)
        return connection


def to_json(connection):
    federate = mock.Mock(to_json=mock.Mock(return_value={}))
    with mock.patch.object(type(connection), "federate", federate):
        return connection.to_json()


@pytest.mark.parametrize("extra", [{}, {"auth_token_type": ""}])
def test_auth_token_type_is_optional(app, extra):
    connection = connection_from(app, extra)
    assert connection.auth_token_type is None


def test_auth_token_type_is_upper_cased(app):
    connection = connection_from(app, {"auth_token_type": "automatic"})
    assert connection.auth_token_type == "AUTOMATIC"


def test_to_json_without_auth_token_type(app):
    connection = connection_from(app, {})
    assert to_json(connection)["auth_token_type"] is None


def test_to_json_with_auth_token_type(app):
    from opentakserver.models.FederationConnection import AuthTokenTypeEnum

    connection = connection_from(app, {})
    connection.auth_token_type = AuthTokenTypeEnum.MANUAL
    assert to_json(connection)["auth_token_type"] == "manual"


def test_start_fed_daemon_passes_connection_id(app):
    from opentakserver.blueprints.ots_api import federation_api

    with mock.patch.object(federation_api.subprocess, "Popen") as popen:
        federation_api.start_fed_daemon(7)
    args = popen.call_args.args[0]
    assert args[0].endswith("fed_daemon")
    assert args[1:] == ["--connection-id", "7"]
