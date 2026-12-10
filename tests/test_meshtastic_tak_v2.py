"""Tests for Meshtastic TAK V2 (ATAK_PLUGIN_V2, portnum 78) support.

The .bin files in tests/data/meshtastic_tak_v2 are TAKPacket-SDK golden wire
payloads, the same bytes the Meshtastic Android app puts on the mesh.
"""

import base64
import json
import logging
import os
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import unishox2
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from meshtastic import mesh_pb2, mqtt_pb2, portnums_pb2

from opentakserver import meshtastic_tak_v2
from opentakserver.controllers import meshtastic_controller
from opentakserver.cot_parser import cot_parser
from opentakserver.meshtastic_tak_v2 import MapItemThrottle, RecentKeys, TakV2Codec, TakV2Error
from opentakserver.proto import atak_pb2

DATA_DIR = os.path.join(os.path.dirname(__file__), "data", "meshtastic_tak_v2")

FROM_NODE = 0x1234ABCD
FROM_ID = f"{FROM_NODE:08x}"
CHANNEL = "Family"
PSK = base64.b64encode(bytes(range(32))).decode("ascii")
MARKER_UID = "9405e320-9356-41c4-8449-f46990aa17f8"


def golden(name: str) -> bytes:
    with open(os.path.join(DATA_DIR, f"{name}.bin"), "rb") as f:
        return f.read()


@pytest.fixture(scope="module")
def codec():
    return TakV2Codec()


def geochat_cot(sender: str, chatroom: str, message: str = "meet at the truck") -> str:
    uid = f"GeoChat.{sender}.{chatroom}.6c5a3a8e-0d4a-4b5e-9f1a-2b3c4d5e6f70"
    return (
        f'<event version="2.0" uid="{uid}" type="b-t-f" how="h-g-i-g-o" '
        'time="2026-11-27T20:00:00.000Z" start="2026-11-27T20:00:00.000Z" '
        'stale="2026-11-28T20:00:00.000Z">'
        '<point lat="38.8895" lon="-77.0353" hae="10.0" ce="9999999.0" le="9999999.0"/>'
        f'<detail><__chat parent="RootContactGroup" groupOwner="false" messageId="1" '
        f'chatroom="{chatroom}" id="{chatroom}" senderCallsign="ALPHA-1">'
        f'<chatgrp uid0="{sender}" uid1="{chatroom}" id="{chatroom}"/></__chat>'
        f'<link uid="{sender}" type="a-f-G-U-C" relation="p-p"/>'
        f'<remarks source="BAO.F.ATAK.{sender}" to="{chatroom}" '
        f'time="2026-11-27T20:00:00.000Z">{message}</remarks></detail></event>'
    )


ATAK_MARKER = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    f'<event version="2.0" uid="{MARKER_UID}" type="b-m-p-s-m" '
    'how="h-g-i-g-o" time="2026-11-27T20:00:00.000Z" start="2026-11-27T20:00:00.000Z" '
    'stale="2027-11-27T20:00:00.000Z">'
    '<point lat="38.8895" lon="-77.0353" hae="10.0" ce="9999999.0" le="9999999.0"/>'
    "<detail>"
    '<status readiness="true"/><archive/>'
    '<link uid="ANDROID-0000000000000001" production_time="2026-11-27T20:00:00.000Z" '
    'type="a-f-G-U-C" parent_callsign="ALPHA-1" relation="p-p"/>'
    '<contact callsign="Rally 1"/><remarks>water cache</remarks>'
    '<color argb="-65536"/><precisionlocation altsrc="DTED0"/>'
    '<usericon iconsetpath="COT_MAPPING_SPOTMAP/b-m-p-s-m/-65536"/>'
    "</detail></event>"
)

ATAK_PLI = (
    '<event version="2.0" uid="ANDROID-0000000000000001" type="a-f-G-U-C" how="m-g" '
    'time="2026-11-27T20:00:00.000Z" start="2026-11-27T20:00:00.000Z" '
    'stale="2026-11-27T20:06:00.000Z">'
    '<point lat="38.8895" lon="-77.0353" hae="10.0" ce="9.0" le="9999999.0"/>'
    '<detail><takv device="Pixel" platform="ATAK-CIV" os="34" version="5.6.0"/>'
    '<contact callsign="ALPHA-1" endpoint="*:-1:stcp"/><__group name="Cyan" role="Team Member"/>'
    "</detail></event>"
)

# An envelope-only atom that isn't friendly, such as a hostile sighting with just a name
HOSTILE_ATOM = (
    '<event version="2.0" uid="hostile-01" type="a-h-G" how="h-g-i-g-o" '
    'time="2026-11-27T20:00:00.000Z" start="2026-11-27T20:00:00.000Z" '
    'stale="2027-11-27T20:00:00.000Z">'
    '<point lat="38.8814" lon="-77.0502" hae="10.0" ce="9999999.0" le="9999999.0"/>'
    '<detail><contact callsign="Bear"/><remarks>seen near the creek</remarks></detail></event>'
)

ATAK_TASK = (
    '<event version="2.0" uid="task-01" type="t-s" how="h-e" '
    'time="2026-11-27T20:00:00.000Z" start="2026-11-27T20:00:00.000Z" '
    'stale="2026-11-27T21:00:00.000Z">'
    '<point lat="38.8895" lon="-77.0353" hae="0.0" ce="9999999.0" le="9999999.0"/>'
    '<detail><task priority="High" status="Pending" type="Engage"/>'
    '<link uid="hostile-01" relation="p-p" type="a-h-G"/></detail></event>'
)


# ---------------------------------------------------------------------------
# Codec


@pytest.mark.parametrize(
    "name,variant,cot_type",
    [
        ("marker_spot", "marker", "b-m-p-s-m"),
        ("drawing_circle", "shape", "u-d-c-c"),
        ("route_3wp", "route", "b-m-r"),
        ("geochat_dm", "chat", "b-t-f"),
        ("geochat_broadcast", "chat", "b-t-f"),
        ("pli_full", "pli", "a-f-G-U-C"),
        ("delete_event", "none", "t-x-d-d"),
        ("emergency_911", "emergency", "b-a-o-tbl"),
        ("casevac", "casevac", "b-r-f-h-c"),
    ],
)
def test_decode_android_payloads(codec, name, variant, cot_type):
    decoded = codec.decode(golden(name))

    assert decoded.variant == variant
    assert decoded.cot_type == cot_type
    assert not decoded.xml.startswith("<?xml")

    event = ET.fromstring(decoded.xml)
    assert event.tag == "event"
    assert event.attrib["uid"] == decoded.uid
    assert event.attrib["type"] == cot_type
    # cot_parser reads these with datetime_from_iso8601_string
    for attr in ("time", "start", "stale"):
        assert event.attrib[attr].endswith("Z")


def test_marker_contact_has_no_endpoint(codec):
    # cot_parser.parse_marker() skips any CoT whose <contact> has an endpoint
    event = ET.fromstring(codec.decode(golden("marker_spot")).xml)
    contact = event.find("detail/contact")
    assert contact.attrib["callsign"] == "R 1"
    assert "endpoint" not in contact.attrib


def test_pli_and_chat_keep_contact_endpoint(codec):
    event = ET.fromstring(codec.decode(golden("pli_full")).xml)
    assert event.find("detail/contact").attrib["endpoint"] == "*:-1:stcp"


def test_only_friendly_atoms_are_pli(codec):
    decoded = codec.decode(codec.encode(HOSTILE_ATOM).payload)
    assert decoded.variant == meshtastic_tak_v2.ATOM
    assert not decoded.is_pli
    assert decoded.uid == "hostile-01"


def test_chat_helpers(codec):
    dm = codec.decode(golden("geochat_dm"))
    assert dm.chat_sender_uid == "ANDROID-0000000000000003"
    assert dm.chatroom == "ANDROID-0000000000000004"
    assert not dm.is_broadcast_chat

    broadcast = codec.decode(golden("geochat_broadcast"))
    assert broadcast.chatroom == "All Chat Rooms"
    assert broadcast.is_broadcast_chat

    marker = codec.decode(golden("marker_spot"))
    assert marker.chat_sender_uid is None
    assert marker.chatroom is None


