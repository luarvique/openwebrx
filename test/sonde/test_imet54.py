from datetime import datetime, timezone
import json
from unittest import TestCase
from unittest.mock import Mock, patch

from owrx.reporting.sondehub import SondehubReporter
from owrx.sonde import SondeParser, normalizeImet54


class Imet54Test(TestCase):
    data = {
        "type": "IMET5", "subtype": "iMet-54", "id": "IMET5-55064062",
        "frame": 86398, "datetime": "23:59:58.123Z",
        "lat": -34.0, "lon": 138.0, "alt": 1234.5, "temp": -5.1, "humidity": 40,
    }
    received = datetime(2026, 1, 2, 0, 0, 1, tzinfo=timezone.utc)

    def test_normalization_and_rollover(self):
        data = normalizeImet54(self.data, self.received)
        self.assertEqual(data["datetime"], "2026-01-01T23:59:58.123000Z")
        self.assertEqual(data["id"], "55064062")
        self.assertEqual(data["frame"], 86398)
        self.assertEqual(data["type"], "iMet-54")
        next_day = normalizeImet54(
            {**self.data, "frame": 2, "datetime": "00:00:01.500Z"},
            datetime(2026, 1, 1, 23, 59, 59, tzinfo=timezone.utc),
        )
        self.assertEqual(next_day["datetime"], "2026-01-02T00:00:01.500000Z")
        self.assertEqual(normalizeImet54({**self.data, "subtype": "IMET54"}, self.received), data)

    def test_invalid_frames_and_optional_measurements(self):
        for field, value in (
            ("id", "IMET5-xyz"), ("subtype", "iMet-50"), ("frame", 1),
            ("datetime", "23:59:58.123"), ("lat", float("nan")), ("lon", 181), ("alt", None),
        ):
            with self.subTest(field=field):
                self.assertIsNone(normalizeImet54({**self.data, field: value}, self.received))
        data = normalizeImet54({**self.data, "temp": -273.15, "humidity": None}, self.received)
        self.assertNotIn("temp", data)
        self.assertNotIn("humidity", data)
        self.assertNotIn("pressure", data)

    def test_map_and_sondehub_serialization(self):
        parser = SondeParser()
        parser.frequency = 403500000
        with patch.object(SondeParser, "updateMap") as update, patch("owrx.sonde.ReportingEngine") as reporting:
            for raw in (b"[]", b"\xff", b'{"type":"IMET5"}'):
                self.assertIsNone(parser.parse(raw))
            result = parser.parse(json.dumps(self.data).encode())
        self.assertEqual(result["source"], "55064062")
        self.assertEqual(result["device"], "iMet-54")
        self.assertEqual(result["altitude"], 1234.5)
        self.assertEqual(update.call_args.args[0], result)
        reporting.getSharedInstance.return_value.spot.assert_called_once()
        reporter = object.__new__(SondehubReporter)
        reporter.callsign = "TEST"
        reporter.getOurPosition = Mock(return_value=[1, 2, 3])
        data = normalizeImet54(self.data, self.received)
        with patch("owrx.reporting.sondehub.datetime", wraps=datetime) as clock:
            clock.now.return_value = self.received
            report = reporter.parseSpot({"data": data, "freq": 403500000})
        self.assertEqual(report["serial"], "55064062")
        self.assertEqual(report["manufacturer"], "Intermet Systems")
        self.assertEqual(report["type"], "iMet-54")
        self.assertEqual(report["frequency"], 403.5)
        self.assertEqual(report["ref_datetime"], "UTC")
        self.assertEqual(report["ref_position"], "MSL")
        for key in ("frame", "datetime", "lat", "lon", "alt", "temp", "humidity"):
            self.assertEqual(report[key], data[key])
        self.assertNotIn("pressure", report)
        self.assertIsNone(reporter.parseSpot({"data": data}))


    def test_reporting_requires_reference_fields_and_plausible_utc_fix(self):
        reporter = object.__new__(SondehubReporter)
        reporter.callsign = "TEST"
        reporter.getOurPosition = Mock(return_value=[1, 2, 3])
        data = normalizeImet54(self.data, self.received)
        with patch("owrx.reporting.sondehub.datetime", wraps=datetime) as clock:
            clock.now.return_value = self.received
            for ref, incorrect in (("ref_datetime", "GPS"), ("ref_position", "GPS")):
                with self.subTest(ref=ref):
                    missing = {name: value for name, value in data.items() if name != ref}
                    self.assertIsNone(reporter.parseSpot({"data": missing, "freq": 403500000}))
                    self.assertIsNone(reporter.parseSpot({"data": {**data, ref: incorrect}, "freq": 403500000}))
            for fix, accepted in (
                ("2026-01-02T00:01:01Z", True), ("2026-01-02T00:01:02Z", False),
                ("2026-01-01T23:55:01Z", True), ("2026-01-01T23:55:00Z", False),
                ("2026-01-01T23:59:58", False), ("bad", False),
            ):
                with self.subTest(fix=fix):
                    spot = {"data": {**data, "datetime": fix}, "freq": 403500000}
                    self.assertEqual(reporter.parseSpot(spot) is not None, accepted)
