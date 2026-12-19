from opentakserver.fed_client.routing import direct_message_destinations


def event(detail: str) -> str:
    return (
        '<event version="2.0" uid="GeoChat.A.B.1" type="b-t-f" how="h-g-i-g-o">'
        f'<point lat="0" lon="0" hae="0" ce="9999999" le="9999999"/><detail>{detail}</detail>'
        "</event>"
    )


def test_callsign_destination():
    cot = event('<__chat chatroom="BRAVO"/><marti><dest callsign="BRAVO"/></marti>')
    assert direct_message_destinations(cot) == ["BRAVO"]


def test_uid_destination_when_no_callsign():
    cot = event('<marti><dest uid="ANDROID-1234"/></marti>')
    assert direct_message_destinations(cot) == ["ANDROID-1234"]


def test_multiple_destinations_without_duplicates():
    cot = event(
        '<marti><dest callsign="BRAVO"/><dest callsign="DELTA"/><dest callsign="BRAVO"/></marti>'
    )
    assert direct_message_destinations(cot) == ["BRAVO", "DELTA"]


def test_mission_destination_is_not_a_direct_message():
    cot = event('<marti><dest mission="ops"/></marti>')
    assert direct_message_destinations(cot) == []


def test_event_without_destination():
    assert direct_message_destinations(event('<contact callsign="ALFA"/>')) == []


def test_invalid_xml():
    assert direct_message_destinations("<event") == []
