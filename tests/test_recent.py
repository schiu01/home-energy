"""The newest hours of readings sent for the Overview's power-draw chart."""
import unittest
from datetime import datetime, timedelta, timezone

from greenbutton.parser import Reading
from greenbutton.webdata import recent_readings


class RecentTests(unittest.TestCase):
    def test_last_72_hours_at_native_detail(self):
        t0 = datetime(2026, 7, 1, 4, tzinfo=timezone.utc)  # midnight in Toronto (EDT)
        hourly = [Reading(t0 + timedelta(hours=i), 3600, 1.0) for i in range(100)]
        R = recent_readings(hourly)
        self.assertEqual((R["interval_minutes"], len(R["points"])), (60, 72))
        self.assertEqual(R["end"], "2026-07-05T04:00")             # local time
        self.assertEqual(R["points"][-1], ["2026-07-05T03:00", 60, 1.0])
        quarter = [Reading(t0 + timedelta(minutes=15 * i), 900, 0.25) for i in range(400)]
        R = recent_readings(quarter)
        self.assertEqual((R["interval_minutes"], len(R["points"])), (15, 288))

    def test_daily_readings_ignored(self):
        t0 = datetime(2026, 7, 1, tzinfo=timezone.utc)
        self.assertIsNone(recent_readings([Reading(t0, 86400, 30.0)]))


if __name__ == "__main__":
    unittest.main()