def raw_detail_payload(detail: str) -> bytes:
    from meshtastic_tak import TakCompressor
    from meshtastic_tak import atak_pb2 as tak_pb2

    packet = tak_pb2.TAKPacketV2()
    packet.cot_type_str = "b-m-p-s-m"
    packet.uid = "raw-01"
    packet.latitude_i = 388895000
    packet.longitude_i = -770353000
    packet.stale_seconds = 3600
    packet.raw_detail = detail.encode()
    return TakCompressor().compress(packet)


def test_raw_detail_cannot_add_missions_or_video(codec):
    payload = raw_detail_payload(
        '<contact callsign="Note"/><marti><dest mission="Family Plan"/><dest callsign="BOB"/>'
        '</marti><__video url="rtsp://203.0.113.1/live"/><remarks>hello</remarks>'
    )
    event = ET.fromstring(codec.decode(payload).xml)

    assert event.find(".//__video") is None
    assert [d.attrib for d in event.iter("dest")] == [{"callsign": "BOB"}]
    assert event.find("detail/remarks").text == "hello"


def test_decode_rejects_bad_payloads(codec):
    with pytest.raises(TakV2Error):
        codec.decode(b"")
    with pytest.raises(TakV2Error):
        codec.decode(b"\x00\x01\x02\x03")
    with pytest.raises(meshtastic_tak_v2.TakV2FragmentError):
        codec.decode(b"\xfe" + bytes(20))


def test_encode_round_trip(codec):
    encoded = codec.encode(ATAK_MARKER)
    assert encoded.variant == "marker"
    assert encoded.uid == MARKER_UID
    assert len(encoded.payload) <= meshtastic_tak_v2.MAX_WIRE_PAYLOAD_BYTES

    decoded = codec.decode(encoded.payload)
    event = ET.fromstring(decoded.xml)
    assert event.attrib["uid"] == encoded.uid
    assert event.attrib["type"] == "b-m-p-s-m"
    assert float(event.find("point").attrib["lat"]) == pytest.approx(38.8895, abs=1e-6)
    assert event.find("detail/contact").attrib["callsign"] == "Rally 1"
    assert event.find("detail/remarks").text == "water cache"


def test_encode_raises_short_stale_like_meshtastic_android(codec):
    short = ATAK_MARKER.replace(
        'stale="2027-11-27T20:00:00.000Z"', 'stale="2026-11-27T20:02:00.000Z"'
    )
    assert codec.encode(short).stale_seconds == meshtastic_tak_v2.MIN_MESH_STALE_SECONDS


def test_encode_digest_ignores_send_time(codec):
    first = codec.encode(ATAK_MARKER)
    resent = codec.encode(
        ATAK_MARKER.replace("2026-11-27T20:00:00", "2026-11-27T20:01:00").replace(
            "2027-11-27T20:00:00", "2027-11-27T20:01:00"
        )
    )
    moved = codec.encode(ATAK_MARKER.replace('lat="38.8895"', 'lat="38.8814"'))

    assert first.content_digest == resent.content_digest
    assert first.content_digest != moved.content_digest


def test_encode_is_fast_on_whitespace_heavy_input(codec):
    padded = ATAK_MARKER.replace("water cache", "water" + " " * 15000 + "cache")
    started = time.monotonic()
    codec.encode(padded)
    assert time.monotonic() - started < 2


def test_encode_rejects_garbage_and_huge_input(codec):
    with pytest.raises(TakV2Error):
        codec.encode("not xml")
    with pytest.raises(TakV2Error):
        codec.encode(ATAK_MARKER.replace("water cache", "x" * 70000))


def test_node_and_uid_helpers():
    assert meshtastic_tak_v2.node_number("!0badcafe") == 0x0BADCAFE
    assert meshtastic_tak_v2.node_number("0badcafe") is None
    assert meshtastic_tak_v2.looks_like_tak_uid("ANDROID-0000000000000004")
    assert meshtastic_tak_v2.looks_like_tak_uid("23131970-4D02-4092-A30A-8A49EBD04AA0")
    assert not meshtastic_tak_v2.looks_like_tak_uid("Cyan")


def test_recent_keys_expire():
    now = [0.0]
    keys = RecentKeys(ttl_seconds=10, max_size=3, clock=lambda: now[0])
    assert not keys.seen("a")
    assert keys.seen("a")
    now[0] = 11
    assert not keys.seen("a")


def test_recent_keys_are_bounded():
    keys = RecentKeys(ttl_seconds=1000, max_size=2, clock=lambda: 0)
    for key in ("a", "b", "c"):
        assert not keys.seen(key)
    # "a" was evicted to make room
    assert not keys.seen("a")


def make_throttle(now, **kwargs):
    return MapItemThrottle(clock=lambda: now[0], **kwargs)


def test_throttle_unchanged_items():
    now = [0.0]
    throttle = make_throttle(now, min_interval_seconds=300)
    assert throttle.should_send("uid", b"one")
    now[0] = 60
    assert not throttle.should_send("uid", b"one")
    now[0] = 301
    assert throttle.should_send("uid", b"one")


def test_throttle_refreshes_before_short_stale_expires():
    now = [0.0]
    throttle = make_throttle(now, min_interval_seconds=300)
    assert throttle.should_send("spi", b"one", "marker", stale_seconds=120)
    now[0] = 61
    assert throttle.should_send("spi", b"one", "marker", stale_seconds=120)


def test_throttle_spaces_changed_items_except_urgent():
    now = [0.0]
    throttle = make_throttle(now, changed_interval_seconds=30)
    assert throttle.should_send("uid", b"one")
    now[0] = 5
    assert not throttle.should_send("uid", b"two")
    now[0] = 31
    assert throttle.should_send("uid", b"two")

    assert throttle.should_send("alert", b"one", "emergency")
    now[0] = 32
    assert throttle.should_send("alert", b"two", "emergency")


def test_throttle_caps_items_per_minute_except_urgent():
    now = [0.0]
    throttle = make_throttle(now, max_per_minute=3)
    assert [throttle.should_send(f"uid{i}", b"x") for i in range(5)] == [True] * 3 + [False] * 2
    assert throttle.should_send("casevac", b"x", "casevac")
    now[0] = 61
    assert throttle.should_send("uid9", b"x")


def test_legacy_takpacket_wire_format_unchanged():
    """The legacy proto moved to a private package; its bytes must not change.

    The expected hex was produced by the previous opentakserver/proto/atak_pb2.py
    (package "meshtastic") for the same message.
    """
    packet = atak_pb2.TAKPacket()
    packet.is_compressed = True
    packet.contact.device_callsign, _ = unishox2.compress("ANDROID-0000000000000001")
    packet.contact.callsign, _ = unishox2.compress("ALPHA-1")
    packet.group.team = "Dark_Blue"
    packet.group.role = "TeamLead"
    packet.status.battery = 87
    packet.pli.latitude_i = 388895000
    packet.pli.longitude_i = -770353000
    packet.pli.altitude = 12
    packet.pli.speed = 3
    packet.pli.course = 270

    assert packet.SerializeToString().hex() == (
        "0801121d0a08804f1e3b48168a7f1211804e75babe80b4456000000000000000091a0408021008"
        "220208572a110d18112e1715985815d2180c2003288e02"
    )
    assert atak_pb2.Team.Name(atak_pb2.Dark_Blue) == "Dark_Blue"
    assert atak_pb2.MemberRole.Value("TeamLead") == 2


def test_legacy_text_handles_both_encodings():
    compressed = atak_pb2.TAKPacket()
    compressed.is_compressed = True
    compressed.contact.callsign, _ = unishox2.compress("ALPHA-1")
    assert meshtastic_tak_v2.legacy_text(compressed, compressed.contact.callsign) == "ALPHA-1"

    plain = atak_pb2.TAKPacket()
    plain.contact.callsign = meshtastic_tak_v2.legacy_bytes("ALPHA-1")
    assert meshtastic_tak_v2.legacy_text(plain, plain.contact.callsign) == "ALPHA-1"


# ---------------------------------------------------------------------------
# MeshtasticController


