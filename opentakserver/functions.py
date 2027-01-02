import ipaddress
import json
import math
import re
from datetime import datetime, timezone
from urllib.parse import quote, urlparse
from xml.etree.ElementTree import Element, SubElement

from flask import current_app as app
from flask import has_app_context, has_request_context, request

ISO8601_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"
ISO8601_FORMAT_NO_MICROSECONDS = "%Y-%m-%dT%H:%M:%SZ"
affiliations = [
    "friendly",
    "hostile",
    "unknown",
    "pending",
    "assumed",
    "neutral",
    "suspect",
    "joker",
    "faker",
]

# For WTForms BooleanField, the default doesn't include 'False'
# https://wtforms.readthedocs.io/en/3.1.x/fields/?highlight=false_values#wtforms.fields.BooleanField
false_values = (False, "False", "false", "")


def get_tasking(cot_type):
    if re.match("^t-x-f", cot_type):
        return "remarks"
    if re.match("^t-x-s", cot_type):
        return "state/sync"
    if re.match("^t-s", cot_type):
        return "required"
    if re.match("^t-z", cot_type):
        return "cancel"
    if re.match("^t-x-c-c", cot_type):
        return "commcheck"
    if re.match("^t-x-c-g-d", cot_type):
        return "dgps"
    if re.match("^t-k-d", cot_type):
        return "destroy"
    if re.match("^t-k-i", cot_type):
        return "investigate"
    if re.match("^t-k-t", cot_type):
        return "target"
    if re.match("^t-k", cot_type):
        return "strike"
    if re.match("^t-", cot_type):
        return "tasking"
    return None


def get_affiliation(cot_type):
    if re.match("^t-", cot_type):
        return get_tasking(cot_type)
    if re.match("^a-f-", cot_type):
        return "friendly"
    if re.match("^a-h-", cot_type):
        return "hostile"
    if re.match("^a-u-", cot_type):
        return "unknown"
    if re.match("^a-p-", cot_type):
        return "pending"
    if re.match("^a-a-", cot_type):
        return "assumed"
    if re.match("^a-n-", cot_type):
        return "neutral"
    if re.match("^a-s-", cot_type):
        return "suspect"
    if re.match("^a-j-", cot_type):
        return "joker"
    if re.match("^a-k-", cot_type):
        return "faker"
    return None


def get_battle_dimension(cot_type):
    if re.match("^a-.-A", cot_type):
        return "airborne"
    if re.match("^a-.-G", cot_type):
        return "ground"
    if re.match("^a-.-G-I", cot_type):
        return "installation"
    if re.match("^a-.-S", cot_type):
        return "surface/sea"
    if re.match("^a-.-U", cot_type):
        return "subsurface"
    if re.match("^a-.-F", cot_type):
        return "sof"
    if re.match("^a-.-Z", cot_type):
        return "unknown"
    if re.match("^a-.-P", cot_type):
        return "space"
    return None


def parse_type(cot_type):
    if re.match("^a-.-G-I", cot_type):
        return "installation"
    if re.match("^a-.-G-E-V", cot_type):
        return "vehicle"
    if re.match("^a-.-G-E", cot_type):
        return "equipment"
    if re.match("^a-.-A-W-M-S", cot_type):
        return "sam"
    if re.match("^a-.-A-M-F-Q-r", cot_type):
        return "uav"


def cot_type_to_2525c(cot_type):
    mil_std_2525c = "s"
    cot_type_list = cot_type.split("-")
    cot_type_list.pop(0)  # this should always be letter a
    affiliation = cot_type_list.pop(0)
    battle_dimension = cot_type_list.pop(0)
    mil_std_2525c += affiliation
    mil_std_2525c += battle_dimension
    mil_std_2525c += "-"

    for letter in cot_type_list:
        if letter.isupper():
            mil_std_2525c += letter.lower()

    while len(mil_std_2525c) < 10:
        mil_std_2525c += "-"

    return mil_std_2525c


def datetime_from_iso8601_string(datetime_string: str | None) -> datetime:
    if not datetime_string:
        return datetime.now(timezone.utc)
    try:
        dt = datetime.strptime(datetime_string, ISO8601_FORMAT)
        dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        dt = datetime.strptime(datetime_string, ISO8601_FORMAT_NO_MICROSECONDS)
        dt = dt.replace(tzinfo=timezone.utc)
        return dt


def iso8601_string_from_datetime(datetime_object: datetime | None = None) -> str:
    if datetime_object:
        return datetime_object.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-2] + "Z"
    else:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-2] + "Z"


def iso8601_string_from_datetime_no_ms(datetime_object):
    if datetime_object:
        return datetime_object.strftime(ISO8601_FORMAT_NO_MICROSECONDS)
    else:
        return None


