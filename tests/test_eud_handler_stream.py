from unittest.mock import MagicMock

from opentakserver.eud_handler.EudHandler import EudHandler

AUTH = '<auth><cot username="tëst" password="secret"/></auth>'


def event(uid):
    return f'<event version="2.0" uid="{uid}" type="a-n-G"><detail/></event>'


def receive(chunks):
    """Run handle() on a connection that returns the chunks and return the messages it handled."""
    handler = EudHandler.__new__(EudHandler)
    handler.request = MagicMock()
    handler.request.recv.side_effect = [*chunks, b""]
    handled = []
    handler.handle_cot = handled.append
    handler.handle_auth = handled.append
    handler.close_connection = MagicMock()
    handler.handle()
    handler.close_connection.assert_called_once()
    return handled


def test_event_split_after_a_complete_one():
    first, second = event("test-1"), event("test-2")
    half = len(second) // 2
    assert receive([(first + second[:half]).encode(), second[half:].encode()]) == [first, second]


def test_stream_can_be_split_anywhere():
    messages = [AUTH, event("første"), event("test-2")]
    stream = "".join(messages).encode()
    for i in range(1, len(stream)):
        assert receive([stream[:i], stream[i:]]) == messages, f"split at byte {i}"


def test_stream_received_one_byte_at_a_time():
    messages = [AUTH, event("første"), event("test-2")]
    stream = "".join(messages).encode()
    assert receive([bytes([b]) for b in stream]) == messages


def test_malformed_event_does_not_drop_the_next_ones():
    malformed = '<event uid="broken"><detail></event>'
    stream = event("test-1") + malformed + event("test-2") + event("test-3")
    assert receive([stream.encode()]) == [event("test-1"), event("test-2"), event("test-3")]