class FakeEUDs:
    """Stands in for the euds table for the controller's select(EUD) lookups."""

    def __init__(self):
        self.rows = {}

    def execute(self, statement):
        params = statement.compile().params
        row = self.rows.get(params.get("uid_1"))
        return SimpleNamespace(scalar=lambda: row, first=lambda: (row.uid,) if row else None)

    def add(self, uid, platform="Meshtastic", callsign=None):
        self.rows[uid] = SimpleNamespace(uid=uid, platform=platform, callsign=callsign)


def encrypt(packet_id: int, from_node: int, plaintext: bytes) -> bytes:
    nonce = packet_id.to_bytes(8, "little") + from_node.to_bytes(8, "little")
    cipher = Cipher(algorithms.AES(base64.b64decode(PSK)), modes.CTR(nonce))
    encryptor = cipher.encryptor()
    return encryptor.update(plaintext) + encryptor.finalize()


def envelope(
    payload: bytes,
    packet_id: int = 1,
    encrypted: bool = False,
    from_node: int = FROM_NODE,
    portnum: int = portnums_pb2.PortNum.ATAK_PLUGIN_V2,
) -> bytes:
    data = mesh_pb2.Data()
    data.portnum = portnum
    data.payload = payload

    packet = mesh_pb2.MeshPacket()
    setattr(packet, "from", from_node)
    packet.to = 0xFFFFFFFF
    packet.id = packet_id
    if encrypted:
        packet.encrypted = encrypt(packet_id, from_node, data.SerializeToString())
    else:
        packet.decoded.CopyFrom(data)

    service_envelope = mqtt_pb2.ServiceEnvelope()
    service_envelope.packet.CopyFrom(packet)
    service_envelope.channel_id = CHANNEL
    service_envelope.gateway_id = "!0badcafe"
    return service_envelope.SerializeToString()


@pytest.fixture
def euds():
    return FakeEUDs()


@pytest.fixture
def controller(monkeypatch, codec, euds):
    db = MagicMock()
    db.session.execute.side_effect = euds.execute
    monkeypatch.setattr(meshtastic_controller, "db", db)
    monkeypatch.setattr(meshtastic_controller, "socketio", MagicMock())

    ctrl = object.__new__(meshtastic_controller.MeshtasticController)
    ctrl.logger = logging.getLogger("test_meshtastic_tak_v2")
    ctrl.meshtastic_devices = {}
    ctrl.node_names = {}
    ctrl.rabbit_channel = MagicMock()
    ctrl.tak_v2_seen = RecentKeys()
    ctrl.tak_v2_codec = codec
    # A successful upstream insert_or_update_eud() leaves a Meshtastic row behind
    ctrl.insert_or_update_eud = MagicMock(
        side_effect=lambda uid, from_id, update=True: (
            euds.add(uid) if uid not in euds.rows else None
        )
    )
    ctrl.context = MagicMock()
    ctrl.context.app.config = {
        "OTS_MESHTASTIC_GROUP": "Meshtastic",
        "OTS_MESHTASTIC_TOPIC": "opentakserver",
        "OTS_MESHTASTIC_DOWNLINK_CHANNELS": {CHANNEL: PSK},
        "OTS_RABBITMQ_TTL": "86400000",
    }
    return ctrl


def deliver(ctrl, body: bytes):
    basic_deliver = SimpleNamespace(routing_key=f"opentakserver.2.e.{CHANNEL}.!0badcafe")
    ctrl.on_message(None, basic_deliver, None, body)


def published(ctrl):
    return [
        (c.kwargs["exchange"], c.kwargs["routing_key"], json.loads(c.kwargs["body"]))
        for c in ctrl.rabbit_channel.basic_publish.call_args_list
    ]


def routes(ctrl):
    return [(exchange, key) for exchange, key, _ in published(ctrl)]


def added(db, model):
    return [c.args[0] for c in db.session.add.call_args_list if isinstance(c.args[0], model)]


def test_controller_routes_and_stores_marker(controller, euds):
    deliver(controller, envelope(golden("marker_spot")))

    messages = published(controller)
    assert routes(controller) == [
        ("firehose", ""),
        ("groups", "Meshtastic.OUT"),
        ("cot_parser", "cot_parser"),
    ]
    for _, _, body in messages:
        assert body["uid"] == FROM_ID
        assert ET.fromstring(body["cot"]).attrib["uid"] == MARKER_UID
    assert messages[2][2]["from_meshtastic"] is True
    assert "from_meshtastic" not in messages[1][2]

    # The sender's EUD row must exist before cot_parser stores the CoT
    controller.insert_or_update_eud.assert_called_once_with(FROM_ID, FROM_ID, False)
    assert FROM_ID in euds.rows


def test_controller_drops_duplicates(controller):
    deliver(controller, envelope(golden("marker_spot"), packet_id=7))
    deliver(controller, envelope(golden("marker_spot"), packet_id=7))
    assert len(published(controller)) == 3

    deliver(controller, envelope(golden("marker_spot"), packet_id=8))
    assert len(published(controller)) == 6


def test_controller_decrypts_channel_traffic(controller):
    deliver(controller, envelope(golden("drawing_circle"), encrypted=True))
    assert [exchange for exchange, _ in routes(controller)] == ["firehose", "groups", "cot_parser"]


def test_controller_pli_updates_eud_and_point(controller, euds):
    deliver(controller, envelope(golden("pli_full")))

    device = controller.meshtastic_devices[FROM_ID]
    assert device["uid"] == "ANDROID-0000000000000002"
    assert device["long_name"] == "TESTNODE-01"
    assert device["team"] == "Cyan"
    assert device["role"] == "Team Member"
    assert device["battery"] == 88
    assert device["speed"] == pytest.approx(1.2)
    assert device["course"] == pytest.approx(142.75)
    controller.insert_or_update_eud.assert_called_once_with(
        "ANDROID-0000000000000002", FROM_ID, False
    )

    points = added(meshtastic_controller.db, meshtastic_controller.Point)
    assert len(points) == 1
    assert points[0].device_uid == "ANDROID-0000000000000002"
    # The web UI's map only moves an EUD's icon for a point carrying the EUD's UID
    assert points[0].uid == "ANDROID-0000000000000002"
    assert points[0].latitude == pytest.approx(device["last_lat"])

    # PLI is stored here, not by cot_parser
    assert [exchange for exchange, _ in routes(controller)] == ["firehose", "groups"]


def test_controller_pli_updates_its_own_eud_row(controller, euds):
    euds.add("ANDROID-0000000000000002", platform="Meshtastic")
    deliver(controller, envelope(golden("pli_full")))
    controller.insert_or_update_eud.assert_called_once_with("ANDROID-0000000000000002", FROM_ID)


def test_controller_pli_leaves_directly_connected_eud_alone(controller, euds):
    # The phone is also connected to OTS over the network
    euds.add("ANDROID-0000000000000002", platform="ATAK-CIV", callsign="TESTNODE-01")
    deliver(controller, envelope(golden("pli_full")))

    controller.insert_or_update_eud.assert_not_called()
    assert euds.rows["ANDROID-0000000000000002"].platform == "ATAK-CIV"
    assert len(added(meshtastic_controller.db, meshtastic_controller.Point)) == 1


def test_controller_pli_with_taken_callsign_still_gets_an_eud(controller, euds):
    # insert_or_update_eud() fails when another EUD (often the radio's own node row) already
    # has the callsign, and leaves no row
    controller.insert_or_update_eud.side_effect = None
    deliver(controller, envelope(golden("pli_full")))

    fallback = added(meshtastic_controller.db, meshtastic_controller.EUD)
    assert len(fallback) == 1
    assert fallback[0].uid == "ANDROID-0000000000000002"
    assert fallback[0].callsign is None
    assert fallback[0].platform == "Meshtastic"
    assert fallback[0].meshtastic_id == FROM_NODE


def test_controller_routes_before_database_work(controller):
    controller.tak_v2_store_pli = MagicMock(side_effect=RuntimeError("database is down"))
    deliver(controller, envelope(golden("pli_full")))

    assert routes(controller) == [("firehose", ""), ("groups", "Meshtastic.OUT")]
    meshtastic_controller.db.session.rollback.assert_called()


