from xml.etree import ElementTree


def direct_message_destinations(cot: str) -> list[str]:
    """
    Returns the dms exchange routing keys for the <marti><dest> recipients of a CoT, the same way
    cot_parser routes direct messages locally: by callsign (ATAK, WinTAK) or else by uid (iTAK).
    Mission destinations are not direct messages and are ignored. An empty list means the CoT
    isn't addressed to specific clients.
    """
    try:
        event = ElementTree.fromstring(cot)
    except ElementTree.ParseError:
        return []

    routing_keys = []
    for destination in event.findall("./detail/marti/dest"):
        if destination.get("mission"):
            continue

        routing_key = destination.get("callsign") or destination.get("uid")
        if routing_key and routing_key not in routing_keys:
            routing_keys.append(routing_key)

    return routing_keys
