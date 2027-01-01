"""Support for Meshtastic's TAK V2 packets (portnum 78, ATAK_PLUGIN_V2).

Meshtastic firmware 2.8 and the Meshtastic Android and Apple apps carry ATAK
traffic as a zstd-compressed ``TAKPacketV2`` protobuf on portnum 78. Unlike the
legacy ATAK plugin packet (``TAKPacket``, portnum 72), which only carries PLI and
GeoChat, V2 also carries markers, drawn shapes, routes, range and bearing lines,
CASEVAC reports, emergency alerts and tasks.

Decoding and encoding are done by meshtastic-tak, the Python binding of
Meshtastic's TAKPacket-SDK (https://github.com/meshtastic/TAKPacket-SDK), so the
wire format stays in step with the Meshtastic apps.

This module has no Flask, RabbitMQ or database dependencies so it can be unit
tested on its own.
"""

from __future__ import annotations

import base64
import hashlib
import re
import time
import xml.etree.ElementTree as ET
from collections import OrderedDict
from dataclasses import dataclass, field

import unishox2

try:
    from meshtastic_tak import (
        CotTypeMapper,
        CotXmlBuilder,
        CotXmlParser,
        TakCompressor,
        normalize_cot_xml,
        strip_non_essential_for_mesh,
    )

    IMPORT_ERROR: BaseException | None = None
except BaseException as e:  # pragma: no cover - depends on the environment
    IMPORT_ERROR = e

# meshtastic-tak isn't on PyPI, and PyPI won't accept a package that depends on a URL,
# so it is an optional dependency installed separately.
MESHTASTIC_TAK_WHEEL = (
    "https://github.com/meshtastic/TAKPacket-SDK/releases/download/v0.11.0/"
    "meshtastic_tak-0.11.0-py3-none-any.whl"
)
# The SDK's generated protobuf code needs protobuf 6.33.2 or newer.
INSTALL_HINT = f'install it with: pip install -U "protobuf>=6.33.2" {MESHTASTIC_TAK_WHEEL}'

# Meshtastic's portnum for TAK V2 packets.
ATAK_PLUGIN_V2_PORTNUM = 78

# The largest TAK V2 wire payload the Meshtastic apps will send in one LoRa frame.
MAX_WIRE_PAYLOAD_BYTES = 225

# First byte of a TAKPacket-SDK fragment frame (large-payload chunking, SDK 0.11+).
# Fragments need reassembly, which the Python binding does not implement yet.
FRAGMENT_FLAGS_BYTE = 0xFE

# CoT larger than this isn't encoded for the mesh. A LoRa frame holds 225 bytes, and the
# SDK's sanitizer regexes are quadratic on some input (about 0.2 s at this size).
MAX_ENCODE_INPUT_CHARS = 16 * 1024

# Firmware's limit for Data.payload (mesh.options: Data.payload max_size:233)
MAX_DATA_PAYLOAD_BYTES = 233

# Meshtastic-Android raises the stale time of routes, drawings and points to at least
# 15 minutes before sending them (ensureMinimumStaleForMesh), because iTAK sends them with
# a stale of about two minutes and mesh receivers would drop them before a refresh arrives.
MIN_MESH_STALE_SECONDS = 15 * 60
MIN_MESH_STALE_TYPE_PREFIXES = ("b-m-r", "u-d-", "b-m-p-")

PLI = "pli"
# An envelope-only atom that isn't a friendly position report
ATOM = "atom"
NO_PAYLOAD = "none"
CHAT = "chat"
ALL_CHAT_ROOMS = "All Chat Rooms"

# Variants that skip the per-item spacing for changed items in MapItemThrottle.
URGENT_VARIANTS = frozenset({"casevac", "emergency"})

# Payload types OpenTAKServer may forward from TAK clients to the mesh when
# OTS_MESHTASTIC_PUBLISH_MAP_ITEMS is enabled. PLI and GeoChat are already sent
# to the mesh as legacy TAKPacket messages, and aircraft tracks are left out
# because OTS's own ADS-B and AIS jobs would flood a LoRa mesh with them.
MAP_ITEM_VARIANTS = frozenset(
    {"marker", "shape", "route", "rab", "casevac", "emergency", "task", ATOM}
)

