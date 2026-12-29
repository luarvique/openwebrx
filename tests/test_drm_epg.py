"""Minimal self-contained tests for owrx.drm_epg (no pytest required)."""

import base64
import sys
from datetime import date

sys.path.insert(0, "..")
from owrx.drm_epg import decode_epg, detect_image_mime, duration_seconds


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


if __name__ == "__main__":
    test_binary_tlv_epg()
    test_plain_xml_epg()
    test_mime_detection()
    test_invalid_payloads()
    print("ALL TESTS PASSED")