def test_controller_hostile_atom_is_an_item_not_a_pli(controller, codec):
    deliver(controller, envelope(codec.encode(HOSTILE_ATOM).payload))

    assert controller.meshtastic_devices[FROM_ID]["uid"] is None
    assert [exchange for exchange, _ in routes(controller)] == ["firehose", "groups", "cot_parser"]
    assert added(meshtastic_controller.db, meshtastic_controller.Point) == []


def test_controller_items_after_pli_use_the_tak_uid(controller):
    deliver(controller, envelope(golden("pli_full"), packet_id=1))
    deliver(controller, envelope(golden("marker_spot"), packet_id=2))
    assert published(controller)[-1][2]["uid"] == "ANDROID-0000000000000002"


def test_controller_direct_chat(controller):
    deliver(controller, envelope(golden("geochat_dm")))

    messages = published(controller)
    assert routes(controller) == [
        ("firehose", ""),
        ("dms", "ANDROID-0000000000000004"),
        ("cot_parser", "cot_parser"),
    ]
    # The radio's TAK user is learned from the GeoChat sender
    assert controller.meshtastic_devices[FROM_ID]["uid"] == "ANDROID-0000000000000003"
    assert messages[1][2]["uid"] == "ANDROID-0000000000000003"


def test_controller_broadcast_chat(controller):
    deliver(controller, envelope(golden("geochat_broadcast")))
    assert routes(controller)[1] == ("groups", "Meshtastic.OUT")


def test_controller_team_chat_goes_to_group(controller, codec):
    cot = geochat_cot("ANDROID-0000000000000003", "Cyan")
    deliver(controller, envelope(codec.encode(cot).payload))
    assert routes(controller)[1] == ("groups", "Meshtastic.OUT")


def test_controller_chat_to_node_id_goes_to_its_tak_user(controller, codec):
    controller.meshtastic_devices["ANDROID-0000000000000009"] = {
        "uid": "ANDROID-0000000000000009",
        "meshtastic_id": "badcafe",  # get_euds() doesn't zero pad
    }
    cot = geochat_cot("ANDROID-0000000000000003", "!0badcafe")
    deliver(controller, envelope(codec.encode(cot).payload))
    assert routes(controller)[1] == ("dms", "ANDROID-0000000000000009")


def test_controller_chat_to_unknown_user_is_not_broadcast(controller, codec):
    cot = geochat_cot("ANDROID-0000000000000003", "ANDROID-00000000000000ff")
    deliver(controller, envelope(codec.encode(cot).payload))
    assert ("groups", "Meshtastic.OUT") not in routes(controller)


def test_controller_delete_is_routed_not_parsed(controller):
    deliver(controller, envelope(golden("delete_event")))
    assert [exchange for exchange, _ in routes(controller)] == ["firehose", "groups"]


def test_controller_ignores_bad_payloads(controller):
    deliver(controller, envelope(b"\xfe" + bytes(20), packet_id=1))
    deliver(controller, envelope(b"\x00garbage", packet_id=2))
    assert published(controller) == []


def test_controller_without_codec(controller):
    controller.tak_v2_codec = None
    deliver(controller, envelope(golden("marker_spot")))
    assert published(controller) == []


# ---------------------------------------------------------------------------
# cot_parser


@pytest.fixture
def parser():
    ctrl = object.__new__(cot_parser.CoTController)
    ctrl.logger = logging.getLogger("test_meshtastic_tak_v2")
    ctrl.context = MagicMock()
    ctrl.context.app.config = {
        "OTS_ENABLE_MESHTASTIC": True,
        "OTS_MESHTASTIC_PUBLISH_MAP_ITEMS": True,
        "OTS_MESHTASTIC_PUBLISH_INTERVAL": 0,
        "OTS_MESHTASTIC_NODEINFO_INTERVAL": 3,
        "OTS_NODE_ID": "server-node-id",
    }
    ctrl.db = MagicMock()
    ctrl.socketio = MagicMock()
    ctrl.rabbit_channel = MagicMock()
    ctrl.tak_v2_codec = None
    ctrl.tak_v2_unavailable = False
    ctrl.clock = [1000.0]
    ctrl.map_item_throttle = MapItemThrottle(
        min_interval_seconds=300, changed_interval_seconds=30, clock=lambda: ctrl.clock[0]
    )
    ctrl.publish_to_meshtastic = MagicMock()
    return ctrl


def set_sender(parser, platform="ATAK"):
    eud = SimpleNamespace(
        uid="ANDROID-0000000000000001", platform=platform, meshtastic_id=0x0BADCAFE
    )
    parser.db.session.execute.return_value.first.return_value = (eud,)
    # No OTS group memberships
    parser.db.session.execute.return_value.scalars.return_value.all.return_value = []


def mesh_packets(parser):
    packets = []
    for c in parser.publish_to_meshtastic.call_args_list:
        packet = c.args[0].packet
        assert packet.decoded.portnum in (
            portnums_pb2.PortNum.ATAK_PLUGIN_V2,
            portnums_pb2.PortNum.ATAK_PLUGIN,
            portnums_pb2.PortNum.TEXT_MESSAGE_APP,
            portnums_pb2.PortNum.POSITION_APP,
            portnums_pb2.PortNum.NODEINFO_APP,
        )
        packets.append(packet)
    return packets


def stub_parsing(parser):
    for name in (
        "insert_cot",
        "parse_point",
        "parse_geochat",
        "parse_video",
        "parse_alert",
        "parse_casevac",
        "parse_marker",
        "parse_rbline",
        "parse_stats",
        "generate_mission_change",
        "route_cot",
        "publish_map_item_to_meshtastic",
    ):
        setattr(parser, name, MagicMock())


def test_cot_parser_does_not_reroute_mesh_cot(parser, codec):
    stub_parsing(parser)
    body = {"uid": FROM_ID, "cot": codec.decode(golden("marker_spot")).xml, "from_meshtastic": True}
    parser.on_message(None, SimpleNamespace(delivery_tag=1), None, json.dumps(body).encode())

    parser.parse_marker.assert_called_once()
    assert parser.parse_point.call_args.args[3] is False
    assert parser.parse_geochat.call_args.args[3] is False
    parser.route_cot.assert_not_called()
    parser.publish_map_item_to_meshtastic.assert_not_called()
    parser.rabbit_channel.basic_ack.assert_called_once_with(delivery_tag=1)


def test_cot_parser_routes_eud_cot(parser):
    stub_parsing(parser)
    body = {"uid": "ANDROID-0000000000000001", "cot": ATAK_MARKER}
    parser.on_message(None, SimpleNamespace(delivery_tag=1), None, json.dumps(body).encode())

    assert parser.parse_point.call_args.args[3] is True
    assert parser.parse_geochat.call_args.args[3] is True
    parser.route_cot.assert_called_once()
    parser.publish_map_item_to_meshtastic.assert_called_once()


def event_of(cot: str):
    from bs4 import BeautifulSoup

    return BeautifulSoup(cot, "xml").find("event")


def publish_item(parser, cot, uid="ANDROID-0000000000000001"):
    parser.publish_map_item_to_meshtastic(cot, event_of(cot), uid)


def test_publish_map_item(parser, codec):
    set_sender(parser)
    publish_item(parser, ATAK_MARKER)

    packets = mesh_packets(parser)
    assert len(packets) == 1
    assert getattr(packets[0], "from") == 0x0BADCAFE
    assert packets[0].to == 0xFFFFFFFF
    decoded = codec.decode(packets[0].decoded.payload)
    assert decoded.variant == "marker"
    assert decoded.uid == MARKER_UID


def test_publish_map_item_uses_the_senders_node_id(parser):
    # get_protobuf() can't look the EUD up itself here: it runs outside an app context
    set_sender(parser)
    parser.get_protobuf = MagicMock(wraps=parser.get_protobuf)
    publish_item(parser, ATAK_MARKER)
    assert parser.get_protobuf.call_args.kwargs["from_id"] == 0x0BADCAFE


