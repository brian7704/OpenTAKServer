import logging
from contextlib import nullcontext
from unittest.mock import MagicMock

from opentakserver.eud_handler.EudHandler import EudHandler


def test_deactivated_cert_user_is_disconnected(caplog):
    handler = EudHandler.__new__(EudHandler)  # skip __init__/socket setup
    handler.logger = logging.getLogger("test_eud_auth_deactivated")
    handler.is_ssl = True
    handler.is_authenticated = False
    handler.common_name = "alice"
    handler.close_connection = MagicMock()
    handler.app = MagicMock()
    handler.app.app_context.return_value = nullcontext()
    handler.app.security.datastore.find_user.return_value = MagicMock(
        username="alice", active=False
    )

    with caplog.at_level(logging.WARNING, logger="test_eud_auth_deactivated"):
        handler.handle_auth("")

    handler.close_connection.assert_called_once()
    assert "User alice is deactivated" in caplog.text
    assert handler.is_authenticated is False
