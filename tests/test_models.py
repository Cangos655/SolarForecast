"""Mean of several weather models (weather_api.merge_models).

Run from the repository root:  python3 -m unittest discover tests
"""

from __future__ import annotations

import unittest

from test_hourly import hourly, weather_api

M = ("icon_seamless", "ecmwf_ifs", "gfs_seamless", "meteofrance_seamless", "best_match")
DAY = 86400


def daily(radiation: dict[str, list], sunshine: float = 3600) -> dict:
    """Two days; ``radiation`` per model, None = the model has no data."""
    block = {"time": [0, DAY]}
    for m, values in radiation.items():
        gone = [v is None for v in values]
        block[f"shortwave_radiation_sum_{m}"] = values
        block[f"sunshine_duration_{m}"] = [None if g else sunshine for g in gone]
        block[f"temperature_2m_max_{m}"] = [None if g else 8 for g in gone]
        block[f"temperature_2m_min_{m}"] = [None if g else 2 for g in gone]
        block[f"weather_code_{m}"] = [None if g else (3 if m == "best_match" else 61) for g in gone]
        block[f"daylight_duration_{m}"] = [28800, 28800]
        block[f"sunrise_{m}"] = [30000, DAY + 30000]
        block[f"sunset_{m}"] = [58800, DAY + 58800]
    return block


def forecast(block: dict, hours: dict | None = None) -> dict:
    return weather_api.parse_forecast_response(
        weather_api.merge_models({"timezone": "UTC", "daily": block, "hourly": hours or {}})
    )


class MeanTest(unittest.TestCase):
    def test_mean_without_best_match(self):
        parsed = forecast(daily(dict(zip(M, ([1, 1], [2, 2], [3, 3], [6, 6], [99, 99])))))
        day = parsed["forecast"][0]
        self.assertEqual(day["radiation_sum"], 3)
        self.assertEqual(day["source"], "mean4")
        self.assertEqual((day["sunshine_duration"], day["temp_max"], day["temp_min"]), (1, 8, 2))
        self.assertEqual((day["weather_code"], day["daylight_duration"]), (3, 8))
        self.assertEqual(day["sunrise"], "1970-01-02T08:20")

    def test_missing_models_are_left_out_per_day(self):
        parsed = forecast(daily(dict(zip(M, ([1, 1], [2, 2], [3, 6], [6, None], [99, 99])))))
        self.assertEqual(parsed["yesterday"]["radiation_sum"], 3)
        self.assertEqual(parsed["forecast"][0]["radiation_sum"], 3)

    def test_zero_is_data(self):
        day = forecast(daily(dict(zip(M, ([0, 0], [0, 0], [0, 0], [4, 4], [9, 9])))))["forecast"][0]
        self.assertEqual(day["radiation_sum"], 1)

    def test_one_model_left_uses_best_match(self):
        day = forecast(daily(dict(zip(M, ([1, None], [2, None], [3, None], [6, 5], [9, 9])))))["forecast"][0]
        self.assertEqual((day["radiation_sum"], day["source"]), (9, "single"))

    def test_one_model_and_no_best_match(self):
        day = forecast(daily(dict(zip(M, ([1, None], [2, None], [3, None], [6, 5], [9, None])))))["forecast"][0]
        self.assertEqual((day["radiation_sum"], day["source"], day["weather_code"]), (5, "single", 61))

    def test_models_missing_from_the_response(self):
        day = forecast(daily({"ecmwf_ifs": [2, 2], "gfs_seamless": [4, 4], "best_match": [9, 9]}))["forecast"][0]
        self.assertEqual((day["radiation_sum"], day["source"]), (3, "mean4"))

    def test_plain_response_unchanged(self):
        data = {"daily": {"time": [0], "shortwave_radiation_sum": [5]}, "hourly": {"time": [3600]}}
        self.assertEqual(weather_api.merge_models(data), data)
        self.assertEqual(weather_api._parse_day({"time": ["2026-12-26"]}, 0)["source"], "single")

    def test_zero_degrees_stay_zero(self):
        block = daily(dict(zip(M, ([1, 1],) * 5)))
        for m in M:
            block[f"temperature_2m_max_{m}"] = block[f"temperature_2m_min_{m}"] = [0.0, 0.0]
        day = forecast(block)["forecast"][0]
        self.assertEqual((day["temp_max"], day["temp_min"]), (0.0, 0.0))

    def test_hours(self):
        hours = {"time": [3600, 7200]}
        for m, g in zip(M, ([100, 100], [200, 300], [None, None], [None, None], [900, 900])):
            hours[f"shortwave_radiation_{m}"] = g
            hours[f"direct_normal_irradiance_{m}"] = [v and v / 2 for v in g]
            hours[f"diffuse_radiation_{m}"] = [v and v / 4 for v in g]
        block = daily(dict(zip(M, ([1, 1],) * 5)))
        self.assertEqual(
            forecast(block, hours)["hourly"],
            {0: hourly.Irradiance(150, 75, 37.5), 3600: hourly.Irradiance(200, 100, 50)},
        )


if __name__ == "__main__":
    unittest.main()