def test_publish_map_item_throttles_unchanged_items(parser):
    set_sender(parser)
    for _ in range(3):
        publish_item(parser, ATAK_MARKER)
    assert len(mesh_packets(parser)) == 1

    parser.clock[0] += 31
    publish_item(parser, ATAK_MARKER.replace('lat="38.8895"', 'lat="38.8814"'))
    assert len(mesh_packets(parser)) == 2


def test_publish_map_item_sends_tasks_and_atoms(parser, codec):
    set_sender(parser)
    publish_item(parser, ATAK_TASK)
    publish_item(parser, HOSTILE_ATOM)
    variants = [codec.decode(p.decoded.payload).variant for p in mesh_packets(parser)]
    assert variants == ["task", meshtastic_tak_v2.ATOM]


@pytest.mark.parametrize(
    "dest",
    ['<dest callsign="BOB"/>', '<dest uid="ANDROID-0000000000000009"/>', '<dest mission="Plan"/>'],
)
def test_publish_map_item_skips_addressed_items(parser, dest):
    set_sender(parser)
    publish_item(parser, ATAK_MARKER.replace("</detail>", f"<marti>{dest}</marti></detail>"))
    assert mesh_packets(parser) == []


def test_publish_map_item_skips_pli_and_server_cot(parser):
    set_sender(parser)
    publish_item(parser, ATAK_PLI)
    publish_item(parser, ATAK_MARKER, uid=None)
    assert mesh_packets(parser) == []


def test_publish_map_item_skips_mesh_euds(parser):
    set_sender(parser, platform="Meshtastic")
    publish_item(parser, ATAK_MARKER)
    assert mesh_packets(parser) == []


def test_publish_map_item_is_off_by_default(parser):
    set_sender(parser)
    parser.context.app.config["OTS_MESHTASTIC_PUBLISH_MAP_ITEMS"] = False
    publish_item(parser, ATAK_MARKER)
    assert mesh_packets(parser) == []


# ---------------------------------------------------------------------------
# cot_parser's real parsers on CoT rebuilt from mesh packets (database mocked)

STORED_TYPES = [
    "marker_spot",
    "drawing_circle",
    "route_3wp",
    "geochat_dm",
    "geochat_broadcast",
    "emergency_911",
    "casevac",
]


@pytest.fixture
def real_parser(parser):
    # A directly connected ATAK user, so the existing code would publish their CoT to the mesh.
    # It doubles as the Point row parse_point() reads back.
    sender = SimpleNamespace(
        uid="ANDROID-0000000000000003",
        device_uid="ANDROID-0000000000000003",
        callsign="ETHEL",
        platform="ATAK",
        team=SimpleNamespace(name="Cyan"),
        team_role="Team Member",
        meshtastic_id=FROM_NODE,
        last_meshtastic_publish=None,
        latitude=38.8895,
        longitude=-77.0353,
        hae=10.0,
        course=0,
        speed=0,
        battery=None,
        timestamp=datetime.now(timezone.utc),
        to_json=lambda: {},
    )
    parser.db.session.execute.return_value.first.return_value = (sender,)
    parser.route_cot = MagicMock()
    parser.publish_map_item_to_meshtastic = MagicMock()
    return parser


def parse_mesh_cot(parser, codec, name, from_meshtastic=True):
    body = {"uid": "ANDROID-0000000000000003", "cot": codec.decode(golden(name)).xml}
    if from_meshtastic:
        body["from_meshtastic"] = True
    parser.on_message(None, SimpleNamespace(delivery_tag=1), None, json.dumps(body).encode())


@pytest.mark.parametrize("name", STORED_TYPES)
def test_mesh_cot_is_parsed_and_not_echoed(real_parser, codec, name):
    parse_mesh_cot(real_parser, codec, name)

    real_parser.rabbit_channel.basic_ack.assert_called_once_with(delivery_tag=1)
    real_parser.rabbit_channel.basic_nack.assert_not_called()
    real_parser.publish_to_meshtastic.assert_not_called()


@pytest.mark.parametrize("name", ["marker_spot", "geochat_broadcast"])
def test_same_cot_from_a_tak_client_does_go_to_the_mesh(real_parser, codec, name):
    # Positive control for the test above: without from_meshtastic the existing code
    # publishes to the mesh (parse_point for the marker, parse_geochat for the chat)
    parse_mesh_cot(real_parser, codec, name, from_meshtastic=False)
    real_parser.publish_to_meshtastic.assert_called()


def test_broadcast_chat_goes_to_the_mesh_as_plain_text(real_parser, codec):
    parse_mesh_cot(real_parser, codec, "geochat_broadcast", from_meshtastic=False)
    texts = [
        p.decoded.payload
        for p in mesh_packets(real_parser)
        if p.decoded.portnum == portnums_pb2.PortNum.TEXT_MESSAGE_APP
    ]
    assert texts == [b"at breach"]


def test_pli_to_the_mesh_is_uncompressed(real_parser, codec):
    parse_mesh_cot(real_parser, codec, "marker_spot", from_meshtastic=False)
    legacy = [
        p
        for p in mesh_packets(real_parser)
        if p.decoded.portnum == portnums_pb2.PortNum.ATAK_PLUGIN
    ]
    assert len(legacy) == 1
    packet = atak_pb2.TAKPacket()
    packet.ParseFromString(legacy[0].decoded.payload)
    assert not packet.is_compressed
    assert packet.contact.callsign == b"ETHEL"
    assert packet.contact.device_callsign == b"ANDROID-0000000000000003"


def test_mesh_marker_is_stored_as_marker(real_parser, codec):
    from opentakserver.models.Marker import Marker

    parse_mesh_cot(real_parser, codec, "marker_spot")

    markers = added(real_parser.db, Marker)
    assert len(markers) == 1
    marker = markers[0]
    assert marker.uid == MARKER_UID
    assert marker.callsign == "R 1"
    assert marker.parent_uid == "ANDROID-0000000000000001"
    assert marker.parent_callsign == "SIM-01"
    assert marker.iconset_path == "COT_MAPPING_SPOTMAP/b-m-p-s-m/-65536"
    assert marker.readiness is True


def test_mesh_chat_is_stored(real_parser, codec):
    from opentakserver.models.GeoChat import GeoChat

    parse_mesh_cot(real_parser, codec, "geochat_broadcast")
    chats = added(real_parser.db, GeoChat)
    assert len(chats) == 1
    assert chats[0].remarks == "at breach"
    assert chats[0].sender_uid == "ANDROID-0000000000000003"


def test_mesh_emergency_is_stored_as_alert(real_parser, codec):
    from opentakserver.models.Alert import Alert

    parse_mesh_cot(real_parser, codec, "emergency_911")
    alerts = added(real_parser.db, Alert)
    assert len(alerts) == 1
    assert alerts[0].alert_type == "911 Alert"


def test_ots_runs_without_meshtastic_tak():
    """meshtastic-tak is optional. Without it OTS still imports and V2 packets are skipped."""
    import subprocess
    import sys

    code = (
        "import sys; sys.modules['meshtastic_tak'] = None\n"
        "from opentakserver import meshtastic_tak_v2\n"
        "import opentakserver.controllers.meshtastic_controller\n"
        "import opentakserver.cot_parser.cot_parser\n"
        "assert not meshtastic_tak_v2.is_available()\n"
        "try:\n"
        "    meshtastic_tak_v2.TakV2Codec()\n"
        "except meshtastic_tak_v2.TakV2Error as e:\n"
        "    assert 'pip install' in str(e)\n"
        "else:\n"
        "    raise AssertionError('TakV2Codec should fail without meshtastic-tak')\n"
    )
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=120
    )
    assert result.returncode == 0, result.stderr[-2000:]


def test_team_chat_to_the_mesh_is_uncompressed(real_parser):
    # Chat to a room other than "All Chat Rooms" goes to the mesh as a legacy TAKPacket
    cot = geochat_cot("ANDROID-0000000000000003", "Cyan", "hello team")
    body = {"uid": "ANDROID-0000000000000003", "cot": cot}
    real_parser.on_message(None, SimpleNamespace(delivery_tag=1), None, json.dumps(body).encode())

    chats = []
    for p in mesh_packets(real_parser):
        if p.decoded.portnum == portnums_pb2.PortNum.ATAK_PLUGIN:
            packet = atak_pb2.TAKPacket()
            packet.ParseFromString(p.decoded.payload)
            if packet.HasField("chat"):
                chats.append(packet)
    assert len(chats) == 1
    assert not chats[0].is_compressed
    assert chats[0].chat.message == b"hello team"
    assert chats[0].chat.to == b"Cyan"
    assert chats[0].contact.callsign == b"ETHEL"


