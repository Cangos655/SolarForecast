"""Local forecast archive: what was forecast and what really came.

Pure Python (no Home Assistant imports) so it can be tested on its own.
Nothing here leaves the Home Assistant instance and nothing is calculated
from it: the archive only collects data for a later, better accuracy
measure.

Per local day the archive keeps:
  * ``slots``: at 0, 6, 12 and 18 o'clock the forecast for the whole day and
    for the rest of the day, the weather bucket of that forecast and, at 18
    o'clock, the forecast for tomorrow. Each slot is
    ``[captured epoch, day kWh, rest kWh, bucket, tomorrow kWh]``. A slot is
    taken at the first update inside its window (slot hour up to the next
    slot), so after a restart it is caught up late, and the captured time
    shows by how much. A slot whose window passed without an update is
    stored as ``None``: missing, never guessed.
  * ``start``: epoch of the first stored hour; the lists below follow it
    hour by hour. Only daylight hours are kept, with one hour more before
    sunrise and after sunset.
  * ``yield``: real yield per hour in kWh, from the recorder's hourly
    statistics once the day is over (``None`` for hours without statistics).
  * ``clear_sky``: global horizontal irradiance under a clear sky per hour
    in Wh/m² (Haurwitz model), the ceiling of what the hour could give.
  * ``bucket``: the weather bucket the day was trained with, if any.
"""

from __future__ import annotations

import math
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from typing import Any, Callable

from .solar_position import sun_position

ARCHIVE_FORMAT = 1
ARCHIVE_DAYS = 365          # older days are dropped
SLOT_HOURS = (0, 6, 12, 18)
TOMORROW_SLOT = 18          # slot that also keeps the forecast for tomorrow
CLOSE_AFTER_HOUR = 2        # a past day is closed from this local hour on,
                            # when the recorder has compiled its last hour


def empty_archive() -> dict[str, Any]:
    return {"format": ARCHIVE_FORMAT, "days": {}}


def load_archive(stored: Any) -> dict[str, Any]:
    """Archive from storage; anything unknown starts empty."""
    if not isinstance(stored, dict) or stored.get("format") != ARCHIVE_FORMAT:
        return empty_archive()
    days = stored.get("days")
    if not isinstance(days, dict):
        return empty_archive()
    return {"format": ARCHIVE_FORMAT, "days": {d: v for d, v in days.items() if isinstance(v, dict)}}


def current_slot(local_hour: int) -> int:
    """Slot whose window contains this local hour."""
    return max(h for h in SLOT_HOURS if h <= local_hour)


def day_start_epochs(day: date, tz: tzinfo) -> list[int]:
    """Epochs of the starts of all hours of a local day (23–25 hours)."""
    start = datetime.combine(day, time(0), tz).astimezone(timezone.utc)
    end = datetime.combine(day + timedelta(days=1), time(0), tz).astimezone(timezone.utc)
    hours = int(round((end - start).total_seconds() / 3600))
    first = int(start.timestamp())
    return [first + 3600 * i for i in range(hours)]


def clear_sky_ghi(epoch: int, latitude: float, longitude: float) -> float:
    """Clear-sky global horizontal irradiance of one hour, Wh/m² (Haurwitz),
    taken at the middle of the hour."""
    mid = datetime.fromtimestamp(epoch + 1800, timezone.utc)
    _, elevation = sun_position(mid, latitude, longitude)
    if elevation <= 0:
        return 0.0
    cos_z = math.sin(math.radians(elevation))
    return 1098.0 * cos_z * math.exp(-0.057 / cos_z)


def _day(archive: dict[str, Any], day: date) -> dict[str, Any]:
    return archive["days"].setdefault(day.isoformat(), {"slots": {}})


def update_slots(
    archive: dict[str, Any],
    now: datetime,
    tz: tzinfo,
    take: Callable[[int], list[Any]],
) -> bool:
    """Take the current slot if it is not taken yet and mark missed ones.

    ``take(slot_hour)`` returns ``[day kWh, rest kWh, bucket, tomorrow kWh]``
    for today as it stands now. Returns True when the archive changed.
    """
    local = now.astimezone(tz)
    today = local.date()
    slot = current_slot(local.hour)
    changed = False

    # Days between the newest archived day and today: every slot missed
    days = archive["days"]
    if days:
        newest = max(date.fromisoformat(d) for d in days)
        gap = newest + timedelta(days=1)
        while gap < today:
            _day(archive, gap)
            gap += timedelta(days=1)
    entry = _day(archive, today)

    for day_str, entry in days.items():
        day = date.fromisoformat(day_str)
        slots = entry.setdefault("slots", {})
        for hour in SLOT_HOURS:
            key = str(hour)
            if key in slots:
                continue
            if day < today or hour < slot:
                slots[key] = None      # window passed without an update
                changed = True

    if str(slot) not in entry["slots"]:
        day_kwh, rest_kwh, bucket, tomorrow_kwh = take(slot)
        entry["slots"][str(slot)] = [
            int(now.timestamp()),
            _round(day_kwh),
            _round(rest_kwh),
            bucket,
            _round(tomorrow_kwh) if slot == TOMORROW_SLOT else None,
        ]
        changed = True
    return changed


def days_to_close(archive: dict[str, Any], now: datetime, tz: tzinfo) -> list[date]:
    """Past days whose hourly yield is not stored yet."""
    local = now.astimezone(tz)
    if local.hour < CLOSE_AFTER_HOUR:
        return []
    today = local.date()
    return sorted(
        date.fromisoformat(d)
        for d, entry in archive["days"].items()
        if date.fromisoformat(d) < today and "yield" not in entry
    )


def close_day(
    archive: dict[str, Any],
    day: date,
    tz: tzinfo,
    hourly_yields: dict[int, float],
    latitude: float,
    longitude: float,
    bucket: str | None,
) -> None:
    """Store the real hourly yield, the clear-sky irradiance and the bucket."""
    hours = day_start_epochs(day, tz)
    sky = [round(clear_sky_ghi(e, latitude, longitude)) for e in hours]
    # Daylight only, one hour more on each side (sunrise and sunset can fall
    # into an hour whose middle is still dark). Night hours would double the
    # file; a yield at night is not expected.
    lit = [i for i, v in enumerate(sky) if v > 0]
    if lit:
        first, last = max(0, lit[0] - 1), min(len(hours) - 1, lit[-1] + 1)
    else:  # polar night
        first, last = 0, -1
    entry = _day(archive, day)
    entry["start"] = hours[first] if lit else hours[0]
    entry["yield"] = [
        _round(hourly_yields[e], 3) if e in hourly_yields else None for e in hours[first:last + 1]
    ]
    entry["clear_sky"] = sky[first:last + 1]
    entry["bucket"] = bucket


def prune(archive: dict[str, Any], today: date) -> bool:
    """Drop days older than ARCHIVE_DAYS. Returns True when any was dropped."""
    cutoff = (today - timedelta(days=ARCHIVE_DAYS)).isoformat()
    old = [d for d in archive["days"] if d < cutoff]
    for d in old:
        del archive["days"][d]
    return bool(old)


def _round(value: Any, digits: int = 2) -> float | None:
    if value is None:
        return None
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return None