# Display names ATAK uses in <__group>, which are also the names of OTS's teams.
TEAM_NAMES = {
    1: "White",
    2: "Yellow",
    3: "Orange",
    4: "Magenta",
    5: "Red",
    6: "Maroon",
    7: "Purple",
    8: "Dark Blue",
    9: "Blue",
    10: "Cyan",
    11: "Teal",
    12: "Green",
    13: "Dark Green",
    14: "Brown",
}

ROLE_NAMES = {
    1: "Team Member",
    2: "Team Lead",
    3: "HQ",
    4: "Sniper",
    5: "Medic",
    6: "ForwardObserver",
    7: "RTO",
    8: "K9",
}

# The SDK gives every rebuilt <contact> the "*:-1:stcp" endpoint so ATAK replies
# to GeoChat through the server. OTS's cot_parser treats any <contact> with an
# endpoint as an EUD position report and skips it as a marker, so the endpoint is
# removed from everything except PLI and GeoChat.
_CONTACT_ENDPOINT = re.compile(r'(<contact\b[^>]*?) endpoint="[^"]*"')
_KEEP_CONTACT_ENDPOINT = frozenset({PLI, CHAT})

# The raw_detail variant carries detail XML verbatim, so anyone on the channel can put any
# element in it. These would make OTS file the CoT into a Data Sync mission or register a
# video stream, which mesh traffic never legitimately does.
_UNTRUSTED_DETAIL_TAGS = ("__video",)


_LONG_WHITESPACE = re.compile(r"\s{9,}")
_NODE_ID = re.compile(r"^!([0-9a-fA-F]{8})$")
_TAK_UID = re.compile(
    r"^(ANDROID-[0-9a-fA-F]+"
    r"|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
    r"|S-1-5-[0-9-]+)$"
)


def node_number(value: str | None) -> int | None:
    """The node number in a Meshtastic node ID like "!0badcafe", or None."""
    match = _NODE_ID.match(value or "")
    return int(match.group(1), 16) if match else None


def looks_like_tak_uid(value: str | None) -> bool:
    """True for UIDs ATAK (ANDROID-...), iTAK (UUID) and WinTAK (S-1-5-...) assign to devices."""
    return bool(_TAK_UID.match(value or ""))


# Meshtastic's default channel key, which a one byte PSK of 1 ("AQ==") stands for
DEFAULT_CHANNEL_KEY = base64.b64decode("1PG7OiApB1nwvP+rz05pAQ==")


def channel_key(psk) -> bytes:
    """The AES key for a channel PSK as OTS holds it.

    The API stores PSKs URL-safe base64 encoded (with - and _) and puts the raw bytes in
    the running config when a channel is added, so accept both, and standard base64 too.
    """
    if isinstance(psk, (bytes, bytearray)):
        key = bytes(psk)
    else:
        key = base64.urlsafe_b64decode(psk.strip().encode("ascii"))
    if key == b"\x01":
        return DEFAULT_CHANNEL_KEY
    return key


def linked_uids(xml: str) -> list:
    """UIDs of the items a CoT event links to, such as the target of a t-x-d-d delete."""
    try:
        event = ET.fromstring(xml)
    except ET.ParseError:
        return []
    return [link.attrib["uid"] for link in event.iter("link") if link.attrib.get("uid")]


def strip_xml_declaration(xml: str) -> str:
    """CoT for a TAK stream must not carry an XML declaration in the middle of the stream."""
    return re.sub(r"^\s*<\?xml[^>]*\?>\s*", "", xml)


def legacy_text(packet, value: bytes) -> str:
    """Read a text field of a legacy TAKPacket (portnum 72).

    Firmware before 2.8 sends these fields unishox2-compressed and sets is_compressed.
    Uncompressed packets (from firmware 2.8 or from OTS itself) carry plain UTF-8.
    """
    if packet.is_compressed:
        return unishox2.decompress(value, len(value))
    return value.decode("utf-8", "replace")


def legacy_bytes(text: str | None) -> bytes:
    """Encode a text field for an uncompressed legacy TAKPacket (is_compressed = False).

    Firmware 2.8 doesn't decompress portnum 72 any more, so a unishox2-compressed field
    shows up as garbage in the Meshtastic apps. Firmware 2.7 passes uncompressed packets
    from the mesh through to the app unchanged, so plain UTF-8 works on both.
    """
    return (text or "").encode("utf-8")


