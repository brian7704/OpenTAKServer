import asyncio
from types import SimpleNamespace

import pytest

from opentakserver.fed_client import fed_daemon
from opentakserver.proto import fig_pb2


def make_daemon():
    daemon = fed_daemon.FedDaemon.__new__(fed_daemon.FedDaemon)
    daemon.shutdown = False
    daemon.send_queue = asyncio.Queue()
    daemon.server_serving = asyncio.Event()
    return daemon


@pytest.mark.parametrize("send_headers", [True, False])
def test_event_stream_startup_with_empty_queue(monkeypatch, send_headers):
    async def run():
        daemon = make_daemon()
        daemon.server_serving.set()
        received = []
        calls = []

        class Stream:
            def __init__(self, events):
                self.events = events
                self.cancelled = False

            async def initial_metadata(self):
                if not send_headers:
                    await anext(self.events)

            def cancel(self):
                self.cancelled = True

        def open_stream(events):
            stream = Stream(events)
            calls.append(stream)
            return stream

        daemon.stub = SimpleNamespace(ServerEventStream=open_stream)
        if not send_headers:
            with pytest.raises(TimeoutError, match="event stream did not acknowledge"):
                await daemon.open_event_stream()
            assert calls[0].cancelled
            return

        await daemon.open_event_stream()
        for name in ("first", "second"):
            await daemon.server_event_stream(
                daemon.stub, fig_pb2.FederatedEvent(federateGroups=[name])
            )
        for _ in range(2):
            received.append(await asyncio.wait_for(anext(calls[0].events), 1))

        assert len(calls) == 1
        assert [list(event.federateGroups) for event in received] == [["first"], ["second"]]

    monkeypatch.setattr(fed_daemon.FedDaemon, "event_stream_startup_timeout", 0.01)
    asyncio.run(run())


@pytest.mark.parametrize("groups", [[], ["__ANON__"]])
def test_serving_update_with_or_without_groups(groups):
    daemon = make_daemon()
    update = fig_pb2.FederateGroups(federateGroups=groups)
    update.streamUpdate.status = fig_pb2.ServerHealth.SERVING

    assert daemon.is_server_status_only(update) is (not groups)
    assert daemon.server_serving.is_set()
