ANONYMOUS_GROUP = "__ANON__"


def outgoing_federate_groups(
    connection_groups: list[str], sender_groups: set[str] | None
) -> list[str] | None:
    """
    Decides which federate groups an outgoing event is labelled with.

    :param connection_groups: Names of the OUT groups assigned to the federation connection
    :param sender_groups: Names of the groups the sender writes to (IN memberships). None or empty
        means the sender is anonymous or not in any group, which OTS treats as the __ANON__ group.
    :return: The groups to label the event with, or None if the event must not be federated.
        A connection without OUT groups keeps forwarding every event without any groups.
    """
    if not connection_groups:
        return []

    sender_groups = sender_groups or {ANONYMOUS_GROUP}
    shared_groups = [group for group in connection_groups if group in sender_groups]

    return shared_groups or None