def fit_legacy_chat(tak_packet, max_bytes: int = MAX_DATA_PAYLOAD_BYTES) -> bool:
    """Shorten an uncompressed legacy GeoChat TAKPacket until it fits one Meshtastic packet.

    Radios drop a Data.payload over 233 bytes. Returns True if the message was shortened.
    """
    message = tak_packet.chat.message
    if len(tak_packet.SerializeToString()) <= max_bytes:
        return False
    while message and len(tak_packet.SerializeToString()) > max_bytes:
        excess = len(tak_packet.SerializeToString()) - max_bytes
        message = message[: max(len(message) - excess, 0)]
        # Don't leave half of a UTF-8 character at the end
        message = message.decode("utf-8", "ignore").encode("utf-8")
        tak_packet.chat.message = message
    return True


class TakV2Error(Exception):
    """A TAK V2 payload could not be decoded or encoded."""


class TakV2FragmentError(TakV2Error):
    """The payload is one fragment of a multi-frame message, which isn't supported yet."""


def is_available() -> bool:
    """True when meshtastic-tak imported cleanly."""
    return IMPORT_ERROR is None


@dataclass
class DecodedTakV2:
    """A decoded TAK V2 packet and the CoT XML rebuilt from it."""

    packet: object
    variant: str
    cot_type: str
    uid: str
    callsign: str
    xml: str
    dest_callsigns: list = field(default_factory=list)

    @property
    def is_pli(self) -> bool:
        return self.variant == PLI

    @property
    def is_delete(self) -> bool:
        return self.cot_type == "t-x-d-d"

    @property
    def chat_sender_uid(self) -> str | None:
        """The sender's TAK UID, from the GeoChat event UID GeoChat.<sender>.<room>.<id>."""
        parts = self.uid.split(".", 3)
        if self.variant == CHAT and len(parts) == 4 and parts[0] == "GeoChat":
            return parts[1]
        return None

    @property
    def chatroom(self) -> str | None:
        """The chatroom: "All Chat Rooms", or the recipient's UID for a direct message."""
        parts = self.uid.split(".", 3)
        if self.variant == CHAT and len(parts) == 4 and parts[0] == "GeoChat":
            return parts[2]
        return None

    @property
    def is_broadcast_chat(self) -> bool:
        return self.chatroom == ALL_CHAT_ROOMS


@dataclass
class EncodedTakV2:
    """A CoT event encoded as a TAK V2 wire payload."""

    payload: bytes
    variant: str
    uid: str
    remarks_stripped: bool = False
    stale_seconds: int = 0
    # Hash of the packet without its timing fields, so a re-sent but unchanged item
    # (ATAK's Auto Send) hashes the same each time.
    content_digest: bytes = b""


def _variant_of(packet, cot_type: str) -> str:
    variant = packet.WhichOneof("payload_variant")
    if variant:
        return variant
    # PLI has no payload arm in TAKPacketV2. Per the SDK's wire format, a packet without
    # one is a position report only when its type is a friendly atom ("a-f-..."). Other
    # envelope-only atoms (for example an a-u-* detection without a parent link) are map
    # items, and other types (for example a t-x-d-d delete) are neither.
    if cot_type.startswith("a-f-"):
        return PLI
    if cot_type.startswith("a-"):
        return ATOM
    return NO_PAYLOAD


def _strip_untrusted_detail(xml: str) -> str:
    """Remove mission destinations and video streams from mesh supplied raw detail."""
    try:
        event = ET.fromstring(xml)
    except ET.ParseError as e:
        raise TakV2Error(f"TAK V2 payload decoded to malformed XML: {e}") from e

    detail = event.find("detail")
    if detail is None:
        return xml

    changed = False
    for parent in list(detail.iter()):
        for child in list(parent):
            # Compare local names: cot_parser's BeautifulSoup ignores namespaces, so
            # <dest xmlns="urn:x" mission="..."/> would otherwise slip through
            name = child.tag.rpartition("}")[2] if isinstance(child.tag, str) else ""
            if name in _UNTRUSTED_DETAIL_TAGS or (
                name == "dest" and ("mission" in child.attrib or "uid" in child.attrib)
            ):
                parent.remove(child)
                changed = True
    return ET.tostring(event, encoding="unicode") if changed else xml


