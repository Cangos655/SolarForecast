"""Tests for the local forecast archive (archive.py).

Run with:  python3 -m unittest discover -s tests
"""

from __future__ import annotations

import json
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_hourly import _load  # noqa: E402  (loads modules without Home Assistant)

archive = _load("archive")
BERLIN = ZoneInfo("Europe/Berlin")


def at(*args) -> datetime:
    return datetime(*args, tzinfo=BERLIN)


def taker(calls: list):
    def take(slot):
        calls.append(slot)
        return [5.123, 4.0, "mixed", 7.456]
    return take


class SlotTests(unittest.TestCase):
    def test_current_slot(self):
        self.assertEqual([archive.current_slot(h) for h in (0, 5, 6, 11, 12, 17, 18, 23)], [0, 0, 6, 6, 12, 12, 18, 18])

    def test_slot_taken_once_per_window(self):
        a = archive.empty_archive()
        calls = []
        self.assertTrue(archive.update_slots(a, at(2026, 12, 22, 0, 5), BERLIN, taker(calls)))
        self.assertFalse(archive.update_slots(a, at(2026, 12, 22, 1, 5), BERLIN, taker(calls)))
        self.assertEqual(calls, [0])
        slot = a["days"]["2026-12-22"]["slots"]["0"]
        self.assertEqual(slot[1:], [5.12, 4.0, "mixed", None])  # no tomorrow before 18 h

    def test_tomorrow_only_at_18(self):
        a = archive.empty_archive()
        archive.update_slots(a, at(2026, 12, 22, 18, 1), BERLIN, taker([]))
        self.assertEqual(a["days"]["2026-12-22"]["slots"]["18"][4], 7.46)

    def test_late_slot_is_caught_up_with_its_time(self):
        """Restart over 12:00: the 12 o'clock slot is taken at 12:40 and says so."""
        a = archive.empty_archive()
        archive.update_slots(a, at(2026, 12, 22, 6, 2), BERLIN, taker([]))
        now = at(2026, 12, 22, 12, 40)
        archive.update_slots(a, now, BERLIN, taker([]))
        self.assertEqual(a["days"]["2026-12-22"]["slots"]["12"][0], int(now.timestamp()))

    def test_missed_window_is_marked_missing_not_guessed(self):
        a = archive.empty_archive()
        archive.update_slots(a, at(2026, 12, 22, 0, 2), BERLIN, taker([]))
        # Home Assistant off from 01:00 to 13:00: slot 6 is missing, 12 caught up
        archive.update_slots(a, at(2026, 12, 22, 13, 0), BERLIN, taker([]))
        slots = a["days"]["2026-12-22"]["slots"]
        self.assertIsNone(slots["6"])
        self.assertIsNotNone(slots["12"])
        self.assertNotIn("18", slots)

    def test_whole_days_offline_are_missing(self):
        a = archive.empty_archive()
        archive.update_slots(a, at(2026, 12, 20, 19, 0), BERLIN, taker([]))
        archive.update_slots(a, at(2026, 12, 22, 7, 0), BERLIN, taker([]))
        self.assertEqual(a["days"]["2026-12-21"]["slots"], {"0": None, "6": None, "12": None, "18": None})
        self.assertIsNone(a["days"]["2026-12-22"]["slots"]["0"])
        self.assertIsNotNone(a["days"]["2026-12-22"]["slots"]["6"])

    def test_first_start_marks_earlier_slots_missing(self):
        a = archive.empty_archive()
        archive.update_slots(a, at(2026, 12, 22, 14, 0), BERLIN, taker([]))
        slots = a["days"]["2026-12-22"]["slots"]
        self.assertIsNone(slots["0"])
        self.assertIsNone(slots["6"])
        self.assertIsNotNone(slots["12"])


