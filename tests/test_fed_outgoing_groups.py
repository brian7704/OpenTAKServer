import pytest

from opentakserver.fed_client.groups import outgoing_federate_groups


def test_connection_without_groups_forwards_everything_without_groups():
    assert outgoing_federate_groups([], {"Blue"}) == []
    assert outgoing_federate_groups([], None) == []


def test_sender_outside_connection_groups_is_not_federated():
    assert outgoing_federate_groups(["FED"], {"Blue"}) is None


def test_event_is_labelled_with_shared_groups_only():
    assert outgoing_federate_groups(["FED", "Blue", "Red"], {"Blue", "Green", "FED"}) == [
        "FED",
        "Blue",
    ]


@pytest.mark.parametrize("sender_groups", [None, set()])
def test_anonymous_sender_is_in_anon_group(sender_groups):
    assert outgoing_federate_groups(["FED"], sender_groups) is None
    assert outgoing_federate_groups(["FED", "__ANON__"], sender_groups) == ["__ANON__"]