class TakV2Codec:
    """Converts TAK V2 wire payloads to CoT XML and back.

    Each instance loads the SDK's zstd dictionaries once. Instances are not
    thread safe; give each consumer thread or process its own.
    """

    def __init__(self):
        if IMPORT_ERROR is not None:
            raise TakV2Error(f"meshtastic-tak is not available ({IMPORT_ERROR}), {INSTALL_HINT}")
        self._compressor = TakCompressor()
        self._builder = CotXmlBuilder()
        self._parser = CotXmlParser()

    def decode(self, payload: bytes) -> DecodedTakV2:
        """Decode a portnum 78 payload into CoT XML that OTS can store and route."""
        if not payload:
            raise TakV2Error("Empty TAK V2 payload")
        if payload[0] == FRAGMENT_FLAGS_BYTE:
            raise TakV2FragmentError("TAK V2 fragment frames are not supported yet")

        try:
            packet = self._compressor.decompress(bytes(payload))
            xml = normalize_cot_xml(self._builder.build(packet))
        except TakV2Error:
            raise
        except BaseException as e:
            raise TakV2Error(f"Failed to decode TAK V2 payload: {e}") from e

        cot_type = CotTypeMapper.type_to_string(packet.cot_type_id) or packet.cot_type_str or ""
        variant = _variant_of(packet, cot_type)
        if variant not in _KEEP_CONTACT_ENDPOINT:
            xml = _CONTACT_ENDPOINT.sub(r"\1", xml, count=1)
        # Also rejects anything that isn't well formed, as EudHandler does for TCP clients
        xml = _strip_untrusted_detail(xml)

        dest_callsigns = []
        if packet.HasField("marti"):
            dest_callsigns = [d for d in packet.marti.dest_callsign if d]

        return DecodedTakV2(
            packet=packet,
            variant=variant,
            cot_type=cot_type,
            uid=packet.uid,
            callsign=packet.callsign,
            xml=xml,
            dest_callsigns=dest_callsigns,
        )

    def encode(self, cot_xml: str) -> EncodedTakV2:
        """Encode a CoT event for the mesh, the same way the Meshtastic apps do.

        Raises TakV2Error if the event can't be parsed or doesn't fit in one LoRa
        frame even after its remarks are dropped.
        """
        if len(cot_xml) > MAX_ENCODE_INPUT_CHARS:
            raise TakV2Error(f"CoT is too large for the mesh ({len(cot_xml)} characters)")

        try:
            # Shortening long runs of whitespace keeps the SDK's sanitizer regexes fast while
            # leaving line breaks and normal spacing in remarks alone
            bounded = _LONG_WHITESPACE.sub(lambda m: m.group(0)[:8], cot_xml)
            clean = strip_non_essential_for_mesh(normalize_cot_xml(bounded))
            packet = self._parser.parse(clean)
            cot_type = CotTypeMapper.type_to_string(packet.cot_type_id) or packet.cot_type_str or ""
            if (
                cot_type.startswith(MIN_MESH_STALE_TYPE_PREFIXES)
                and packet.stale_seconds < MIN_MESH_STALE_SECONDS
            ):
                packet.stale_seconds = MIN_MESH_STALE_SECONDS
            result = self._compressor.compress_with_remarks_fallback_detailed(
                packet, MAX_WIRE_PAYLOAD_BYTES
            )
        except BaseException as e:
            raise TakV2Error(f"Failed to encode CoT as TAK V2: {e}") from e

        variant = _variant_of(packet, cot_type)
        if result.wire_payload is None:
            raise TakV2Error(
                f"{variant} {packet.uid} does not fit in {MAX_WIRE_PAYLOAD_BYTES} bytes"
            )
        timeless = type(packet)()
        timeless.CopyFrom(packet)
        timeless.ClearField("start_epoch_lo14")
        timeless.stale_seconds = 0
        return EncodedTakV2(
            payload=result.wire_payload,
            variant=variant,
            uid=packet.uid,
            remarks_stripped=result.remarks_stripped,
            stale_seconds=packet.stale_seconds,
            content_digest=hashlib.sha256(timeless.SerializeToString(deterministic=True)).digest(),
        )


