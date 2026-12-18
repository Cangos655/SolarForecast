"""Radiation correction and honest forecast accuracy.

Radiation correction
  Weather models often get the radiation of grey days wrong: under thick
  cloud the forecast can be half of what is measured later. The optical
  index is learned against the measured (archive) radiation, so such a
  bias goes straight into the forecast.

  For every trained day the radiation that was forecast for it is kept next
  to the measured one. Per weather bucket (as forecast) the ratio
  measured / forecast is learned and the forecast radiation is multiplied
  by it. Too few days, or no forecast values at all: the ratio stays 1.0.

Forecast accuracy
  Each morning the day's forecast total is logged. Once the day is over it
  is compared with the real yield from the recorder:

      accuracy = 100 % × (1 − Σ|forecast − yield| / Σ yield)

  over the last days that have both values. Until a few days are known the
  accuracy is unknown rather than a made-up number.
"""

from __future__ import annotations

from typing import Any

from .const import (
    ACCURACY_MAX_DAYS,
    ACCURACY_MIN_DAYS,
    BUCKET_MIXED,
    BUCKET_OVERCAST,
    BUCKET_SUNNY,
    RATIO_LIMITS,
    RATIO_MAX_DAYS,
    RATIO_MIN_DAYS,
    WEIGHT_NEWEST,
    WEIGHT_OLDEST,
)

BUCKETS = (BUCKET_SUNNY, BUCKET_MIXED, BUCKET_OVERCAST)


def radiation_ratios(history: list[dict[str, Any]]) -> dict[str, float]:
    """Learn {bucket: measured / forecast radiation} from training entries.

    Uses real entries that carry ``forecast_radiation`` (> 0) and are grouped
    by ``forecast_bucket``, the bucket the forecast predicted, because that
    is the bucket known when a forecast is corrected. Ratios are taken from
    weighted sums, not averaged per day, so a day with almost no forecast
    radiation cannot blow the result up. Newer days weigh more.
    """
    low, high = RATIO_LIMITS
    ratios: dict[str, float] = {}
    for bucket in BUCKETS:
        days = [
            e for e in history
            if not e.get("is_auto_fill", False)
            and (e.get("forecast_bucket") or e.get("bucket")) == bucket
            and (e.get("forecast_radiation") or 0) > 0
            and (e.get("radiation") or 0) > 0
        ]
        if len(days) < RATIO_MIN_DAYS:
            ratios[bucket] = 1.0
            continue
        days.sort(key=lambda e: e["date"], reverse=True)
        measured = forecast = 0.0
        for i, entry in enumerate(days[:RATIO_MAX_DAYS]):
            weight = max(WEIGHT_OLDEST, WEIGHT_NEWEST - i)
            measured += entry["radiation"] * weight
            forecast += entry["forecast_radiation"] * weight
        ratios[bucket] = round(min(high, max(low, measured / forecast)), 3)
    return ratios


def forecast_accuracy(
    log: dict[str, dict[str, Any]],
    daily_yields: dict[str, float],
) -> dict[str, Any] | None:
    """Compare logged morning forecasts with real daily yields.

    ``log`` is {date: {"kwh": forecast total, ...}}, ``daily_yields`` is
    {date: kWh} from the recorder. Returns None until ACCURACY_MIN_DAYS days
    have both values, else accuracy in %, the signed bias in % (positive:
    forecast too high), the mean absolute deviation and the number of days.
    """
    pairs = []
    for day in sorted(log, reverse=True):
        kwh = (log[day] or {}).get("kwh")
        real = daily_yields.get(day)
        if kwh is None or real is None or real <= 0:
            continue
        pairs.append((float(kwh), float(real)))
        if len(pairs) >= ACCURACY_MAX_DAYS:
            break
    if len(pairs) < ACCURACY_MIN_DAYS:
        return None
    total_real = sum(r for _, r in pairs)
    abs_error = sum(abs(f - r) for f, r in pairs)
    return {
        "accuracy": round(max(0.0, 100.0 * (1.0 - abs_error / total_real)), 1),
        "bias_pct": round(100.0 * (sum(f for f, _ in pairs) - total_real) / total_real, 1),
        "mean_abs_kwh": round(abs_error / len(pairs), 2),
        "days": len(pairs),
    }
