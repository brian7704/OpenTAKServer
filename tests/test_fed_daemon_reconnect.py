import asyncio
import sys
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from opentakserver.fed_client import fed_daemon


class Execed(Exception):
    pass


@pytest.fixture
def run(monkeypatch):
    """Run fed_daemon.main() once with a connection that fails or ends immediately."""
    calls = {"sleeps": [], "exec": None, "started": 0}

    def execv(executable, argv):
        calls["exec"] = argv
        raise Execed()

    def start(daemon, connection_id):
        daemon.healthy_since = calls.get("healthy_since")
        calls["started"] += 1
        raise ConnectionError("unreachable")

    monkeypatch.setattr(fed_daemon.FedDaemon, "__init__", start)
    monkeypatch.setattr(fed_daemon.time, "sleep", calls["sleeps"].append)
    monkeypatch.setattr(fed_daemon.os, "execv", execv)
    monkeypatch.setattr(fed_daemon, "lock_connection", lambda connection_id: None)

    def main(connection, retry=0, elapsed=0.0, healthy_since=None, lock=None):
        monkeypatch.setattr(fed_daemon, "enabled_connection", lambda daemon, cid: connection)
        if lock is not None:
            monkeypatch.setattr(fed_daemon, "lock_connection", lambda connection_id: lock)
        calls["healthy_since"] = healthy_since
        monkeypatch.setattr(fed_daemon.time, "monotonic", lambda: elapsed)
        monkeypatch.setattr(
            sys, "argv", ["fed_daemon", "--connection-id", "7", "--retry", str(retry)]
        )
        try:
            fed_daemon.main()
        except Execed:
            pass
        return calls

    return main


def connection(unlimited_retries=False, max_retries=3, reconnect_interval=30):
    return SimpleNamespace(
        display_name="remote",
        unlimited_retries=unlimited_retries,
        max_retries=max_retries,
        reconnect_interval=reconnect_interval,
    )


def retry_argument(calls):
    return int(calls["exec"][calls["exec"].index("--retry") + 1])


def test_a_failed_connection_waits_the_reconnect_interval_and_retries(run):
    calls = run(connection(reconnect_interval=30))
    assert calls["sleeps"] == [30]
    assert calls["exec"][1:4] == ["-m", "opentakserver.fed_client.fed_daemon", "--connection-id"]
    assert retry_argument(calls) == 1


def test_retries_stop_after_max_retries(run):
    calls = run(connection(max_retries=3), retry=3)
    assert calls["exec"] is None
    assert calls["sleeps"] == []


def test_unlimited_retries_keep_going(run):
    calls = run(connection(unlimited_retries=True, max_retries=3), retry=3)
    assert retry_argument(calls) == 4


def test_a_connection_that_stayed_up_starts_its_retries_over(run):
    calls = run(
        connection(max_retries=3, reconnect_interval=30), retry=3, elapsed=3600, healthy_since=100
    )
    assert retry_argument(calls) == 1


def test_a_disabled_or_deleted_connection_is_not_retried(run):
    calls = run(None)
    assert calls["exec"] is None
    assert calls["sleeps"] == []


def test_a_second_process_for_the_same_connection_exits(run):
    calls = run(connection(), lock=False)
    assert calls["started"] == 0
    assert calls["exec"] is None


@pytest.mark.skipif(fed_daemon.fcntl is None, reason="file locks are unavailable")
def test_the_connection_lock_admits_one_process(monkeypatch, tmp_path):
    monkeypatch.setattr(fed_daemon.tempfile, "gettempdir", lambda: str(tmp_path))
    first = fed_daemon.lock_connection(7)
    assert first
    assert fed_daemon.lock_connection(7) is False
    assert fed_daemon.lock_connection(8)
    first.close()
    assert fed_daemon.lock_connection(7)


@pytest.mark.parametrize("healthy_since", [None, 3595])
def test_a_long_failed_or_briefly_healthy_attempt_still_exhausts_retries(run, healthy_since):
    calls = run(connection(), retry=3, elapsed=3600, healthy_since=healthy_since)
    assert calls["exec"] is None
    assert calls["sleeps"] == []


def test_a_broker_open_error_ends_federation_startup(monkeypatch):
    from opentakserver.fed_client import RabbitMQAsyncClient as rabbitmq

    async def run():
        def open_connection(**callbacks):
            broker = object()
            asyncio.get_running_loop().call_soon(
                callbacks["on_open_error_callback"], broker, OSError("broker unavailable")
            )
            return broker

        monkeypatch.setattr(rabbitmq, "AsyncioConnection", open_connection)
        context = SimpleNamespace(
            app=SimpleNamespace(
                config={
                    "OTS_RABBITMQ_USERNAME": "test",
                    "OTS_RABBITMQ_PASSWORD": "test",
                    "OTS_RABBITMQ_SERVER_ADDRESS": "localhost",
                }
            )
        )
        client = rabbitmq.RabbitMQAsyncClient(context)
        with pytest.raises(ConnectionError, match="broker unavailable"):
            await client.connect()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("method", "rpc", "stream"),
    [
        ("server_fed_groups_stream", "ServerFederateGroupsStream", "server group"),
        ("client_event_stream", "ClientEventStream", "client event"),
    ],
)
def test_a_clean_stream_close_requests_reconnection(method, rpc, stream):
    async def closed_stream(_subscription):
        for event in ():
            yield event

    daemon = fed_daemon.FedDaemon.__new__(fed_daemon.FedDaemon)
    daemon.streams = []
    daemon.app = SimpleNamespace(app_context=nullcontext)
    stub = SimpleNamespace(**{rpc: closed_stream})
    with pytest.raises(ConnectionError, match=f"closed the {stream} stream"):
        asyncio.run(getattr(daemon, method)(stub, fed_daemon.fig_pb2.Subscription()))


def test_serving_health_response_starts_healthy_timer():
    daemon = fed_daemon.FedDaemon.__new__(fed_daemon.FedDaemon)
    daemon.shutdown = False
    daemon.healthy_since = None
    daemon.app = SimpleNamespace(config={"OTS_FEDERATION_HEALTHCHECK_INTERVAL": 0})
    status = []
    daemon.update_connection_status = lambda connected, error: status.append((connected, error))

    async def health_check(_request, timeout):
        daemon.shutdown = True
        return fed_daemon.fig_pb2.ServerHealth(status=fed_daemon.fig_pb2.ServerHealth.SERVING)

    asyncio.run(daemon.check_health(SimpleNamespace(HealthCheck=health_check)))
    assert daemon.healthy_since is not None
    assert status == [(True, None)]