class RecentKeys:
    """Remembers keys for a while so duplicate mesh packets can be dropped.

    The same LoRa packet can reach OTS more than once: from several MQTT gateways,
    or again when the sending radio retransmits a broadcast nobody acknowledged.
    """

    def __init__(self, ttl_seconds: float = 600, max_size: int = 4096, clock=time.monotonic):
        self.ttl_seconds = ttl_seconds
        self.max_size = max_size
        self._clock = clock
        self._keys: OrderedDict = OrderedDict()

    def seen(self, key) -> bool:
        """Return True if key was seen within the TTL, otherwise remember it and return False."""
        now = self._clock()
        while self._keys:
            oldest_key, added = next(iter(self._keys.items()))
            if now - added < self.ttl_seconds and len(self._keys) < self.max_size:
                break
            self._keys.popitem(last=False)

        if key in self._keys:
            return True
        self._keys[key] = now
        return False


class MapItemThrottle:
    """Limits how much map item traffic OTS puts on the mesh.

    Each LoRa copy of an item costs one to two seconds of airtime per hop on LONG_FAST.

    - An unchanged item (ATAK's Auto Send re-broadcasts about every 60 seconds) is only
      re-sent after min_interval_seconds, or sooner if its stale time is shorter, so mesh
      receivers get a refresh before they drop it.
    - A changed item is sent at most every changed_interval_seconds, except CASEVAC and
      emergencies.
    - At most max_per_minute items are sent in any 60 seconds, so a client that sends many
      distinct items can't flood the channel. CASEVAC and emergencies count toward the limit
      but are never held back by it.

    State is kept in memory, so each cot_parser process throttles on its own.
    """

    def __init__(
        self,
        min_interval_seconds: float = 300,
        changed_interval_seconds: float = 30,
        max_per_minute: int = 10,
        max_size: int = 4096,
        clock=time.monotonic,
    ):
        self.min_interval_seconds = min_interval_seconds
        self.changed_interval_seconds = changed_interval_seconds
        self.max_per_minute = max_per_minute
        self.max_size = max_size
        self._clock = clock
        self._sent: OrderedDict = OrderedDict()
        self._recent_sends: list = []
        # Latest held back version of changed or capped items, sent by due() when allowed
        self._pending: OrderedDict = OrderedDict()

    def should_send(
        self, uid: str, content_digest: bytes, variant: str = "", stale_seconds: int = 0
    ) -> bool:
        now = self._clock()

        previous = self._sent.get(uid)
        if previous is not None:
            sent_at, previous_digest = previous
            if previous_digest == content_digest:
                interval = self.min_interval_seconds
                if stale_seconds:
                    interval = min(interval, max(stale_seconds, 45) / 2)
                if now - sent_at < interval:
                    return False
            elif variant not in URGENT_VARIANTS and now - sent_at < self.changed_interval_seconds:
                return False

        self._recent_sends = [t for t in self._recent_sends if now - t < 60]
        if (
            variant not in URGENT_VARIANTS
            and self.max_per_minute
            and len(self._recent_sends) >= self.max_per_minute
        ):
            return False

        self._recent_sends.append(now)
        self._sent[uid] = (now, content_digest)
        self._sent.move_to_end(uid)
        while len(self._sent) > self.max_size:
            self._sent.popitem(last=False)
        return True

    def offer(
        self, uid: str, content_digest: bytes, variant: str = "", stale_seconds: int = 0, item=None
    ) -> bool:
        """Like should_send(), but a changed or new item that is held back is kept, latest
        version per UID, so due() can send it once the throttle allows. Unchanged repeats
        aren't kept: the client repeats them anyway."""
        if self.should_send(uid, content_digest, variant, stale_seconds):
            self._pending.pop(uid, None)
            return True

        previous = self._sent.get(uid)
        if previous is None or previous[1] != content_digest:
            self._pending[uid] = (content_digest, variant, stale_seconds, item)
            self._pending.move_to_end(uid)
            while len(self._pending) > self.max_size:
                self._pending.popitem(last=False)
        return False

    def due(self) -> list:
        """Held back items that may be sent now. Returned items are recorded as sent."""
        ready = []
        for uid, (digest, variant, stale_seconds, item) in list(self._pending.items()):
            if self.should_send(uid, digest, variant, stale_seconds):
                del self._pending[uid]
                ready.append(item)
        return ready
