import pytest
from kombu import Connection

from opentakserver.functions import rabbitmq_url


@pytest.mark.parametrize("password", ["guest", "p@ss:w/rd", "hash#and?query%", "spaces and+plus"])
def test_rabbitmq_url_credentials_round_trip(password):
    config = {
        "OTS_RABBITMQ_USERNAME": "ots",
        "OTS_RABBITMQ_PASSWORD": password,
        "OTS_RABBITMQ_SERVER_ADDRESS": "rabbitmq",
    }
    conn = Connection(rabbitmq_url(config))
    assert (conn.userid, conn.password, conn.hostname) == ("ots", password, "rabbitmq")
