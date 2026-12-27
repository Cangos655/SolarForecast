"""Open-Meteo API wrapper for Solar Forecast."""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp

from .const import (
    FALLBACK_MODEL,
    FORECAST_DAYS,
    FORECAST_MODELS,
    MIN_FORECAST_MODELS,
    OPEN_METEO_ARCHIVE_URL,
    OPEN_METEO_FORECAST_URL,
    OPEN_METEO_GEOCODING_URL,
    OPEN_METEO_HISTORICAL_FORECAST_URL,
    SOURCE_MEAN,
    SOURCE_SINGLE,
)
from .hourly import Irradiance, hours_from_open_meteo
from .ml_engine import ForecastDay

_LOGGER = logging.getLogger(__name__)

_DAILY_PARAMS = ",".join([
    "weather_code",
    "shortwave_radiation_sum",
    "temperature_2m_max",
    "temperature_2m_min",
    "sunshine_duration",
    "daylight_duration",
    "sunrise",
    "sunset",
])


_MODELS_PARAM = ",".join((*FORECAST_MODELS, FALLBACK_MODEL))

# Daily values that are averaged. Weather code, sunrise, sunset and daylight
# cannot be averaged or are the same everywhere; they come from one model.
_DAILY_MEAN = ("shortwave_radiation_sum", "sunshine_duration", "temperature_2m_max", "temperature_2m_min")
_HOURLY_MEAN = ("shortwave_radiation", "direct_normal_irradiance", "diffuse_radiation")


def _merge_block(block: dict[str, Any], averaged: tuple[str, ...]) -> tuple[dict[str, Any], list[str]]:
    """Merge the per-model columns of one block, returns it and the sources.

    A model counts for a day (or hour) only when it has all averaged values,
    so they always come from the same models. Models reach differently far
    into the future, therefore this is decided for every row.
    """
    models = (*FORECAST_MODELS, FALLBACK_MODEL)
    times = block.get("time") or []
    columns = {
        m: {key[: -len(m) - 1]: values for key, values in block.items() if key.endswith(f"_{m}")}
        for m in models
    }

    def value(model: str, name: str, row: int) -> Any:
        values = columns[model].get(name) or []
        return values[row] if row < len(values) else None

    merged: dict[str, Any] = {"time": times}
    names = dict.fromkeys(name for m in models for name in columns[m])
    for name in names:
        merged[name] = [None] * len(times)

    sources = []
    for row in range(len(times)):
        complete = [m for m in models if all(value(m, name, row) is not None for name in averaged)]
        members = [m for m in complete if m != FALLBACK_MODEL]
        enough = len(members) >= MIN_FORECAST_MODELS
        if not enough:
            members = [FALLBACK_MODEL] if FALLBACK_MODEL in complete else members
        sources.append(SOURCE_MEAN if enough else SOURCE_SINGLE)
        for name in names:
            if name in averaged:
                if members:
                    merged[name][row] = sum(value(m, name, row) for m in members) / len(members)
            else:
                order = (FALLBACK_MODEL, *FORECAST_MODELS)
                merged[name][row] = next((v for m in order if (v := value(m, name, row)) is not None), None)
    return merged, sources


def merge_models(data: dict[str, Any]) -> dict[str, Any]:
    """Turn a response with several weather models into one with their mean.

    Open-Meteo appends the model to every column (``sunrise_gfs_seamless``).
    A response without such columns is returned unchanged.
    """
    result = dict(data)
    for name, averaged in (("daily", _DAILY_MEAN), ("hourly", _HOURLY_MEAN)):
        block = data.get(name) or {}
        if any(key.endswith(f"_{m}") for key in block for m in (*FORECAST_MODELS, FALLBACK_MODEL)):
            result[name], sources = _merge_block(block, averaged)
            if name == "daily":
                result[name]["source"] = sources
    return result


async def _get_forecast(
    session: aiohttp.ClientSession, url: str, params: dict[str, Any], timeout: int
) -> dict[str, Any]:
    """Request a forecast as the mean of FORECAST_MODELS.

    Should Open-Meteo refuse the request, for example because it renamed a
    model, the same request without models delivers a single model.
    """
    limit = aiohttp.ClientTimeout(total=timeout)
    try:
        async with session.get(url, params={**params, "models": _MODELS_PARAM}, timeout=limit) as resp:
            resp.raise_for_status()
            return merge_models(await resp.json())
    except aiohttp.ClientResponseError as exc:
        if exc.status == 429:  # too many requests: a second one would not help
            raise
        _LOGGER.warning("Open-Meteo refused the request for several weather models (%s), using one", exc.status)
    async with session.get(url, params=params, timeout=limit) as resp:
        resp.raise_for_status()
        return await resp.json()


