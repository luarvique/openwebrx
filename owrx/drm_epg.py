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

import base64
import binascii
import posixpath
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
                  "logo_colour_square", "logo_mono_rectangle",
                  "logo_colour_rectangle", "logo_colour_rectangle"],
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
_LOGO_SIZE_RE = re.compile(r"(\d{1,4})\s*[xX\u00d7]\s*(\d{1,4})")
_XML_INVALID_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_NUMERIC_ID_RE = re.compile(r"(?:0[xX])?[0-9A-Fa-f.]+")


def _xml_safe(text) -> str:
    """Remove characters that are illegal in XML 1.0."""
    return _XML_INVALID_RE.sub("", str(text))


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
        # Unknown / vendor element: skip it by its length instead of
        # discarding the whole EPG object (DecDRM does the same in parse_sdc).
        return None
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
            child = _decode_element(cval, ctag, tokens, default_id, depth + 1)
            if child is not None:
                node["children"].append(child)
        elif ctag == 1:                     # CDATA
            node["text"] += _decode_string(cval, tokens)
    return node


def _node_to_xml(node) -> str:
    attrs = "".join(
        " {}={}".format(k, quoteattr(_xml_safe(v)))
        for k, v in node["attrs"].items()
    )
    content = escape(_xml_safe(node["text"])) + "".join(
        _node_to_xml(c) for c in node["children"]
    )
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
    logos = []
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
            # ETSI TS 102 818 puts the start time in
            # <location><time time="..." duration="..."/></location>;
            # some encoders place <time> directly under <programme>.
            # Search the whole programme subtree so both layouts work
            # (CNR-1 6030 kHz EHB uses <location><time>).
            time_elem = next(
                (c for c in elem.iter()
                 if _localname(c.tag) in ("time", "relativeTime")), None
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
            if _localname(child.tag) == "multimedia":
                logos.append({
                    "url": child.attrib.get("url", ""),
                    "mime": child.attrib.get("mimeValue", ""),
                    "type": child.attrib.get("type", ""),
                    "width": child.attrib.get("width", ""),
                    "height": child.attrib.get("height", ""),
                    "serviceId": service_id or "",
                })
            walk(child, service_id)

    walk(root)
    return services, programmes, logos


def service_fullname_from_xml(root) -> str:
    """Return the broadcaster's full service name carried in the EPG.

    Some DRM stations (CNR_1 6030 kHz) put a human readable station name in
    the <service id="..."> attribute where ETSI TS 102 818 expects a service
    identifier, and repeat it in <shortDescription>. Prefer the attribute,
    then the leading part of the short description.
    """
    elements = list(root.iter())
    # Only serviceInformation (EIB) has <service> elements; an EHB schedule
    # is just programmes and must not contribute a station name.
    if not any(_localname(e.tag) == "service" for e in elements):
        return ""
    for elem in elements:
        if _localname(elem.tag) == "service":
            sid = _xml_safe(elem.attrib.get("id", "")).strip()
            if sid and not _NUMERIC_ID_RE.fullmatch(sid):
                return sid
    for elem in elements:
        if _localname(elem.tag) == "shortDescription":
            text = _xml_safe((elem.text or "").strip())
            if text:
                return re.split(r"[\uff0c,\u3001;\uff1b]", text, 1)[0].strip()
    return ""


def service_name_from_xml(root) -> str:
    """Return the short service name carried by the EIB (e.g. "中国之声").

    CNR_1 puts the full name ("中央人民广播电台第一套节目") in the
    <service id="..."> attribute and the short on-air name in
    <service><shortName>, which is what the listener recognises.  An EHB
    schedule has no <service> element and yields an empty string.
    """
    for elem in root.iter():
        if _localname(elem.tag) != "service":
            continue
        name = _xml_safe(_text_of(elem, ("shortName", "mediumName", "longName"))).strip()
        if name:
            return name
    return ""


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
            # Some broadcasters emit service IDs as raw bytes that are not
            # valid UTF-8.  Sanitise before parsing so one bad byte does not
            # discard the whole serviceInformation (and its logo references).
            text = _xml_safe(stripped.decode("utf-8", errors="replace"))
            root = ElementTree.fromstring(text.encode("utf-8"))
            services, programmes, logos = _collect_from_xml(root)
            return {
                "services": services,
                "programmes": programmes,
                "logos": logos,
                "station_name": service_fullname_from_xml(root),
                "service_name": service_name_from_xml(root),
                "xml": text,
            }
        rtag, rval, _ = _parse_tlv(data, 0)
        # tag 2 == <epg> (EHB schedule), tag 3 == <serviceInformation>
        # (EIB service information, used e.g. by CNR_1 6030 kHz).
        if rtag not in (2, 3):
            return None
        node = _decode_element(rval, rtag, [b""] * 20, 0, 0)
        if node is None:
            return None
        root = ElementTree.fromstring(_node_to_xml(node))
        services, programmes, logos = _collect_from_xml(root)
        return {
            "services": services,
            "programmes": programmes,
            "logos": logos,
            "station_name": service_fullname_from_xml(root),
            "service_name": service_name_from_xml(root),
            "xml": _node_to_xml(node),
        }
    except (ValueError, ElementTree.ParseError, IndexError, KeyError) as exc:
        logger.warning("unable to decode DRM EPG object: %s", exc)
        return None


def logo_size_from_name(text: str):
    """Extract a (width, height) pair from a file name or URL, if present."""
    m = _LOGO_SIZE_RE.search(text or "")
    if not m:
        return None
    try:
        return int(m.group(1)), int(m.group(2))
    except ValueError:
        return None


def _logo_basename(url: str) -> str:
    url = (url or "").strip().split("#", 1)[0].split("?", 1)[0].replace("\\", "/")
    if url.lower().startswith("cid:"):
        url = url[4:]
    return posixpath.basename(url).lower()


def epg_logo_references(epg: dict):
    """Return external logo references of a decoded EPG object, best first.

    ETSI TS 102 818 normally delivers logos by URL reference.  DRM
    broadcasters such as CNR_1 put the <multimedia> element in the
    serviceInformation / ensemble / service mediaDescription, and the image
    bytes arrive later through the MOT Broadcast Website application.  Keep
    the reference (file name, type, size) so the MOT object can be matched.
    """
    if not isinstance(epg, dict):
        return []
    refs = []
    seen = set()
    for mm in epg.get("logos", []):
        url = (mm.get("url") or "").strip()
        if not url or url.lower().startswith("data:"):
            continue
        name = _logo_basename(url)
        if not name or name in seen:
            continue
        seen.add(name)
        try:
            width = int(mm.get("width") or 0)
        except (TypeError, ValueError):
            width = 0
        try:
            height = int(mm.get("height") or 0)
        except (TypeError, ValueError):
            height = 0
        size = (width, height) if width and height else logo_size_from_name(name)
        typ = (mm.get("type") or "").lower()
        score = 0
        if "logo" in typ or "logo" in name:
            score += 100
        if size == (320, 240):
            score += 60
        elif size and size[0] >= 112 and size[1] >= 32:
            score += 20
        if size:
            score += min(size[0] * size[1] // 10000, 20)
        refs.append({
            "url": url,
            "name": name,
            "type": typ,
            "width": size[0] if size else 0,
            "height": size[1] if size else 0,
            "serviceId": mm.get("serviceId", ""),
            "score": score,
        })
    refs.sort(key=lambda r: -r["score"])
    return refs


def match_logo_name(name: str, references):
    """Return (score, reference) for a MOT object name; score 0 = no match."""
    cand = _logo_basename(name)
    if not cand:
        return 0, None
    csize = logo_size_from_name(cand)
    best = (0, None)
    for rank, ref in enumerate(references or []):
        rname = ref.get("name") or ""
        rsize = (ref.get("width"), ref.get("height"))
        if not all(rsize):
            rsize = logo_size_from_name(rname)
        same_name = cand == rname or cand.endswith(rname) or rname.endswith(cand)
        # Explicit sizes in the EPG are authoritative: a 32x32 object must not
        # be used to satisfy a 320x240 reference.
        if csize and rsize and csize != rsize and not same_name:
            continue
        if cand == rname:
            score = 1000
        elif cand.endswith(rname) or rname.endswith(cand):
            score = 900
        elif csize and rsize and csize == rsize and ("logo" in cand or "logo" in rname):
            score = 800
        elif csize and rsize and csize == rsize:
            score = 700
        elif "logo" in cand and "logo" in rname:
            score = 400
        else:
            continue
        score += ref.get("score", 0) - rank
        if score > best[0]:
            best = (score, ref)
    return best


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


def extract_logo_from_epg(epg: dict, max_bytes: int = 512 * 1024):
    """Extract a station logo embedded in a decoded EPG object, if any.

    ETSI TS 102 818 normally references logos by URL, delivered as separate
    MOT objects (see ``epg_logo_references``). Some broadcasters embed a data
    URI or base64 image directly in the multimedia url attribute; recover it
    here so the logo can be shown above the service list as well.  Multimedia
    elements at service / ensemble level are checked too, not only the ones
    inside <programme>.
    """
    if not isinstance(epg, dict):
        return None
    multimedia = list(epg.get("logos", []))
    for prog in epg.get("programmes", []):
        multimedia.extend(prog.get("multimedia", []))
    for mm in multimedia:
        url = (mm.get("url") or "").strip()
        mime = (mm.get("mime") or "").split(";")[0].strip().lower()
        if not url:
            continue
        data = None
        if url.lower().startswith("data:"):
            header, sep, payload = url.partition(",")
            if not sep:
                continue
            if not mime and ";" in header:
                mime = header[5:].split(";")[0].strip().lower()
            if ";base64" in header.lower():
                try:
                    data = base64.b64decode(payload, validate=True)
                except (binascii.Error, ValueError):
                    continue
        elif mime.startswith("image/"):
            try:
                data = base64.b64decode(url, validate=True)
            except (binascii.Error, ValueError):
                continue
        if not data or len(data) > max_bytes:
            continue
        # Require a real image signature, not just a MIME hint.
        detected = detect_image_mime(data, "")
        if detected:
            return {
                "mime": detected,
                "data": base64.b64encode(data).decode("ascii"),
            }
    return None
