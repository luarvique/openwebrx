"""Decoder for DRM/DAB EPG MOT objects and MOT slideshow image detection.

Dream 2.3.x (wwek/dream) publishes decoded MOT payloads on its status socket as

    "media_content": {
        "program_guide": {"timestamp": ..., "name": ..., "description": ...,
                          "size": ..., "data": "<base64 of MOT body>"},
        "slideshow":     {"timestamp": ..., "name": ..., "mime": ...,
                          "size": ..., "data": "<base64 of MOT body>"}
    }

The EPG MOT body is normally the compact binary TLV representation defined by
ETSI TS 102 818 / ETSI TS 102 256 ("XML decompression"), not plain XML.  This
module decodes that TLV stream into both an XML document and a small JSON-friendly
structure that the web client can render directly.  Plain UTF-8 XML EPG objects
are supported as well, since some broadcasters transmit XML without compression.

The TLV tables and value decoding follow the algorithm in Dream's
``src/util-QT/epgdec.cpp`` (GPLv2, BBC / Julian Cable), reimplemented in Python
for OpenWebRX+.
"""

from datetime import date, timedelta
from xml.etree import ElementTree
from xml.sax.saxutils import escape, quoteattr

import logging
import re

logger = logging.getLogger(__name__)

MAX_EPG_BYTES = 512 * 1024
MAX_DEPTH = 32

# Attribute value decoding kinds
STRING = "string"
U16 = "u16"
U24 = "u24"
DATETIME = "datetime"
DURATION = "duration"
SID = "sid"
GENRE = "genre"
BITRATE = "bitrate"
ENUM = "enum"
NONE = "none"

# ETSI TS 102 818 enumerated values (1-based, index 0 unused)
ENUMS = {
    "system": [None, "DAB", "DRM"],
    "group_type": [None, "series", "show", "programConcept", "magazine",
                   "programCompilation", "otherCollection", "otherChoice", "topic"],
    "protocol": [None, "URL", "DAB", "DRM"],
    "link_type": [None, "identical", "more", "less", "similar"],
    "id_type": [None, "primary", "alternative"],
    "format": [None, "audio", "DLS", "MOTSlideshow", "MOTBWS", "TPEG", "DGPS",
               "proprietary"],
    "bearer_type": [None, "primary", "secondary"],
    "ca_type": [None, "none", "unspecified"],
    "on_air": [None, "on-air", "off-air"],
    "yes_no": [None, "no", "yes"],
    "logo_type": [None, "logo_unrestricted", "logo_mono_square",
                  "logo_colour_square", "logo_mono_rectangle"],
    "genre_type": [None, "main", "secondary", "other"],
}

CLASSIFICATION_SCHEMES = [
    None, "IntentionCS", "FormatCS", "ContentCS", "IntendedAudienceCS",
    "OriginationCS", "ContentalertCS", "MediaTypeCS", "AtmosphereCS",
]

# (name, kind, enum_key)
_A_EPG = [("system", ENUM, "system"), ("id", STRING, None)]
_A_SCH = [("version", U16, None), ("creationTime", DATETIME, None),
          ("originator", STRING, None)]
_A_SI = [("version", U16, None), ("creationTime", DATETIME, None),
         ("originator", STRING, None), ("serviceProvider", STRING, None),
         ("system", ENUM, "system")]
_A_NAME = [("xml:lang", STRING, None)]
_A_PROGRAMME = [("id", STRING, None), ("shortId", U24, None),
                ("version", U16, None), ("recommendation", ENUM, "yes_no"),
                ("broadcast", ENUM, "on_air"), ("notUsed", NONE, None),
                ("xml:lang", STRING, None), ("bitrate", STRING, None)]
_A_TIME = [("time", DATETIME, None), ("duration", DURATION, None),
           ("actualTime", DATETIME, None), ("actualDuration", DURATION, None)]
_A_LINK = [("url", STRING, None), ("mimeValue", STRING, None),
           ("xml:lang", STRING, None), ("description", STRING, None),
           ("expiryTime", DATETIME, None)]
_A_SCOPE = [("startTime", DATETIME, None), ("stopTime", DATETIME, None)]
_A_SERVICE_SCOPE = [("id", SID, None), ("trigger", U16, None)]
_A_FREQUENCY = [("type", ENUM, "id_type"), ("kHz", U24, None)]
_A_SERVICE = [("id", STRING, None), ("type", ENUM, "bearer_type")]
_A_MULTIMEDIA = [("mimeValue", STRING, None), ("xml:lang", STRING, None),
                 ("url", STRING, None), ("type", ENUM, "logo_type"),
                 ("width", U16, None), ("height", U16, None)]
