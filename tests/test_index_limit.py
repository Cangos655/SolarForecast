"""Tests for the upper limit of the optical index (wrong sensor data).

Run with:  python3 -m unittest discover -s tests
"""

from __future__ import annotations

import unittest

from test_correction import const, ml_engine

# Winter days of a 20 kWp system: every index is far above that of a small one
LARGE_SYSTEM = [2.19, 4.57, 2.44, 9.79, 4.17]


def day(date, radiation, sunshine=8.0):
    return {
        "date": date, "radiation_sum": radiation, "temp_max": 15,  # 15 °C: no temperature penalty
        "sunshine_duration": sunshine, "daylight_duration": 10.0, "weather_code": 0,
    }


class IndexLimitTest(unittest.TestCase):
    def test_small_system_keeps_the_old_limit(self):
        self.assertEqual(ml_engine.get_index_limit([1.6] * 20), const.MIN_INDEX_LIMIT)

    def test_large_system_gets_a_higher_limit(self):
        limit = ml_engine.get_index_limit(LARGE_SYSTEM)
        self.assertGreater(limit, 4.57)  # the sunny day counts
        self.assertLess(limit, 9.79)     # the odd one still does not

    def test_too_few_days_keep_the_old_limit(self):
        self.assertEqual(
            ml_engine.get_index_limit([12.0] * (const.INDEX_LIMIT_MIN_DAYS - 1)), const.MIN_INDEX_LIMIT
        )

    def test_wrong_sensor_does_not_lift_the_limit_without_end(self):
        self.assertEqual(ml_engine.get_index_limit([1600.0] * 20), const.MAX_INDEX_LIMIT)

    def test_yield_of_several_days_at_once_is_still_skipped(self):
        # index 5 every day; the sensor then reports three days in one
        limit = ml_engine.get_index_limit([5.0] * 15 + [15.0])
        self.assertEqual(ml_engine.save_training_entry("2026-07-20", 300.0, day("2026-07-20", 20.0), [], max_index=limit), [])
        self.assertEqual(
            len([e for e in ml_engine.save_training_entry("2026-07-21", 100.0, day("2026-07-21", 20.0), [], max_index=limit)
                 if not e["is_auto_fill"]]), 1,
        )

    def test_limit_comes_from_trained_and_new_days_but_not_from_auto_fill(self):
        history = [
            {"date": f"2026-07-{d:02d}", "optical_index": 5.0, "bucket": "sunny", "is_auto_fill": False} for d in range(1, 4)
        ] + [{"date": "2026-06-30", "optical_index": 0.1, "bucket": "mixed", "is_auto_fill": True}] * 9
        new = {"2026-07-04": 100.0, "2026-07-05": 100.0}
        weather = {d: day(d, 20.0) for d in new}
        self.assertEqual(ml_engine.get_training_index_limit(history, new, weather), 10.0)


if __name__ == "__main__":
    unittest.main()
