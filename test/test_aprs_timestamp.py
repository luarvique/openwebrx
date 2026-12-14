from datetime import datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import patch

from owrx.aprs import AprsParser


class AprsTimestampTest(TestCase):
    def testHmsPositionUsesCurrentUtcDate(self):
        cases = [
            ("123456h", datetime(2026, 5, 17, 12, 34, 56, tzinfo=timezone.utc), 0),
            ("235958h", datetime(2026, 5, 31, 23, 59, 58, tzinfo=timezone.utc), 3),
            ("000000h", datetime(2026, 6, 1, tzinfo=timezone.utc), -5),
            ("123456h", datetime(2024, 2, 29, 12, 34, 56, tzinfo=timezone.utc), 0),
            ("235958h", datetime(2025, 12, 31, 23, 59, 58, tzinfo=timezone.utc), 3),
            ("000000h", datetime(2026, 1, 1, tzinfo=timezone.utc), -5),
        ]
        parser = AprsParser()
        for raw, expected, localOffset in cases:
            with self.subTest(raw=raw, expected=expected, localOffset=localOffset):
                received = expected + timedelta(seconds=1)
                local = timezone(timedelta(hours=localOffset))

                def now(tz=None):
                    if tz is None:
                        return received.astimezone(local).replace(tzinfo=None)
                    return received.astimezone(tz)

                packet = {
                    "source": "N0CALL",
                    "destination": "APRS",
                    "path": [],
                    "data": ("@" + raw + "4903.50N/07201.75W>").encode("ascii"),
                }
                with patch("owrx.aprs.datetime", wraps=datetime) as clock:
                    clock.now.side_effect = now
                    timestamp = parser.parseAprsData(packet)["timestamp"]

                self.assertEqual(timestamp, int(expected.timestamp() * 1000))