# Requires timestamp in seconds
def iso8601_string_from_unix_timestamp(timestamp: int) -> str:
    return (
        datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-2]
        + "Z"
    )


def unix_timestamp_from_iso8601_string(iso8601_string: str) -> int:
    dt = datetime_from_iso8601_string(iso8601_string)
    return math.floor(dt.timestamp() * 1000)


def generate_delete_cot(uid: str, cot_type: str) -> Element:
    now = datetime.now(timezone.utc)

    event = Element(
        "event",
        {
            "how": "h-g-i-g-o",
            "type": "t-x-d-d",
            "version": "2.0",
            "uid": uid,
            "start": iso8601_string_from_datetime(now),
            "time": iso8601_string_from_datetime(now),
            "stale": iso8601_string_from_datetime(now),
        },
    )
    SubElement(
        event, "point", {"ce": "9999999", "le": "9999999", "hae": "0", "lat": "0", "lon": "0"}
    )
    detail = SubElement(event, "detail")
    SubElement(detail, "link", {"relation": "p-p", "uid": uid, "type": cot_type})
    SubElement(
        detail,
        "_flow-tags_",
        {f"TAK-Server-{app.config.get('OTS_NODE_ID')}": iso8601_string_from_datetime(now)},
    )

    return event


def format_bytes(size_bytes: int | None):
    if size_bytes is None or size_bytes == 0:
        return "0B"
    size_name = ("B", "KB", "MB", "GB", "TB", "PB", "EB", "ZB", "YB")
    i = int(math.floor(math.log(size_bytes, 1024)))
    p = math.pow(1024, i)
    s = round(size_bytes / p, 2)
    return f"{s} {size_name[i]}"


def bytes_to_megabytes(size_bytes: int | None):
    if not size_bytes:
        return 0
    return round(size_bytes / 1024**2, 2)


def bytes_to_gigabytes(size_bytes: int | None):
    if not size_bytes:
        return 0
    return round(size_bytes / 1024**3, 2)


def rabbitmq_url(config) -> str:
    username = quote(config.get("OTS_RABBITMQ_USERNAME"), safe="")
    password = quote(config.get("OTS_RABBITMQ_PASSWORD"), safe="")
    return f"amqp://{username}:{password}@{config.get('OTS_RABBITMQ_SERVER_ADDRESS')}"


_HOSTNAME_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)


def normalize_server_address(address: str | None) -> str | None:
    """Validate and normalize a TAK server hostname or IP address."""
    if address is None:
        return None
    if not isinstance(address, str):
        raise ValueError("Server address must be a string")

    cleaned = address.strip()
    if not cleaned:
        return None

    if any(c.isspace() or ord(c) < 32 for c in cleaned):
        raise ValueError(f"Invalid server address: {address}")

    bare = cleaned[1:-1] if cleaned.startswith("[") and cleaned.endswith("]") else cleaned
    try:
        return str(ipaddress.ip_address(bare))
    except ValueError:
        pass

    if "://" in cleaned:
        parsed = urlparse(cleaned)
        if (
            parsed.scheme.lower() not in ("http", "https", "ssl", "tcp")
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or parsed.path not in ("", "/")
        ):
            raise ValueError(f"Invalid server address: {address}")
        # Accessing parsed.port raises ValueError if port is invalid.
        _ = parsed.port
        host = parsed.hostname
    else:
        cleaned_no_slash = cleaned.rstrip("/")
        if not cleaned_no_slash:
            raise ValueError(f"Invalid server address: {address}")
        parsed = urlparse(f"//{cleaned_no_slash}")
        if (
            parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or parsed.path != ""
        ):
            raise ValueError(f"Invalid server address: {address}")
        # Accessing parsed.port raises ValueError if port is invalid.
        _ = parsed.port
        host = parsed.hostname

    if not host:
        raise ValueError(f"Invalid server address: {address}")

    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        pass

    host = host.rstrip(".")
    if not host or len(host) > 253 or not _HOSTNAME_RE.match(host):
        raise ValueError(f"Invalid server address: {address}")

    return host.lower()


def get_server_address(
    override: str | None = None, config=None, fallback_url: str | None = None
) -> str | None:
    """Resolve the public TAK server address with override > config > request fallback."""
    if override is not None:
        normalized = normalize_server_address(override)
        if normalized:
            return normalized

    cfg = config if config is not None else (app.config if has_app_context() else None)
    if cfg and cfg.get("OTS_SERVER_ADDRESS"):
        try:
            normalized = normalize_server_address(cfg.get("OTS_SERVER_ADDRESS"))
            if normalized:
                return normalized
        except ValueError:
            pass

    if fallback_url is not None:
        return urlparse(fallback_url).hostname
    if has_request_context():
        return urlparse(request.url_root).hostname
    return None
