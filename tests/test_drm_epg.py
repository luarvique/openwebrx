"""Minimal self-contained tests for owrx.drm_epg (no pytest required)."""

import base64
import os
import pickle
import sys
from datetime import date

sys.path.insert(0, "..")
from owrx.drm_epg import (
    decode_epg, detect_image_mime, duration_seconds, extract_logo_from_epg,
    epg_logo_references, match_logo_name,
)
from csdr.chain.drm import Drm


def tlv(tag, value=b""):
    assert len(value) < 0xFE
    return bytes([tag, len(value)]) + value


def encode_datetime(mjd, hours, minutes, seconds=0):
    raw = ((mjd & 0x1FFFF) << 14) | (1 << 11) | (hours << 6) | minutes
    return raw.to_bytes(4, "big") + bytes([seconds << 2, 0])


def build_binary_epg():
    mjd = (date(2026, 12, 28) - date(1970, 1, 1)).days + 40587
    name = "中国之声".encode("utf-8")
    token_table = tlv(4, bytes([1, len(name)]) + name)

    time_elem = tlv(44,
                    tlv(0x80, encode_datetime(mjd, 1, 30, 0)) +
                    tlv(0x81, (1800).to_bytes(2, "big")))
    short_name = tlv(16, tlv(1, b"\x01"))
    programme = tlv(28, tlv(0x80, b"cnr1-1") + time_elem + short_name)
    schedule = tlv(33, tlv(0x80, b"\x00\x01") + programme)

    service = tlv(40, tlv(0x80, b"3EA") + short_name)
    service_info = tlv(3, tlv(0x83, b"CNR") + service)
    return tlv(2, tlv(0x80, b"\x02") + token_table + service_info + schedule)


def test_binary_tlv_epg():
    epg = decode_epg(build_binary_epg())
    assert epg is not None, "binary TLV EPG failed to decode"
    assert epg["services"][0]["name"] == "中国之声"
    assert epg["services"][0]["id"] == "3EA"
    assert epg["services"][0]["provider"] == "CNR"
    p = epg["programmes"][0]
    assert p["title"] == "中国之声"
    assert p["startTime"] == "2026-12-28T01:30:00Z"
    assert p["duration"] == "PT30M"
    assert p["durationSeconds"] == 1800
    assert "<epg" in epg["xml"]
    print("OK: binary TLV EPG ->", p)