def test_raw_detail_strip_ignores_namespaces(codec):
    for detail in (
        '<marti><dest xmlns="urn:x" mission="Family Plan"/></marti>',
        '<marti xmlns:m="urn:x"><m:dest mission="Family Plan"/></marti>',
        '<__video xmlns="urn:x" url="rtsp://203.0.113.1/live"/>',
    ):
        xml = codec.decode(raw_detail_payload(detail + "<remarks>hi</remarks>")).xml
        assert "mission" not in xml and "__video" not in xml, detail


def test_encode_keeps_line_breaks_in_remarks(codec):
    remarks = "1. water cache\n2. first aid kit\n3. radio:  ch 4"
    encoded = codec.encode(ATAK_MARKER.replace("water cache", remarks))
    event = ET.fromstring(codec.decode(encoded.payload).xml)
    assert event.find("detail/remarks").text == remarks


def test_fit_legacy_chat():
    packet = atak_pb2.TAKPacket()
    packet.contact.device_callsign = b"ANDROID-0000000000000003"
    packet.contact.callsign = b"ETHEL"
    packet.chat.to = b"Cyan"
    packet.chat.message = ("é" * 300).encode("utf-8")
    assert meshtastic_tak_v2.fit_legacy_chat(packet)
    assert len(packet.SerializeToString()) <= meshtastic_tak_v2.MAX_DATA_PAYLOAD_BYTES
    packet.chat.message.decode("utf-8")  # no broken character at the end

    short = atak_pb2.TAKPacket()
    short.chat.message = b"ok"
    assert not meshtastic_tak_v2.fit_legacy_chat(short)


def test_long_team_chat_is_shortened_not_dropped(real_parser):
    cot = geochat_cot("ANDROID-0000000000000003", "Cyan", "x" * 400)
    body = {"uid": "ANDROID-0000000000000003", "cot": cot}
    real_parser.on_message(None, SimpleNamespace(delivery_tag=1), None, json.dumps(body).encode())
    chats = []
    for p in mesh_packets(real_parser):
        if p.decoded.portnum == portnums_pb2.PortNum.ATAK_PLUGIN:
            packet = atak_pb2.TAKPacket()
            packet.ParseFromString(p.decoded.payload)
            if packet.HasField("chat"):
                chats.append(p)
    assert len(chats) == 1
    assert len(chats[0].decoded.payload) <= meshtastic_tak_v2.MAX_DATA_PAYLOAD_BYTES


def test_throttle_offer_holds_back_and_releases_changed_items():
    now = [0.0]
    throttle = make_throttle(now, changed_interval_seconds=30)
    assert throttle.offer("uid", b"one", item="v1")
    now[0] = 5
    assert not throttle.offer("uid", b"two", item="v2")
    assert not throttle.offer("uid", b"three", item="v3")
    assert throttle.due() == []
    now[0] = 31
    # Only the latest version is sent
    assert throttle.due() == ["v3"]
    assert throttle.due() == []


def test_throttle_offer_doesnt_keep_unchanged_repeats():
    now = [0.0]
    throttle = make_throttle(now)
    assert throttle.offer("uid", b"one", item="v1")
    assert not throttle.offer("uid", b"one", item="v1")
    now[0] = 1000
    assert throttle.due() == []


def test_held_back_map_item_is_sent_later(parser, codec):
    set_sender(parser)
    publish_item(parser, ATAK_MARKER)
    moved = ATAK_MARKER.replace('lat="38.8895"', 'lat="38.8814"')
    parser.clock[0] += 5
    publish_item(parser, moved)
    assert len(mesh_packets(parser)) == 1

    parser.clock[0] += 30
    parser.flush_map_items()
    packets = mesh_packets(parser)
    assert len(packets) == 2
    point = ET.fromstring(codec.decode(packets[1].decoded.payload).xml).find("point")
    assert float(point.attrib["lat"]) == pytest.approx(38.8814, abs=1e-6)


def membership(name):
    return SimpleNamespace(group=SimpleNamespace(name=name))


def test_publish_map_item_respects_groups(parser):
    set_sender(parser)
    parser.context.app.config["OTS_MESHTASTIC_GROUP"] = "Meshtastic"
    memberships = parser.db.session.execute.return_value.scalars.return_value.all
    uid = "ANDROID-0000000000000001"

    memberships.return_value = [membership("Family")]
    parser.publish_map_item_to_meshtastic(ATAK_MARKER, event_of(ATAK_MARKER), uid, 5)
    assert mesh_packets(parser) == []

    memberships.return_value = [membership("Family"), membership("Meshtastic")]
    parser.publish_map_item_to_meshtastic(ATAK_MARKER, event_of(ATAK_MARKER), uid, 5)
    assert len(mesh_packets(parser)) == 1


def test_controller_chat_routing_survives_db_errors(controller, codec):
    import sqlalchemy

    meshtastic_controller.db.session.execute.side_effect = sqlalchemy.exc.OperationalError(
        "select", {}, Exception("connection lost")
    )
    cot = geochat_cot("ANDROID-0000000000000003", "ANDROID-00000000000000aa")
    deliver(controller, envelope(codec.encode(cot).payload))
    assert ("dms", "ANDROID-00000000000000aa") in routes(controller)
    assert ("cot_parser", "cot_parser") in routes(controller)


def test_controller_chat_to_node_id_of_a_later_tak_client(controller, codec, euds):
    # A TAK client that connected after startup isn't in meshtastic_devices, only in the DB
    euds_execute = euds.execute

    def execute(statement):
        params = statement.compile().params
        if params.get("meshtastic_id_1") == 0x5A3C9E01:
            return SimpleNamespace(first=lambda: ("ANDROID-0000000000000042",))
        return euds_execute(statement)

    meshtastic_controller.db.session.execute.side_effect = execute
    cot = geochat_cot("ANDROID-0000000000000003", "!5a3c9e01")
    deliver(controller, envelope(codec.encode(cot).payload))
    assert routes(controller)[1] == ("dms", "ANDROID-0000000000000042")


def test_controller_repeat_pli_after_callsign_collision(controller, euds):
    import sqlalchemy

    # The fallback row from an earlier collision exists; updating it collides again
    euds.add("ANDROID-0000000000000002", platform="Meshtastic", callsign=None)
    controller.insert_or_update_eud.side_effect = sqlalchemy.exc.IntegrityError(
        "update", {}, Exception("UNIQUE constraint failed: euds.callsign")
    )
    deliver(controller, envelope(golden("pli_full")))
    assert len(added(meshtastic_controller.db, meshtastic_controller.Point)) == 1


def test_controller_adds_placeholder_euds_for_referenced_users(controller, euds):
    # marker_spot was created by ANDROID-...01; the radio sending it is FROM_ID
    deliver(controller, envelope(golden("marker_spot"), packet_id=1))
    assert "ANDROID-0000000000000001" in [
        e.uid for e in added(meshtastic_controller.db, meshtastic_controller.EUD)
    ]

    # The DM sender becomes the radio's TAK user, so it gets a full EUD row, not a placeholder
    deliver(controller, envelope(golden("geochat_dm"), packet_id=2))
    assert controller.insert_or_update_eud.call_args_list[-1].args[0] in (
        FROM_ID,
        "ANDROID-0000000000000003",
    )


def casevac_inserts(parser, table="casevac"):
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.sql.dml import Insert

    statements = []
    for c in parser.db.session.execute.call_args_list:
        statement = c.args[0] if c.args else None
        if isinstance(statement, Insert) and statement.table.name == table:
            # Compiling fails for columns the table doesn't have
            statements.append(statement.compile(dialect=postgresql.dialect()))
    return statements