def _unix_to_local(value: Any, tz: ZoneInfo | None, fmt: str) -> Any:
    """Turn a unix timestamp into a local string; leave other values as they are."""
    if tz is None or not isinstance(value, (int, float)):
        return value
    return datetime.fromtimestamp(value, tz).strftime(fmt)


def _parse_day(daily: dict[str, Any], index: int, tz: ZoneInfo | None = None) -> ForecastDay:
    """Extract a single day from an Open-Meteo daily response dict.

    With ``tz`` the response uses ``timeformat=unixtime``: dates and sunrise/
    sunset come back as timestamps and are turned into the same local ISO
    strings the integration has always used.
    """
    sunshine_s = daily.get("sunshine_duration", [0])[index] or 0
    daylight_s = daily.get("daylight_duration", [1])[index] or 1
    temp_max = daily.get("temperature_2m_max", [None] * (index + 1))[index]
    temp_min = daily.get("temperature_2m_min", [None] * (index + 1))[index]
    return {
        "date": _unix_to_local(daily["time"][index], tz, "%Y-%m-%d"),
        "weather_code": daily.get("weather_code", [0])[index] or 0,
        "radiation_sum": daily.get("shortwave_radiation_sum", [0])[index] or 0.0,
        "temp_max": 20.0 if temp_max is None else temp_max,
        "temp_min": 10.0 if temp_min is None else temp_min,
        "sunshine_duration": sunshine_s / 3600,   # seconds → hours
        "daylight_duration": daylight_s / 3600,   # seconds → hours
        "sunrise": _unix_to_local((daily.get("sunrise") or [None])[index], tz, "%Y-%m-%dT%H:%M"),
        "sunset": _unix_to_local((daily.get("sunset") or [None])[index], tz, "%Y-%m-%dT%H:%M"),
        "source": daily["source"][index] if daily.get("source") else SOURCE_SINGLE,
    }


HOURLY_FIELDS = "shortwave_radiation,direct_normal_irradiance,diffuse_radiation"


def _parse_hourly(data: dict[str, Any]) -> dict[int, Irradiance]:
    hourly = data.get("hourly") or {}
    times = hourly.get("time") or []
    return hours_from_open_meteo(
        times,
        hourly.get("shortwave_radiation") or [],
        hourly.get("direct_normal_irradiance") or [None] * len(times),
        hourly.get("diffuse_radiation") or [None] * len(times),
    )


async def fetch_forecast(
    session: aiohttp.ClientSession,
    latitude: float,
    longitude: float,
) -> dict[str, Any]:
    """Fetch current forecast (8 days) + yesterday from Open-Meteo.

    Daily values and the hourly irradiance come in one request, as the mean
    of several weather models.

    Returns:
        {
            "yesterday": ForecastDay,
            "forecast": [ForecastDay, ...],   # today + 7 days
            "hourly": {hour start epoch: Irradiance},
            "timezone": "Europe/Berlin",      # time zone of the location
        }
    """
    params = {
        "latitude": latitude,
        "longitude": longitude,
        "daily": _DAILY_PARAMS,
        "hourly": HOURLY_FIELDS,
        "timezone": "auto",
        "timeformat": "unixtime",
        "past_days": 1,
        "forecast_days": FORECAST_DAYS,
    }

    data = await _get_forecast(session, OPEN_METEO_FORECAST_URL, params, 15)
    return parse_forecast_response(data)


def parse_forecast_response(data: dict[str, Any]) -> dict[str, Any]:
    """Parse a ``timeformat=unixtime`` forecast response."""
    tz_name = data.get("timezone") or "UTC"
    tz = ZoneInfo(tz_name)
    daily = data.get("daily", {})
    times = daily.get("time", [])

    if not times:
        raise ValueError("Open-Meteo returned empty daily data")

    yesterday = _parse_day(daily, 0, tz)
    forecast = [_parse_day(daily, i, tz) for i in range(1, len(times))]

    return {
        "yesterday": yesterday,
        "forecast": forecast,
        "hourly": _parse_hourly(data),
        "timezone": tz_name,
    }