def test_plain_xml_epg():
    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <epg system="DRM"><serviceInformation serviceProvider="CNR">
      <service id="3EA"><shortName>中国之声</shortName></service>
      <schedule><programme id="cnr1-2">
        <time time="2026-12-28T02:00:00Z" duration="PT1H"/>
        <shortName>新闻和报纸摘要</shortName>
      </programme></schedule>
    </serviceInformation></epg>""".encode("utf-8")
    epg = decode_epg(xml)
    assert epg is not None
    assert epg["services"][0]["name"] == "中国之声"
    assert epg["programmes"][0]["title"] == "新闻和报纸摘要"
    assert epg["programmes"][0]["durationSeconds"] == 3600
    print("OK: plain XML EPG ->", epg["programmes"][0])


def test_mime_detection():
    jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 16
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    assert detect_image_mime(jpeg) == "image/jpeg"
    assert detect_image_mime(png, "application/octet-stream") == "image/png"
    assert detect_image_mime(b"not an image") is None
    assert detect_image_mime(b"<html>") is None
    print("OK: MIME detection")


def test_invalid_payloads():
    assert decode_epg(b"") is None
    assert decode_epg(b"\x02\x10garbage") is None
    assert decode_epg(b"\x99\x00") is None
    assert duration_seconds("PT1H30M") == 5400
    print("OK: defensive checks")


def test_embedded_logo_from_epg():
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    uri = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
    xml = (
        '<epg system="DRM"><serviceInformation serviceProvider="CNR">'
        '<service id="3EA"><shortName>CNR-1</shortName></service>'
        '<schedule><programme id="p1"><shortName>News</shortName>'
        '<multimedia mimeValue="image/png" type="logo_unrestricted" url="'
        + uri + '"/>'
        '<multimedia mimeValue="image/jpeg" url="cid:logo.jpg"/>'
        '</programme></schedule></serviceInformation></epg>'
    ).encode("utf-8")
    epg = decode_epg(xml)
    assert epg is not None
    logo = extract_logo_from_epg(epg)
    assert logo is not None
    assert logo["mime"] == "image/png"
    assert base64.b64decode(logo["data"]) == png
    # A normal cid: reference cannot be resolved from the EPG alone.
    only_ref = decode_epg(
        b'<epg system="DRM"><multimedia mimeValue="image/jpeg" url="cid:logo.jpg"/></epg>'
    )
    assert extract_logo_from_epg(only_ref) is None
    print("OK: embedded logo from EPG")


class _CaptureWriter:
    def __init__(self):
        self.messages = []

    def write(self, data):
        self.messages.append(pickle.loads(data))


def _new_drm():
    d = Drm.__new__(Drm)
    d.metaWriter = _CaptureWriter()
    d.frequency = 13825000
    d.media = {}
    return d


def test_epg_lights_guide_and_logo():
    # Guide lights up as soon as a program_guide MOT object is seen, even if
    # its payload format is not decodable.
    d = _new_drm()
    d._onMediaContent({"program_guide": {"data": base64.b64encode(b"\x02\x10garbage").decode()}})
    assert d.media["epg"]["drm_media"] == "epg"
    status = {"media": {"program_guide": False}}
    d._onDrmStatus(status)
    assert status["media"]["program_guide"] is True
    assert "media_content" not in status

    # Embedded PNG logo inside EPG is extracted and rendered inline.
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40
    uri = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
    xml = (
        '<epg system="DRM"><serviceInformation><service id="3EA">'
        '<shortName>CNR-1</shortName></service><schedule><programme id="p1">'
        '<multimedia mimeValue="image/png" url="' + uri + '"/>'
        '</programme></schedule></serviceInformation></epg>'
    ).encode()
    d = _new_drm()
    d._onMediaContent({"program_guide": {"data": base64.b64encode(xml).decode(), "timestamp": 123}})
    assert any(m.get("drm_media") == "epg" for m in d.metaWriter.messages)
    assert d.media["logo"]["mime"] == "image/png"
    assert base64.b64decode(d.media["logo"]["data"]) == png

    # A separate MOT picture object (JPEG) overrides an EPG-embedded logo.
    jpg = b"\xff\xd8\xff\xe0" + b"\x00" * 40
    d._onMediaContent({"logo": {"data": base64.b64encode(jpg).decode(),
                                     "name": "logo.jpg", "mime": "image/jpeg", "timestamp": 124}})
    assert d.getMedia()["logo"]["mime"] == "image/jpeg"
    print("OK: EPG lights Guide + station logo extraction")


def test_sync_indicators():
    d = _new_drm()
    keys = ("io", "time", "frame", "fac", "sdc", "msc")
    status = {"status": {k: 0 for k in keys}, "media": {"program_guide": False}}
    d._onDrmStatus(status)
    assert all(status["status"][k] == 1 for k in keys), status["status"]

    status2 = {"status": {"io": -1, "time": 0, "frame": 0,
                          "fac": 1, "sdc": 2, "msc": 0},
               "media": {"program_guide": False}}
    d._onDrmStatus(status2)
    assert status2["status"] == {"io": -1, "time": 1, "frame": 1,
                                 "fac": -1, "sdc": -1, "msc": 1}
    print("OK: sync indicators (RX_OK -> green, error -> red)")


def _fixture(name):
    with open(os.path.join(os.path.dirname(__file__), "fixtures", name), "rb") as f:
        return f.read()


def test_cnr1_epg_logo_references():
    """Real CNR_1 6030 kHz EIB: four logo sizes, 320x240 is the station logo."""
    epg = decode_epg(_fixture("f0c000w20261221.xml"))
    assert epg is not None, "real CNR_1 EIB failed to decode"
    assert epg["services"][0]["name"] == "\u4e2d\u56fd\u4e4b\u58f0"
    assert len(epg["logos"]) == 8, len(epg["logos"])  # ensemble + service
    refs = epg_logo_references(epg)
    assert len(refs) == 4
    assert refs[0]["name"] == "cnr1-logo-320x240.png"
    assert (refs[0]["width"], refs[0]["height"]) == (320, 240)
    assert refs[0]["type"] == "logo_colour_rectangle"
    assert [r["name"] for r in refs] == [
        "cnr1-logo-320x240.png", "cnr1-logo-128x128.png",
        "cnr1-logo-112x32.png", "cnr1-logo-32x32.png",
    ]
    assert match_logo_name("logo-320x240.png", refs)[0] > 0
    assert match_logo_name("index.html", refs)[0] == 0
    assert extract_logo_from_epg(epg) is None  # URL reference, not embedded
    print("OK: CNR_1 EPG logo references")


def test_cnr1_multisize_mot_logo():
    """Every MOT picture is shown in turn; the EPG reference wins at the end."""
    png = _fixture("logo-320x240.png")
    assert detect_image_mime(png) == "image/png"
    d = _new_drm()

    # EPG arrives quickly (DecDRM: ~73 s); the pictures take several minutes.
    d._onMediaContent({"program_guide": {
        "data": base64.b64encode(_fixture("f0c000w20261221.xml")).decode(),
        "name": "f0c000w20261221.xml", "timestamp": 100,
    }})
    assert d.media["epg"]["drm_media"] == "epg"
    assert "logo" not in d.media

    def picture(name, data, ts):
        return {"data": base64.b64encode(data).decode(),
                "name": name, "mime": "image/png", "timestamp": ts}

    # Other sizes arrive first and are displayed one by one.
    d._onMediaContent({"logo": picture(
        "cnr1-logo-32x32.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 32, 101)})
    assert d.media["logo"]["name"] == "cnr1-logo-32x32.png"
    d._onMediaContent({"logo": picture(
        "cnr1-logo-112x32.png", b"\x89PNG\r\n\x1a\n" + b"\x01" * 32, 102)})
    assert d.media["logo"]["name"] == "cnr1-logo-112x32.png"

    # The 320x240 image (sometimes named without the cnr1- prefix) wins.
    d._onMediaContent({"logo": picture("logo-320x240.png", png, 103)})
    assert d.media["logo"]["name"] == "logo-320x240.png"
    assert base64.b64decode(d.media["logo"]["data"]) == png
    assert d.media["logo"]["mime"] == "image/png"

    # Later, smaller pictures must not overwrite the matched logo.
    d._onMediaContent({"logo": picture(
        "cnr1-logo-128x128.png", b"\x89PNG\r\n\x1a\n" + b"\x02" * 48, 104)})
    assert d.media["logo"]["name"] == "logo-320x240.png"

    status = {"media": {"program_guide": False, "slideshow": False}}
    d._onDrmStatus(status)
    assert status["media"]["program_guide"] is True
    assert status["media"]["slideshow"] is False
    print("OK: multi-size MOT logos shown in arrival order")


def test_logo_before_epg():
    """MOT pictures cached before the EPG must be re-evaluated on EPG arrival."""
    png = _fixture("logo-320x240.png")
    d = _new_drm()
    d._onMediaContent({"logo": {
        "data": base64.b64encode(png).decode(), "name": "cnr1-logo-320x240.png",
        "mime": "image/png", "timestamp": 200,
    }})
    # No EPG reference yet: 320x240 is the best guess.
    assert d.media["logo"]["name"] == "cnr1-logo-320x240.png"
    d._onMediaContent({"program_guide": {
        "data": base64.b64encode(_fixture("f0c000w20261221.xml")).decode(),
        "name": "f0c000w20261221.xml", "timestamp": 201,
    }})
    assert base64.b64decode(d.media["logo"]["data"]) == png
    print("OK: MOT picture cached before EPG")


def test_real_tlv_eib_closed_loop():
    """Real Dream-decoded CNR_1 EIB (binary TLV) + 320x240 MOT picture."""
    eib = _fixture("f0c000w20261221.EIB")
    epg = decode_epg(eib)
    assert epg is not None, "real binary TLV EIB failed to decode"
    assert epg["services"][0]["name"] == "\u4e2d\u56fd\u4e4b\u58f0"
    refs = epg_logo_references(epg)
    assert refs[0]["name"] == "cnr1-logo-320x240.png"
    assert (refs[0]["width"], refs[0]["height"]) == (320, 240)

    png = _fixture("logo-320x240.png")
    d = _new_drm()
    d._onMediaContent({"program_guide": {
        "data": base64.b64encode(eib).decode(),
        "name": "f0c000w20261221.EIB", "timestamp": 300,
    }})
    assert d.media["epg"]["drm_media"] == "epg"
    assert "logo" not in d.media

    # Small picture first (arrives ~73 s in the real 600 s recording).
    d._onMediaContent({"logo": {
        "data": base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32).decode(),
        "name": "cnr1-logo-32x32.png", "mime": "image/png", "timestamp": 301,
    }})
    assert d.media["logo"]["name"] == "cnr1-logo-32x32.png"

    # The EPG-referenced 320x240 object arrives later (~7 min).
    d._onMediaContent({"logo": {
        "data": base64.b64encode(png).decode(),
        "name": "cnr1-logo-320x240.png", "mime": "image/png", "timestamp": 420,
    }})
    assert d.media["logo"]["name"] == "cnr1-logo-320x240.png"
    assert base64.b64decode(d.media["logo"]["data"]) == png

    status = {"media": {"program_guide": False, "slideshow": False}}
    d._onDrmStatus(status)
    assert status["media"]["program_guide"] is True
    assert status["media"]["slideshow"] is False
    print("OK: real binary TLV EIB -> 320x240 logo closed loop")


def test_logos_shown_in_arrival_order():
    """Real 6030 order: 32x32 -> EIB -> 128x128 -> 320x240, nothing hidden."""
    eib = _fixture("f0c000w20261221.EIB")
    png = _fixture("logo-320x240.png")
    d = _new_drm()

    def picture(name, data, ts):
        return {"data": base64.b64encode(data).decode(), "name": name,
                "mime": "image/png", "timestamp": ts}

    d._onMediaContent({"logo": picture(
        "cnr1-logo-32x32.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 32, 101)})
    assert d.media["logo"]["name"] == "cnr1-logo-32x32.png"

    # The EIB establishes the 320x240 reference, but the 32x32 picture
    # stays visible while the larger object is still downloading.
    d._onMediaContent({"program_guide": {
        "data": base64.b64encode(eib).decode(),
        "name": "f0c000w20261221.EIB", "timestamp": 110,
    }})
    assert d.media["logo"]["name"] == "cnr1-logo-32x32.png"

    d._onMediaContent({"logo": picture(
        "cnr1-logo-128x128.png", b"\x89PNG\r\n\x1a\n" + b"\x01" * 48, 300)})
    assert d.media["logo"]["name"] == "cnr1-logo-128x128.png"

    d._onMediaContent({"logo": picture(
        "cnr1-logo-320x240.png", png, 520)})
    assert d.media["logo"]["name"] == "cnr1-logo-320x240.png"
    assert base64.b64decode(d.media["logo"]["data"]) == png

    # No explicit "hide" message is emitted, and a repeated small carousel
    # picture must not replace the referenced 320x240 logo.
    hidden = [m for m in d.metaWriter.messages
              if m.get("drm_media") == "logo" and not m.get("data")]
    assert not hidden, "logo was hidden while waiting for 320x240"
    d._onMediaContent({"logo": picture(
        "cnr1-logo-32x32.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 32, 600)})
    assert d.media["logo"]["name"] == "cnr1-logo-320x240.png"
    print("OK: MOT logos shown in arrival order")


def test_ehb_does_not_clear_logo_refs():
    """EHB programme schedule must not drop the EIB 320x240 logo target."""
    eib = _fixture("f0c000w20261221.EIB")
    png = _fixture("logo-320x240.png")
    d = _new_drm()
    d._onMediaContent({"program_guide": {
        "data": base64.b64encode(eib).decode(),
        "name": "f0c000w20261221.EIB", "timestamp": 100,
    }})
    assert d.logoRefs[0]["name"] == "cnr1-logo-320x240.png"

    ehb = (b'<?xml version="1.0"?><serviceInformation>'
           b'<ensemble><service><schedule/></service></ensemble>'
           b'</serviceInformation>')
    d._onMediaContent({"program_guide": {
        "data": base64.b64encode(ehb).decode(),
        "name": "w20261221tf0c000.EHB", "timestamp": 104,
    }})
    assert d.logoRefs[0]["name"] == "cnr1-logo-320x240.png"

    def picture(name, data, ts):
        return {"data": base64.b64encode(data).decode(), "name": name,
                "mime": "image/png", "timestamp": ts}

    d._onMediaContent({"logo": picture(
        "cnr1-logo-320x240.png", png, 520)})
    assert d.media["logo"]["name"] == "cnr1-logo-320x240.png"
    # A repeated small carousel picture must not replace the referenced logo.
    d._onMediaContent({"logo": picture(
        "cnr1-logo-32x32.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 32, 600)})
    assert d.media["logo"]["name"] == "cnr1-logo-320x240.png"
    print("OK: EHB keeps EIB logo references")


def test_cnr1_service_fullname():
    """CNR_1 EIB carries the full Chinese service name in <service id>."""
    for name in ("f0c000w20261221.EIB", "f0c000w20261221.xml"):
        epg = decode_epg(_fixture(name))
        assert epg is not None, name
        assert epg["station_name"] == "\u4e2d\u592e\u4eba\u6c11\u5e7f\u64ad\u7535\u53f0\u7b2c\u4e00\u5957\u8282\u76ee", (name, epg["station_name"])
        assert epg["service_name"] == "\u4e2d\u56fd\u4e4b\u58f0", (name, epg["service_name"])
    print("OK: CNR_1 full service name + short name from EIB")


def test_station_name_forwarded_to_panel():
    """The full service name travels in the epg message and periodic status."""
    eib = _fixture("f0c000w20261221.EIB")
    d = _new_drm()
    d._onMediaContent({"program_guide": {
        "data": base64.b64encode(eib).decode(),
        "name": "f0c000w20261221.EIB", "timestamp": 100,
    }})
    full = "\u4e2d\u592e\u4eba\u6c11\u5e7f\u64ad\u7535\u53f0\u7b2c\u4e00\u5957\u8282\u76ee"
    msgs = [m for m in d.metaWriter.messages if m.get("drm_media") == "epg"]
    assert msgs and msgs[-1]["station_name"] == full
    assert msgs[-1]["service_name"] == "\u4e2d\u56fd\u4e4b\u58f0"
    assert d.getMedia()["epg"]["station_name"] == full
    assert d.getMedia()["epg"]["service_name"] == "\u4e2d\u56fd\u4e4b\u58f0"
    # An EHB programme schedule must not replace the name with a programme
    # description, and status must keep carrying the EIB name.
    ehb = (b'<?xml version="1.0"?><epg><schedule><programme>'
           b'<mediumName>\xe6\x96\xb0\xe9\x97\xbb\xe5\x92\x8c\xe6\x8a\xa5\xe7\xba\xb8\xe6\x91\x98\xe8\xa6\x81</mediumName>'
           b'<mediaDescription><shortDescription>\xe6\x96\xb0\xe9\x97\xbb\xe5\x92\x8c\xe6\x8a\xa5\xe7\xba\xb8\xe6\x91\x98\xe8\xa6\x81</shortDescription>'
           b'</mediaDescription></programme></schedule></epg>')
    assert decode_epg(ehb)["station_name"] == ""
    assert decode_epg(ehb)["service_name"] == ""
    d._onMediaContent({"program_guide": {
        "data": base64.b64encode(ehb).decode(),
        "name": "w20261221tf0c000.EHB", "timestamp": 104,
    }})
    msgs = [m for m in d.metaWriter.messages if m.get("drm_media") == "epg"]
    assert msgs[-1]["station_name"] == full
    assert msgs[-1]["service_name"] == "\u4e2d\u56fd\u4e4b\u58f0"
    status = {"media": {"program_guide": False, "slideshow": False}}
    d._onDrmStatus(status)
    assert status["station_name"] == full
    assert status["service_name"] == "\u4e2d\u56fd\u4e4b\u58f0"
    assert status["media"]["program_guide"] is True
    print("OK: full service name forwarded to the panel")



def test_logo_does_not_light_slideshow_and_keeps_journaline():
    # CNR-1 6030 kHz: Journaline (0x44A) is a signalled SDC application,
    # while the station logo is an EPG / Broadcast Website picture. The
    # Slideshow indicator must stay dark and the Journaline flag untouched.
    d = _new_drm()
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40
    d._onMediaContent({"logo": {"data": base64.b64encode(png).decode(),
                                "name": "cnr1-logo-32x32.png",
                                "mime": "image/png", "timestamp": 1}})
    assert any(m.get("drm_media") == "logo" for m in d.metaWriter.messages)
    status = {"media": {"program_guide": False, "journaline": True,
                        "slideshow": False}}
    d._onDrmStatus(status)
    assert status["media"]["slideshow"] is False
    assert status["media"]["journaline"] is True

    # Older Dream builds used the "slideshow" payload key for the same
    # picture object; it must remain accepted without lighting the flag.
    d2 = _new_drm()
    d2._onMediaContent({"slideshow": {"data": base64.b64encode(png).decode(),
                                      "name": "cnr1-logo-320x240.png",
                                      "mime": "image/png", "timestamp": 2}})
    status2 = {"media": {"program_guide": False, "slideshow": False}}
    d2._onDrmStatus(status2)
    assert status2["media"]["slideshow"] is False
    assert any(m.get("drm_media") == "logo" for m in d2.metaWriter.messages)
    print("OK: station logo does not light Slideshow; Journaline preserved")


def test_ehb_before_eib_emits_epg():
    """EHB (programme schedule, no service name) arriving before the EIB must
    still publish the EPG metadata. A freshly constructed Drm has not decoded
    any station name yet; this used to raise AttributeError and drop the EHB
    (6030 kHz live, 2026-12-30 23:28)."""
    d = _new_drm()
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<epg system="DRM"><schedule version="1" creationTime="2026-12-21T01:00:00Z">'
        '<programme broadcast="on-air" shortId="1">'
        '<mediumName>新闻和报纸摘要</mediumName>'
        '<location><time time="2026-12-21T01:00:00Z" duration="PT30M"/></location>'
        '</programme></schedule></epg>'
    ).encode("utf-8")
    d._onMediaContent({"program_guide": {
        "data": base64.b64encode(xml).decode(),
        "name": "w20261221tf0c000.EHB", "timestamp": 104,
    }})
    msg = d.media["epg"]
    assert msg["drm_media"] == "epg"
    assert msg["name"] == "w20261221tf0c000.EHB"
    assert msg["station_name"] == ""
    assert msg["service_name"] == ""
    assert len(msg["epg"]["programmes"]) == 1
    p = msg["epg"]["programmes"][0]
    assert p["title"] == "新闻和报纸摘要"
    assert p["startTime"] == "2026-12-21T01:00:00Z"
    assert p["durationSeconds"] == 1800
    written = [m for m in d.metaWriter.messages if m.get("drm_media") == "epg"]
    assert len(written) == 1
    # The following periodic status frame carries the flag and no name.
    d._onDrmStatus({"media": {}, "status": {"io": 0}})
    status = d.metaWriter.messages[-1]
    assert status["media"]["program_guide"] is True
    assert "station_name" not in status
    assert "service_name" not in status
    # An EIB with the full service name arriving later fills it in.
    eib = _fixture("f0c000w20261221.EIB")
    d._onMediaContent({"program_guide": {
        "data": base64.b64encode(eib).decode(),
        "name": "f0c000w20261221.EIB", "timestamp": 120,
    }})
    assert d.media["epg"]["station_name"] == "中央人民广播电台第一套节目"
    assert d.media["epg"]["service_name"] == "中国之声"
    assert d.media["epg"]["epg"]["programmes"] == []
    print("OK: EHB before EIB publishes Now/Next schedule")


def test_ehb_location_time_programmes():
    """CNR-1 6030 kHz EHB carries the broadcast time in
    <location><time time="..." duration="..."/>; Now/Next needs it."""
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<epg system="DRM"><schedule version="1" creationTime="2026-12-21T01:00:00Z">'
        '<programme recommendation="no" broadcast="on-air" shortId="1">'
        '<mediumName>新闻和报纸摘要</mediumName>'
        '<location><time time="2026-12-21T01:00:00Z" duration="PT30M"/></location>'
        '<mediaDescription><shortDescription>重播</shortDescription></mediaDescription>'
        '</programme><programme recommendation="no" broadcast="on-air" shortId="2">'
        '<mediumName>新闻进行时</mediumName>'
        '<location><time time="2026-12-21T01:30:00Z" duration="PT2H30M"/></location>'
        '</programme></schedule></epg>'
    ).encode("utf-8")
    epg = decode_epg(xml)
    assert epg is not None
    p0, p1 = epg["programmes"][0], epg["programmes"][1]
    assert p0["title"] == "新闻和报纸摘要"
    assert p0["startTime"] == "2026-12-21T01:00:00Z"
    assert p0["duration"] == "PT30M"
    assert p0["durationSeconds"] == 1800
    assert p1["startTime"] == "2026-12-21T01:30:00Z"
    assert p1["durationSeconds"] == 9000
    print("OK: EHB <location><time> ->", p0["title"], p0["startTime"], p0["durationSeconds"])


if __name__ == "__main__":
    test_binary_tlv_epg()
    test_plain_xml_epg()
    test_ehb_location_time_programmes()
    test_ehb_before_eib_emits_epg()
    test_mime_detection()
    test_invalid_payloads()
    test_embedded_logo_from_epg()
    test_epg_lights_guide_and_logo()
    test_sync_indicators()
    test_cnr1_epg_logo_references()
    test_cnr1_multisize_mot_logo()
    test_logo_before_epg()
    test_real_tlv_eib_closed_loop()
    test_logos_shown_in_arrival_order()
    test_ehb_does_not_clear_logo_refs()
    test_cnr1_service_fullname()
    test_station_name_forwarded_to_panel()
    test_logo_does_not_light_slideshow_and_keeps_journaline()
    print("ALL TESTS PASSED")