@pytest.mark.parametrize("name", ["casevac", "casevac_medline"])
def test_mesh_casevac_insert_compiles(real_parser, codec, name):
    parse_mesh_cot(real_parser, codec, name)
    inserts = casevac_inserts(real_parser)
    assert len(inserts) == 1
    params = inserts[0].params
    assert params["title"]
    if name == "casevac_medline":
        assert params["title"] == "M-1"
        assert params["nonus_military"] == 1
        # Names map to the numeric form newer ATAK sends and the table stores
        assert params["hlz_marking"] == 3  # Smoke
        assert params["security"] == 1  # No enemy
        assert params["hoist"] is True
        assert "precedence" not in params
        zmist = casevac_inserts(real_parser, "zmist")
        assert len(zmist) == 1
        assert zmist[0].params["m"] == "Penetrating"
        # The ZAP number is text in ATAK but an integer column here, so it is left out
        assert "z" not in zmist[0].params


def test_channel_key_accepts_every_form_ots_holds():
    key = bytes(range(250, 256)) + bytes(range(26))  # encodes with "-" and "_" in URL-safe form
    urlsafe = base64.urlsafe_b64encode(key).decode()
    assert "-" in urlsafe or "_" in urlsafe
    assert meshtastic_tak_v2.channel_key(urlsafe) == key  # stored in the DB by the API
    assert meshtastic_tak_v2.channel_key(base64.b64encode(key).decode()) == key  # standard
    assert meshtastic_tak_v2.channel_key(key) == key  # raw bytes added to the running config
    assert meshtastic_tak_v2.channel_key("AQ==") == meshtastic_tak_v2.DEFAULT_CHANNEL_KEY
    assert meshtastic_tak_v2.channel_key(b"\x01") == meshtastic_tak_v2.DEFAULT_CHANNEL_KEY


@pytest.mark.parametrize("stored", ["urlsafe", "raw"])
def test_controller_decrypts_with_urlsafe_or_raw_keys(controller, stored):
    key = bytes(range(250, 256)) + bytes(range(26))
    psk = base64.urlsafe_b64encode(key).decode() if stored == "urlsafe" else key
    controller.context.app.config["OTS_MESHTASTIC_DOWNLINK_CHANNELS"] = {CHANNEL: psk}

    data = mesh_pb2.Data()
    data.portnum = portnums_pb2.PortNum.ATAK_PLUGIN_V2
    data.payload = golden("marker_spot")
    nonce = (5).to_bytes(8, "little") + FROM_NODE.to_bytes(8, "little")
    encryptor = Cipher(algorithms.AES(key), modes.CTR(nonce)).encryptor()
    packet = mesh_pb2.MeshPacket()
    setattr(packet, "from", FROM_NODE)
    packet.to = 0xFFFFFFFF
    packet.id = 5
    packet.encrypted = encryptor.update(data.SerializeToString()) + encryptor.finalize()
    service_envelope = mqtt_pb2.ServiceEnvelope()
    service_envelope.packet.CopyFrom(packet)
    service_envelope.channel_id = CHANNEL
    deliver(controller, service_envelope.SerializeToString())

    assert ("groups", "Meshtastic.OUT") in routes(controller)


def test_packets_to_the_mesh_have_a_valid_hop_start(parser):
    # Firmware 2.8 drops packets with hop_start < hop_limit as corrupt
    data = mesh_pb2.Data()
    data.portnum = portnums_pb2.PortNum.TEXT_MESSAGE_APP
    data.payload = b"hi"
    packet = parser.get_protobuf(data, from_id=0x0BADCAFE).packet
    assert packet.hop_limit > 0
    assert packet.hop_start == packet.hop_limit


def test_published_map_item_has_a_valid_hop_start(parser):
    set_sender(parser)
    publish_item(parser, ATAK_MARKER)
    packet = mesh_packets(parser)[0]
    assert packet.hop_start == packet.hop_limit > 0


# ---------------------------------------------------------------------------
# Catch-up on reconnect and own-radio duplicate suppression


def test_linked_uids_and_declaration_helpers():
    xml = '<event uid="x"><detail><link uid="a" relation="none"/><link uid="b"/></detail></event>'
    assert meshtastic_tak_v2.linked_uids(xml) == ["a", "b"]
    assert meshtastic_tak_v2.linked_uids("not xml") == []
    declared = '<?xml version="1.0" encoding="utf-8"?>\n<event uid="x"/>'
    assert meshtastic_tak_v2.strip_xml_declaration(declared) == '<event uid="x"/>'


def test_controller_records_own_radio_pli(controller):
    deliver(controller, envelope(golden("pli_full")))
    statements = [str(c.args[0]) for c in meshtastic_controller.db.session.execute.call_args_list]
    assert any("UPDATE euds SET last_mesh_pli" in s for s in statements)


def test_controller_expires_deleted_items(controller):
    deliver(controller, envelope(golden("delete_event")))
    updates = [
        c.args[0]
        for c in meshtastic_controller.db.session.execute.call_args_list
        if str(c.args[0]).startswith("UPDATE cot SET stale")
    ]
    assert len(updates) == 1
    assert "a1b2c3d4-e5f6-7a8b-9c0d-e1f2a3b4c5d6" in str(updates[0].compile().params)


def test_mesh_cot_is_flagged_when_stored(real_parser, codec):
    parse_mesh_cot(real_parser, codec, "marker_spot")
    inserts = [
        c.args[0]
        for c in real_parser.db.session.execute.call_args_list
        if str(c.args[0]).startswith("INSERT INTO cot ")
    ]
    assert inserts and inserts[0].compile().params["from_meshtastic"] is True


def test_eud_cot_is_not_flagged(real_parser):
    real_parser.on_message(
        None,
        SimpleNamespace(delivery_tag=1),
        None,
        json.dumps({"uid": "ANDROID-0000000000000003", "cot": ATAK_MARKER}).encode(),
    )
    inserts = [
        c.args[0]
        for c in real_parser.db.session.execute.call_args_list
        if str(c.args[0]).startswith("INSERT INTO cot ")
    ]
    assert inserts and inserts[0].compile().params["from_meshtastic"] is False


def test_has_own_radio(parser):
    from datetime import datetime, timedelta, timezone

    parser.context.app.config["OTS_MESHTASTIC_OWN_RADIO_SECONDS"] = 1800
    recent = SimpleNamespace(last_mesh_pli=datetime.now(timezone.utc) - timedelta(minutes=5))
    old = SimpleNamespace(last_mesh_pli=datetime.now(timezone.utc) - timedelta(hours=2))
    naive_recent = SimpleNamespace(
        last_mesh_pli=(datetime.now(timezone.utc) - timedelta(minutes=5)).replace(tzinfo=None)
    )
    assert parser.has_own_radio(recent)
    assert parser.has_own_radio(naive_recent)
    assert not parser.has_own_radio(old)
    assert not parser.has_own_radio(SimpleNamespace(last_mesh_pli=None))


def test_map_items_from_a_phone_with_its_own_radio_stay_off_the_mesh(parser):
    from datetime import datetime, timezone

    set_sender(parser)
    eud = parser.db.session.execute.return_value.first.return_value[0]
    eud.last_mesh_pli = datetime.now(timezone.utc)
    publish_item(parser, ATAK_MARKER)
    assert mesh_packets(parser) == []


# EudHandler replay


@pytest.fixture
def eud_handler():
    from opentakserver.eud_handler import EudHandler as eud_module

    handler = object.__new__(eud_module.EudHandler)
    handler.app = MagicMock()
    handler.app.config = {
        "OTS_ENABLE_MESHTASTIC": True,
        "OTS_MESHTASTIC_REPLAY_HOURS": 24,
        "OTS_MESHTASTIC_REPLAY_MAX_ITEMS": 200,
        "OTS_MESHTASTIC_GROUP": "Meshtastic",
        "OTS_RABBITMQ_TTL": "86400000",
    }
    handler.uid = "ANDROID-00000000000000aa"
    handler.callsign = "PHONE"
    handler.is_ssl = True
    handler.group_memberships = [
        SimpleNamespace(enabled=True, group=SimpleNamespace(name="Meshtastic"))
    ]
    handler.rabbit_channel = MagicMock()
    handler.logger = logging.getLogger("test_meshtastic_tak_v2")
    return handler, eud_module