_A_GROUP = [("shortId", U24, None), ("version", U16, None),
            ("type", ENUM, "group_type"), ("numOfItems", U16, None)]
_A_GENRE = [("href", GENRE, None), ("type", ENUM, "genre_type")]
_A_ALTERNATE = [("protocol", ENUM, "protocol"), ("type", ENUM, "link_type"),
                ("url", STRING, None)]
_A_MEMBER = [("id", STRING, None), ("shortId", U24, None),
             ("index", U16, None)]
_A_CA = [("type", ENUM, "ca_type")]

# Element tag -> (element name, attribute table)
# Tags 0x06..0x7f are child elements; >=0x80 are attributes (low nibble = index).
ELEMENTS = {
    2: ("epg", _A_EPG),
    3: ("serviceInformation", _A_SI),
    16: ("shortName", _A_NAME),
    17: ("mediumName", _A_NAME),
    18: ("longName", _A_NAME),
    19: ("mediaDescription", []),
    20: ("genre", _A_GENRE),
    21: ("CA", _A_CA),
    22: ("keywords", _A_NAME),
    23: ("memberOf", _A_MEMBER),
    24: ("link", _A_LINK),
    25: ("location", []),
    26: ("shortDescription", _A_NAME),
    27: ("longDescription", _A_NAME),
    28: ("programme", _A_PROGRAMME),
    32: ("programmeGroups", _A_SCH),
    33: ("schedule", _A_SCH),
    34: ("alternateSource", _A_ALTERNATE),
    35: ("programmeGroup", _A_GROUP),
    36: ("scope", _A_SCOPE),
    37: ("serviceScope", _A_SERVICE_SCOPE),
    38: ("ensemble", _A_FREQUENCY),
    39: ("frequency", [("version", U16, None), ("format", ENUM, "format"),
                       ("notUsed", NONE, None), ("bitrate", BITRATE, None)]),
    40: ("service", _A_SERVICE),
    41: ("serviceID", _A_FREQUENCY),
    42: ("epgLanguage", _A_NAME),
    43: ("multimedia", _A_MULTIMEDIA),
    44: ("time", _A_TIME),
    45: ("bearer", _A_SERVICE_SCOPE),
    46: ("programmeEvent", _A_PROGRAMME),
    47: ("relativeTime", _A_TIME),
    48: ("simulcast", _A_EPG),
}

