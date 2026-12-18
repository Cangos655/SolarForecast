"""Tests for the radiation correction and the real forecast accuracy.

Run with:  python3 -m unittest discover -s tests
"""

from __future__ import annotations

import importlib.util
import sys
import types
import unittest
from pathlib import Path

PKG_DIR = Path(__file__).resolve().parent.parent / "custom_components" / "solarforecast"
PKG = "sf_under_test"


def _load(name: str):
    if PKG not in sys.modules:
        pkg = types.ModuleType(PKG)
        pkg.__path__ = [str(PKG_DIR)]
        sys.modules[PKG] = pkg
    full = f"{PKG}.{name}"
    if full in sys.modules:
        return sys.modules[full]
    spec = importlib.util.spec_from_file_location(full, PKG_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[full] = module
    spec.loader.exec_module(module)
    return module


correction = _load("correction")
ml_engine = _load("ml_engine")
const = _load("const")


def entry(day, radiation, forecast_radiation=None, forecast_bucket="overcast", bucket="overcast", auto=False):
    e = {
        "date": f"2026-12-{day:02d}",
        "yield_kwh": 1.0,
        "radiation": radiation,
        "temp_max": 8,
        "bucket": bucket,
        "optical_index": 1.7,
        "is_auto_fill": auto,
    }
    if forecast_radiation is not None:
        e["forecast_radiation"] = forecast_radiation
        e["forecast_bucket"] = forecast_bucket
    return e


# Grey days of a test system, December 2026: measured vs. morning forecast, MJ/m²
GREY_DAYS = [
    entry(8, 1.08, 0.49), entry(9, 0.87, 0.26), entry(10, 0.63, 0.20),
    entry(12, 1.05, 1.02), entry(13, 1.94, 0.76), entry(14, 0.58, 0.29),
    entry(17, 1.04, 0.35),
]


class RadiationRatioTest(unittest.TestCase):
    def test_grey_days_raise_the_forecast(self):
        ratios = correction.radiation_ratios(GREY_DAYS)
        self.assertGreater(ratios["overcast"], 1.6)
        self.assertLess(ratios["overcast"], 2.5)
        # no data for the other buckets: no correction
        self.assertEqual(ratios["sunny"], 1.0)
        self.assertEqual(ratios["mixed"], 1.0)

    def test_too_few_days_stay_at_one(self):
        ratios = correction.radiation_ratios(GREY_DAYS[: const.RATIO_MIN_DAYS - 1])
        self.assertEqual(ratios["overcast"], 1.0)

    def test_entries_without_forecast_or_auto_fill_do_not_count(self):
        days = [entry(d, 2.0) for d in range(1, 10)]  # no forecast radiation
        days += [entry(d, 2.0, 0.5, auto=True) for d in range(10, 20)]
        self.assertEqual(correction.radiation_ratios(days)["overcast"], 1.0)

    def test_ratio_is_clamped(self):
        days = [entry(d, 3.0, 0.1) for d in range(1, 8)]
        self.assertEqual(correction.radiation_ratios(days)["overcast"], const.RATIO_LIMITS[1])
        days = [entry(d, 0.1, 3.0) for d in range(1, 8)]
        self.assertEqual(correction.radiation_ratios(days)["overcast"], const.RATIO_LIMITS[0])

    def test_grouped_by_forecast_bucket(self):
        # measured as mixed, forecast as overcast: counts for overcast
        days = [entry(d, 2.0, 1.0, forecast_bucket="overcast", bucket="mixed") for d in range(1, 8)]
        ratios = correction.radiation_ratios(days)
        self.assertEqual(ratios["overcast"], 2.0)
        self.assertEqual(ratios["mixed"], 1.0)

    def test_near_zero_forecast_does_not_blow_up(self):
        days = [entry(d, 1.0, 1.0) for d in range(1, 8)] + [entry(9, 0.5, 0.01)]
        # that day alone has ratio 50; in the weighted sums it moves little
        self.assertLess(correction.radiation_ratios(days)["overcast"], 1.2)


class ExpectedYieldTest(unittest.TestCase):
    DAY = {
        "date": "2026-12-18",
        "radiation_sum": 1.0,
        "temp_max": 8,
        "sunshine_duration": 0.0,
        "daylight_duration": 7.9,
        "weather_code": 53,
    }

    def test_ratio_scales_the_yield(self):
        history = [entry(d, 1.0) for d in range(1, 6)]
        plain = ml_engine.calculate_expected_yield(self.DAY, history)
        corrected = ml_engine.calculate_expected_yield(self.DAY, history, ratios={"overcast": 2.0})
        self.assertAlmostEqual(corrected, plain * 2, delta=0.02)

    def test_without_ratios_unchanged(self):
        history = [entry(d, 1.0) for d in range(1, 6)]
        self.assertEqual(
            ml_engine.calculate_expected_yield(self.DAY, history),
            ml_engine.calculate_expected_yield(self.DAY, history, ratios={}),
        )

    def test_training_keeps_the_forecast(self):
        weather = {**self.DAY, "radiation_sum": 1.08, "sunshine_duration": 3.0}
        forecast = {**self.DAY, "radiation_sum": 0.49}
        history = ml_engine.save_training_entry("2026-12-08", 1.94, weather, [], forecast=forecast)
        real = [e for e in history if not e["is_auto_fill"]][0]
        self.assertEqual(real["forecast_radiation"], 0.49)
        self.assertEqual(real["forecast_bucket"], "overcast")
        self.assertEqual(real["bucket"], "mixed")

    def test_training_without_forecast(self):
        history = ml_engine.save_training_entry("2026-12-08", 1.94, self.DAY, [])
        real = [e for e in history if not e["is_auto_fill"]][0]
        self.assertNotIn("forecast_radiation", real)


class AccuracyTest(unittest.TestCase):
    def test_unknown_with_too_few_days(self):
        log = {"2026-12-16": {"kwh": 6.9}, "2026-12-17": {"kwh": 0.7}}
        yields = {"2026-12-16": 8.1, "2026-12-17": 1.1}
        self.assertIsNone(correction.forecast_accuracy(log, yields))

    def test_december_forecasts(self):
        # morning forecasts and real yields, 08.–17.12.2026
        log = {
            "2026-12-08": {"kwh": 0.69}, "2026-12-09": {"kwh": 0.38},
            "2026-12-10": {"kwh": 0.30}, "2026-12-12": {"kwh": 1.44},
            "2026-12-13": {"kwh": 1.29}, "2026-12-14": {"kwh": 0.49},
            "2026-12-17": {"kwh": 0.67}, "2026-12-18": {"kwh": 2.98},  # today: no yield yet
        }
        yields = {
            "2026-12-08": 1.94, "2026-12-09": 1.45, "2026-12-10": 0.57,
            "2026-12-12": 3.26, "2026-12-13": 2.36, "2026-12-14": 1.52,
            "2026-12-17": 1.12, "2026-12-11": 7.65,  # 11th: no forecast logged
        }
        result = correction.forecast_accuracy(log, yields)
        self.assertEqual(result["days"], 7)
        # 5.26 kWh forecast vs 12.22 kWh real
        self.assertAlmostEqual(result["accuracy"], 43.0, delta=0.5)
        self.assertAlmostEqual(result["bias_pct"], -57.0, delta=0.5)

    def test_perfect_and_floor(self):
        days = {f"2026-12-0{d}": {"kwh": 2.0} for d in range(1, 5)}
        self.assertEqual(correction.forecast_accuracy(days, {d: 2.0 for d in days})["accuracy"], 100.0)
        self.assertEqual(correction.forecast_accuracy(days, {d: 0.5 for d in days})["accuracy"], 0.0)

    def test_only_newest_days_count(self):
        log = {f"2026-{m:02d}-01": {"kwh": 1.0} for m in range(1, 13)}
        log.update({f"2026-12-{d:02d}": {"kwh": 1.0} for d in range(2, 32)})
        yields = {d: 1.0 for d in log}
        yields["2026-01-01"] = 100.0  # old and far off: outside the window
        result = correction.forecast_accuracy(log, yields)
        self.assertEqual(result["days"], const.ACCURACY_MAX_DAYS)
        self.assertEqual(result["accuracy"], 100.0)


if __name__ == "__main__":
    unittest.main()