def replayed(handler):
    return [
        (c.kwargs["routing_key"], json.loads(c.kwargs["body"]))
        for c in handler.rabbit_channel.basic_publish.call_args_list
    ]


def test_replay_queues_missed_mesh_items(monkeypatch, eud_handler):
    handler, eud_module = eud_handler
    rows = [
        ("ANDROID-0000000000000002", '<?xml version="1.0"?><event uid="m1" type="b-m-p-s-m"/>'),
        (
            "ANDROID-0000000000000003",
            '<event uid="GeoChat.x.All Chat Rooms.1"><detail><__chat chatroom="All Chat Rooms"/>'
            "</detail></event>",
        ),
        (
            "ANDROID-0000000000000003",
            '<event uid="GeoChat.x.y.2"><detail><__chat chatroom="ANDROID-y"/></detail></event>',
        ),
    ]
    db = MagicMock()
    db.session.execute.return_value.all.return_value = rows
    monkeypatch.setattr(eud_module, "db", db)

    handler.replay_meshtastic_items()

    sent = replayed(handler)
    assert [key for key, _ in sent] == [handler.uid, handler.uid]
    assert sent[0][1] == {
        "uid": "ANDROID-0000000000000002",
        "cot": '<event uid="m1" type="b-m-p-s-m"/>',
    }
    assert "All Chat Rooms" in sent[1][1]["cot"]  # the direct message is left out

    # The query only takes unexpired items flagged as from the mesh
    query = str(db.session.execute.call_args.args[0])
    assert "from_meshtastic" in query and "stale" in query


def test_replay_needs_the_meshtastic_group_and_tls(monkeypatch, eud_handler):
    handler, eud_module = eud_handler
    db = MagicMock()
    db.session.execute.return_value.all.return_value = [("x", '<event uid="m1"/>')]
    monkeypatch.setattr(eud_module, "db", db)

    handler.group_memberships = [SimpleNamespace(enabled=True, group=SimpleNamespace(name="Other"))]
    handler.replay_meshtastic_items()
    handler.group_memberships = [
        SimpleNamespace(enabled=True, group=SimpleNamespace(name="Meshtastic"))
    ]
    handler.is_ssl = False
    handler.replay_meshtastic_items()
    handler.is_ssl = True
    handler.app.config["OTS_MESHTASTIC_REPLAY_HOURS"] = 0
    handler.replay_meshtastic_items()

    assert replayed(handler) == []


def test_deletes_expire_stored_cot_so_it_is_not_replayed(parser):
    stub_parsing(parser)
    parser.expire_deleted_items = MagicMock(wraps=parser.expire_deleted_items)
    delete = (
        '<event version="2.0" uid="m1" type="t-x-d-d" how="h-g-i-g-o" '
        'time="2026-11-28T22:00:00.000Z" start="2026-11-28T22:00:00.000Z" '
        'stale="2026-11-28T22:10:00.000Z"><point lat="0" lon="0" hae="0" ce="9999999" '
        'le="9999999"/><detail><link relation="p-p" uid="m1" type="b-m-p-s-m"/></detail></event>'
    )
    parser.on_message(
        None,
        SimpleNamespace(delivery_tag=1),
        None,
        json.dumps({"uid": "server-node-id", "cot": delete}).encode(),
    )

    parser.expire_deleted_items.assert_called_once()
    updates = [
        c.args[0]
        for c in parser.db.session.execute.call_args_list
        if str(c.args[0]).startswith("UPDATE cot SET stale")
    ]
    assert len(updates) == 1
    assert "m1" in str(updates[0].compile().params)


# A phone paired with a second radio, as when setting up a solar repeater

OTHER_NODE = 0x5EED0001
OTHER_ID = f"{OTHER_NODE:08x}"
PHONE_UID = "ANDROID-0000000000000002"  # the TAK user in pli_full, callsign TESTNODE-01


def node_position(from_node: int, packet_id: int) -> bytes:
    position = mesh_pb2.Position()
    position.latitude_i = 403000000
    position.longitude_i = -1050000000
    position.altitude = 1557
    position.location_source = mesh_pb2.Position.LocSource.LOC_MANUAL
    return envelope(
        position.SerializeToString(),
        packet_id=packet_id,
        from_node=from_node,
        portnum=portnums_pb2.PortNum.POSITION_APP,
    )


def node_info(from_node: int, packet_id: int, long_name: str, short_name: str) -> bytes:
    user = mesh_pb2.User()
    user.id = f"!{from_node:08x}"
    user.long_name = long_name
    user.short_name = short_name
    return envelope(
        user.SerializeToString(),
        packet_id=packet_id,
        from_node=from_node,
        portnum=portnums_pb2.PortNum.NODEINFO_APP,
    )


def callsigns_are_unique(controller, euds):
    """Make the insert_or_update_eud() stand-in fail like the real one on a taken callsign."""

    def insert(uid, from_id, update=True):
        callsign = controller.meshtastic_devices[from_id]["long_name"]
        if uid in euds.rows or any(row.callsign == callsign for row in euds.rows.values()):
            return  # IntegrityError, rolled back
        euds.add(uid, callsign=callsign)

    controller.insert_or_update_eud.side_effect = insert


def test_position_from_a_radio_first_heard_through_atak_still_gets_an_eud(controller, euds):
    # The phone is connected to OTS too, so its callsign is taken. The radio's first traffic
    # is the phone's PLI, so OTS knows the radio only by that callsign until its NODEINFO.
    euds.add(PHONE_UID, platform="ATAK-CIV", callsign="TESTNODE-01")
    callsigns_are_unique(controller, euds)

    deliver(controller, envelope(golden("pli_full"), packet_id=1))
    deliver(controller, node_position(FROM_NODE, packet_id=2))

    node_rows = [
        e for e in added(meshtastic_controller.db, meshtastic_controller.EUD) if e.uid == FROM_ID
    ]
    assert len(node_rows) == 1
    assert node_rows[0].callsign is None
    assert node_rows[0].platform == "Meshtastic"
    points = added(meshtastic_controller.db, meshtastic_controller.Point)
    assert [p.device_uid for p in points] == [PHONE_UID, FROM_ID]


def test_position_from_a_radio_with_an_eud_row_adds_nothing(controller, euds):
    euds.add(FROM_ID, callsign="clintj board one")
    deliver(controller, node_position(FROM_NODE, packet_id=1))

    assert added(meshtastic_controller.db, meshtastic_controller.EUD) == []
    points = added(meshtastic_controller.db, meshtastic_controller.Point)
    assert [(p.uid, p.device_uid) for p in points] == [(FROM_ID, FROM_ID)]


def test_phone_moving_to_another_radio_releases_the_first(controller, euds):
    deliver(controller, node_info(FROM_NODE, 1, "clintj board one", "b1"))
    deliver(controller, envelope(golden("pli_full"), packet_id=2))
    assert controller.meshtastic_devices[FROM_ID]["uid"] == PHONE_UID

    # The phone is paired with the roof node; its PLI now arrives through that radio
    deliver(controller, envelope(golden("pli_full"), packet_id=3, from_node=OTHER_NODE))
    first, second = controller.meshtastic_devices[FROM_ID], controller.meshtastic_devices[OTHER_ID]
    assert second["uid"] == PHONE_UID
    assert first["uid"] is None
    assert (first["long_name"], first["short_name"]) == ("clintj board one", "b1")

    # The first radio's own position is its own again, not the TAK user's
    controller.rabbit_channel.reset_mock()
    deliver(controller, node_position(FROM_NODE, packet_id=4))
    firehose = [body for exchange, _, body in published(controller) if exchange == "firehose"]
    assert firehose[0]["uid"] == FROM_ID
    event = ET.fromstring(firehose[0]["cot"])
    assert event.attrib["uid"] == FROM_ID
    assert event.find("detail/contact").attrib["callsign"] == "clintj board one"

    # A radio that never sent NODEINFO gets its default name back
    deliver(controller, envelope(golden("pli_full"), packet_id=5))
    assert controller.meshtastic_devices[OTHER_ID]["long_name"] == f"Meshtastic {OTHER_ID[-4:]}"