class CloseTests(unittest.TestCase):
    def test_day_closed_only_after_two_o_clock(self):
        a = archive.empty_archive()
        archive.update_slots(a, at(2026, 12, 21, 18, 0), BERLIN, taker([]))
        self.assertEqual(archive.days_to_close(a, at(2026, 12, 22, 1, 0), BERLIN), [])
        self.assertEqual(archive.days_to_close(a, at(2026, 12, 22, 2, 0), BERLIN), [date(2026, 12, 21)])

    def test_close_day_hours_and_missing(self):
        a = archive.empty_archive()
        day = date(2026, 12, 21)
        hours = archive.day_start_epochs(day, BERLIN)
        yields = {hours[12]: 0.81234, hours[13]: 0.5}
        archive.close_day(a, day, BERLIN, yields, 51.0, 6.9, "overcast")
        entry = a["days"]["2026-12-21"]
        # Sunrise ~08:35, sunset ~16:30 local: the hours 08:00 to 16:00 are kept
        first = int(at(2026, 12, 21, 8, 0).timestamp())
        self.assertEqual(entry["start"], first)
        self.assertEqual(len(entry["yield"]), 9)
        self.assertEqual(len(entry["clear_sky"]), 9)
        self.assertEqual(entry["yield"][12 - 8], 0.812)
        self.assertEqual(entry["yield"][13 - 8], 0.5)
        self.assertIsNone(entry["yield"][0])   # no statistics: missing, not 0
        self.assertEqual(entry["bucket"], "overcast")
        self.assertEqual(entry["clear_sky"][0], 0)  # middle of 08:00 still dark
        self.assertGreater(entry["clear_sky"][12 - 8], 150)  # December noon near Cologne
        self.assertEqual(archive.days_to_close(a, at(2026, 12, 22, 3, 0), BERLIN), [])

    def test_dst_days_have_23_and_25_hours(self):
        self.assertEqual(len(archive.day_start_epochs(date(2027, 3, 28), BERLIN)), 23)
        self.assertEqual(len(archive.day_start_epochs(date(2027, 10, 31), BERLIN)), 25)

    def test_clear_sky_summer_noon(self):
        noon = int(at(2027, 6, 21, 13, 0).timestamp())
        self.assertTrue(750 < archive.clear_sky_ghi(noon, 51.0, 6.9) < 950)

    def test_polar_night_keeps_no_hours(self):
        a = archive.empty_archive()
        archive.close_day(a, date(2026, 12, 21), ZoneInfo("Europe/Oslo"), {}, 78.2, 15.6, None)
        entry = a["days"]["2026-12-21"]
        self.assertEqual((entry["yield"], entry["clear_sky"]), ([], []))


class StorageTests(unittest.TestCase):
    def test_load_unknown_starts_empty(self):
        for stored in (None, [], {"format": 99, "days": {}}, {"format": 1, "days": []}):
            self.assertEqual(archive.load_archive(stored), archive.empty_archive())

    def test_prune_keeps_365_days(self):
        a = archive.empty_archive()
        today = date(2027, 12, 22)
        for i in range(400):
            a["days"][(today - timedelta(days=i)).isoformat()] = {"slots": {}}
        self.assertTrue(archive.prune(a, today))
        self.assertEqual(len(a["days"]), 366)  # today plus 365 past days
        self.assertFalse(archive.prune(a, today))

    def test_size_of_a_full_year(self):
        """A full year stays well under 1 MB (stored as JSON by Home Assistant)."""
        a = archive.empty_archive()
        start = date(2027, 1, 1)
        for i in range(366):
            day = start + timedelta(days=i)
            for hour in archive.SLOT_HOURS:
                archive.update_slots(a, at(day.year, day.month, day.day, hour, 7), BERLIN, lambda s: [12.345, 6.789, "mixed", 13.579])
            hours = archive.day_start_epochs(day, BERLIN)
            archive.close_day(a, day, BERLIN, {e: 1.23456 for e in hours}, 51.0, 6.9, "sunny")
        archive.prune(a, start + timedelta(days=365))
        size = len(json.dumps({"version": 1, "minor_version": 1, "key": "x", "data": a}, indent=2))
        print(f"\nArchive after one year: {len(a['days'])} days, {size / 1024:.0f} KB")
        self.assertLess(size, 1024 * 1024)


if __name__ == "__main__":
    unittest.main()