async def fetch_hourly_history(
    session: aiohttp.ClientSession,
    latitude: float,
    longitude: float,
    start_date: str,
    end_date: str,
) -> dict[int, Irradiance]:
    """Hourly irradiance of past days for learning, {hour start epoch: Irradiance}.

    Uses the Historical Forecast API (stored forecasts, so the learned
    factors match what the live forecast will deliver). Requested in UTC so
    the hours line up with the recorder's hourly statistics everywhere,
    including time zones with half-hour offsets.
    """
    params = {
        "latitude": latitude,
        "longitude": longitude,
        "hourly": HOURLY_FIELDS,
        "start_date": start_date,
        "end_date": end_date,
        "timezone": "GMT",
        "timeformat": "unixtime",
    }
    try:
        data = await _get_forecast(session, OPEN_METEO_HISTORICAL_FORECAST_URL, params, 30)
    except Exception as exc:  # noqa: BLE001 - learning is best effort
        _LOGGER.warning("Could not fetch hourly history %s–%s: %s", start_date, end_date, exc)
        return {}
    return _parse_hourly(data)


async def fetch_historical_day(
    session: aiohttp.ClientSession,
    latitude: float,
    longitude: float,
    date_str: str,
) -> ForecastDay | None:
    """Fetch weather data for a single past date from the archive API."""
    params = {
        "latitude": latitude,
        "longitude": longitude,
        "start_date": date_str,
        "end_date": date_str,
        "daily": _DAILY_PARAMS,
        "timezone": "auto",
    }

    try:
        async with session.get(OPEN_METEO_ARCHIVE_URL, params=params, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            resp.raise_for_status()
            data = await resp.json()

        daily = data.get("daily", {})
        if not daily.get("time"):
            return None
        return _parse_day(daily, 0)
    except Exception as exc:
        _LOGGER.warning("Could not fetch archive data for %s: %s", date_str, exc)
        return None


async def fetch_historical_range(
    session: aiohttp.ClientSession,
    latitude: float,
    longitude: float,
    start_date: str,
    end_date: str,
    url: str = OPEN_METEO_ARCHIVE_URL,
) -> list[ForecastDay]:
    """Fetch daily weather of a date range.

    From the archive API (measured) by default; with
    ``url=OPEN_METEO_HISTORICAL_FORECAST_URL`` the stored forecasts of those
    days instead, used for the radiation correction of days that have no
    logged morning forecast.
    """
    params = {
        "latitude": latitude,
        "longitude": longitude,
        "start_date": start_date,
        "end_date": end_date,
        "daily": _DAILY_PARAMS,
        "timezone": "auto",
    }

    try:
        if url == OPEN_METEO_HISTORICAL_FORECAST_URL:
            data = await _get_forecast(session, url, params, 30)
        else:
            async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                resp.raise_for_status()
                data = await resp.json()

        daily = data.get("daily", {})
        times = daily.get("time", [])
        return [_parse_day(daily, i) for i in range(len(times))]
    except Exception as exc:
        _LOGGER.warning("Could not fetch daily weather %s–%s from %s: %s", start_date, end_date, url, exc)
        return []


async def search_location(
    session: aiohttp.ClientSession,
    city: str,
    count: int = 5,
) -> list[dict[str, Any]]:
    """Search for a city via Open-Meteo Geocoding API.

    Returns list of dicts with keys: name, latitude, longitude, country, admin1.
    """
    params = {
        "name": city,
        "count": count,
        "language": "en",
        "format": "json",
    }

    async with session.get(OPEN_METEO_GEOCODING_URL, params=params, timeout=aiohttp.ClientTimeout(total=10)) as resp:
        resp.raise_for_status()
        data = await resp.json()

    results = data.get("results", [])
    return [
        {
            "name": r.get("name", ""),
            "latitude": r.get("latitude"),
            "longitude": r.get("longitude"),
            "country": r.get("country", ""),
            "admin1": r.get("admin1", ""),
            "display_name": f"{r.get('name', '')}, {r.get('admin1', '')}, {r.get('country', '')}".strip(", "),
        }
        for r in results
        if r.get("latitude") is not None and r.get("longitude") is not None
    ]