ALLOWED_IMAGE_MIMES = ("image/jpeg", "image/png", "image/gif", "image/webp")
_DURATION_RE = re.compile(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$")


def _parse_tlv(data: bytes, pos: int):
    """Read one TLV record; return (tag, value_bytes, next_pos)."""
    if pos + 2 > len(data):
        raise ValueError("truncated TLV header")
    tag = data[pos]
    length = data[pos + 1]
    pos += 2
    if length == 0xFE:
        if pos + 2 > len(data):
            raise ValueError("truncated 16-bit TLV length")
        length = int.from_bytes(data[pos:pos + 2], "big")
        pos += 2
    elif length == 0xFF:
        if pos + 3 > len(data):
            raise ValueError("truncated 24-bit TLV length")
        length = int.from_bytes(data[pos:pos + 3], "big")
        pos += 3
    if pos + length > len(data):
        raise ValueError("truncated TLV value")
    return tag, data[pos:pos + length], pos + length


def _parse_token_table(value: bytes):
    """Parse ETSI TS 102 818 string token table (tag 4)."""
    tokens = [b""] * 20
    pos = 0
    while pos + 2 <= len(value):
        tok = value[pos]
        tlen = value[pos + 1]
        pos += 2
        if tok < 20 and pos + tlen <= len(value):
            tokens[tok] = value[pos:pos + tlen]
        pos += tlen
    return tokens


def _decode_string(value: bytes, tokens):
    """Expand string tokens (bytes 1..19) and decode UTF-8 text."""
    out = bytearray()
    for byte in value:
        if 1 <= byte <= 19 and byte not in (0x09, 0x0A, 0x0D):
            out += tokens[byte]
        else:
            out.append(byte)
    return out.decode("utf-8", errors="replace")


def _mjd_to_date(mjd: int) -> date:
    """Modified Julian Day -> Gregorian date (MJD 40587 = 1970-01-01)."""
    return date(1970, 1, 1) + timedelta(days=mjd - 40587)


def _decode_datetime(value: bytes) -> str:
    """Decode ETSI TS 102 371 timePoint into a UTC ISO-8601 string.

    Bit layout (long form, 32 bits):
        1 rfa | 17 MJD | 1 rfa | 1 LTO flag | 1 UTC flag | 5 hours | 6 minutes
    If UTC flag = 1, the next 16 bits carry 6 seconds + 10 rfa; if LTO flag = 1,
    a further 8 bits carry 2 rfa | 1 sign | 5 half-hours.  Because the encoded
    clock is UTC, we normalize everything to UTC ("Z") and let the browser
    convert to the listener's local timezone.
    """
    if len(value) < 4:
        return ""
    raw32 = int.from_bytes(value[0:4], "big")
    mjd = (raw32 >> 14) & 0x1FFFF
    lto_flag = bool(raw32 & (1 << 12))
    utc_flag = bool(raw32 & (1 << 11))
    hours = (raw32 >> 6) & 0x1F
    minutes = raw32 & 0x3F
    seconds = 0
    idx = 4
    if utc_flag and len(value) > idx:
        seconds = value[idx] >> 2
        idx += 2
    if lto_flag:
        idx += 1
    if hours >= 24:
        hours -= 24
        mjd += 1
    d = _mjd_to_date(mjd)
    return "{:04d}-{:02d}-{:02d}T{:02d}:{:02d}:{:02d}Z".format(
        d.year, d.month, d.day, hours, minutes, seconds
    )


def _decode_duration(value: bytes) -> str:
    if len(value) < 2:
        return ""
    total = int.from_bytes(value[0:2], "big")
    hours, rem = divmod(total, 3600)
    minutes, seconds = divmod(rem, 60)
    out = "PT"
    if hours:
        out += "{}H".format(hours)
    if minutes:
        out += "{}M".format(minutes)
    if seconds or total == 0:
        out += "{}S".format(seconds)
    return out


def duration_seconds(iso_duration: str) -> int:
    """Convert an ISO-8601 PTnHnMnS duration to seconds."""
    match = _DURATION_RE.match(iso_duration or "")
    if not match:
        return 0
    h, m, s = (int(x or 0) for x in match.groups())
    return h * 3600 + m * 60 + s


def _decode_attribute(spec, value: bytes, tokens):
    _, kind, enum_key = spec
    if kind == STRING:
        return _decode_string(value, tokens)
    if kind == U16 and len(value) >= 2:
        return str(int.from_bytes(value[0:2], "big"))
    if kind == U24 and len(value) >= 3:
        return str(int.from_bytes(value[0:3], "big"))
    if kind == DATETIME:
        return _decode_datetime(value)
    if kind == DURATION:
        return _decode_duration(value)
    if kind == SID and len(value) >= 3:
        return "{}.{}.{}".format(value[0], value[1], value[2])
    if kind == GENRE and len(value) >= 2:
        cs = value[0]
        if cs in CLASSIFICATION_SCHEMES and CLASSIFICATION_SCHEMES[cs]:
            return "urn:tva:metadata:cs:{}:2005:{}".format(
                CLASSIFICATION_SCHEMES[cs],
                ".".join(str(b) for b in value[1:])
            )
        return ""
    if kind == BITRATE and len(value) >= 2:
        return "{:.1f}".format(int.from_bytes(value[0:2], "big") / 10.0)
    if kind == ENUM and enum_key and len(value) >= 1:
        values = ENUMS[enum_key]
        idx = value[0]
        if 0 < idx < len(values):
            return values[idx]
        return "out of range"
    return ""


def _decode_element(data: bytes, tag: int, tokens, default_id: int, depth: int):
    """Decode one TLV element into a lightweight node dict."""
    if depth > MAX_DEPTH:
        raise ValueError("EPG TLV nesting limit exceeded")
    if tag not in ELEMENTS:
        raise ValueError("unknown EPG element tag {}".format(tag))
    name, attr_specs = ELEMENTS[tag]
    pos = 0
    end = len(data)
    attrs = {}
    for attr_name, kind, enum_key in attr_specs:
        if kind == ENUM and enum_key:
            values = ENUMS[enum_key]
            if len(values) > 1 and values[1]:
                attrs[attr_name] = values[1]

    # Attributes are TLV records with tag >= 0x80; low nibble is the index
    # into the element's attribute table.
    while pos < end and data[pos] >= 0x80:
        atag, aval, pos = _parse_tlv(data, pos)
        idx = atag & 0x0F
        if idx < len(attr_specs):
            attrs[attr_specs[idx][0]] = _decode_attribute(attr_specs[idx], aval, tokens)

    node = {"name": name, "attrs": attrs, "text": "", "children": []}
    while pos < end:
        ctag, cval, pos = _parse_tlv(data, pos)
        if ctag == 4:                       # string token table
            tokens = _parse_token_table(cval)
        elif ctag == 5 and len(cval) >= 3:  # default content id
            default_id = int.from_bytes(cval[0:3], "big")
        elif (2 <= ctag <= 3) or (5 < ctag < 0x80):  # child element
            node["children"].append(
                _decode_element(cval, ctag, tokens, default_id, depth + 1)
            )
        elif ctag == 1:                     # CDATA
            node["text"] += _decode_string(cval, tokens)
    return node


def _node_to_xml(node) -> str:
    attrs = "".join(
        " {}={}".format(k, quoteattr(str(v))) for k, v in node["attrs"].items()
    )
    content = escape(node["text"]) + "".join(_node_to_xml(c) for c in node["children"])
    if not content:
        return "<{}{}/>".format(node["name"], attrs)
    return "<{}{}>{}</{}>".format(node["name"], attrs, content, node["name"])


def _localname(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _text_of(elem, names):
    for child in elem:
        if _localname(child.tag) in names:
            text = (child.text or "").strip()
            if text:
                return text
    return ""


def _collect_from_xml(root):
    """Extract service and programme records from an ElementTree XML root."""
    services = []
    programmes = []
    provider = root.attrib.get("serviceProvider", "")

    def walk(elem, service_id=None):
        nonlocal provider
        tag = _localname(elem.tag)
        if tag == "serviceInformation":
            provider = elem.attrib.get("serviceProvider", provider)
        if tag == "service":
            sid = elem.attrib.get("id", "")
            services.append({
                "id": sid,
                "name": _text_of(elem, ("shortName", "mediumName", "longName")),
                "provider": provider,
            })
            service_id = sid
        if tag in ("programme", "programmeEvent"):
            time_elem = next(
                (c for c in elem if _localname(c.tag) in ("time", "relativeTime")), None
            )
            time_attrs = time_elem.attrib if time_elem is not None else {}
            start = time_attrs.get("time", time_attrs.get("startTime", ""))
            duration = time_attrs.get("duration", "")
            genre_elem = next(
                (c for c in elem if _localname(c.tag) == "genre"), None
            )
            descriptions = [
                _text_of(elem, ("shortDescription", "longDescription"))
            ]
            multimedia = [
                {"url": c.attrib.get("url", ""),
                 "mime": c.attrib.get("mimeValue", ""),
                 "type": c.attrib.get("type", "")}
                for c in elem if _localname(c.tag) == "multimedia"
            ]
            programmes.append({
                "serviceId": service_id,
                "id": elem.attrib.get("id", ""),
                "shortId": elem.attrib.get("shortId", ""),
                "title": _text_of(elem, ("shortName", "mediumName", "longName")),
                "description": next((d for d in descriptions if d), ""),
                "startTime": start,
                "duration": duration,
                "durationSeconds": duration_seconds(duration),
                "genre": (genre_elem.attrib.get("href", "") if genre_elem else ""),
                "multimedia": multimedia,
            })
        for child in elem:
            walk(child, service_id)

    walk(root)
    return services, programmes


def decode_epg(data: bytes):
    """Decode a DRM EPG MOT object (binary TLV or plain XML).

    Returns a dict with ``services``, ``programmes`` and ``xml`` keys, or
    ``None`` if ``data`` does not look like a valid EPG object.
    """
    if not data or len(data) > MAX_EPG_BYTES:
        return None
    try:
        stripped = data.lstrip()
        if stripped.startswith(b"<"):
            root = ElementTree.fromstring(stripped)
            services, programmes = _collect_from_xml(root)
            return {
                "services": services,
                "programmes": programmes,
                "xml": stripped.decode("utf-8", errors="replace"),
            }
        rtag, rval, _ = _parse_tlv(data, 0)
        if rtag != 2:  # tag 2 == <epg>
            return None
        node = _decode_element(rval, 2, [b""] * 20, 0, 0)
        root = ElementTree.fromstring(_node_to_xml(node))
        services, programmes = _collect_from_xml(root)
        return {
            "services": services,
            "programmes": programmes,
            "xml": _node_to_xml(node),
        }
    except (ValueError, ElementTree.ParseError, IndexError, KeyError) as exc:
        logger.warning("unable to decode DRM EPG object: %s", exc)
        return None


def detect_image_mime(data: bytes, mime_hint: str = ""):
    """Return a trusted image MIME type for a MOT slideshow object, or None."""
    if not data:
        return None
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    hint = (mime_hint or "").split(";")[0].strip().lower()
    if hint in ALLOWED_IMAGE_MIMES:
        return hint
    return None
