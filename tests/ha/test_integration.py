"""Integration test with a real Home Assistant core (optional).

Needs:  pip install pytest-homeassistant-custom-component
Run from the repository root:  pytest tests/ha -o asyncio_mode=auto
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.solarforecast import energy
from custom_components.solarforecast.const import DOMAIN
from custom_components.solarforecast.hourly import Irradiance
from custom_components.solarforecast.weather_api import HOURLY_FIELDS

BERLIN = ZoneInfo("Europe/Berlin")


@pytest.fixture
def no_frontend(hass):
    """The card registration needs the real frontend; not part of these tests."""
    hass.config.components.update({"frontend", "lovelace", "http", "energy"})
    with patch("custom_components.solarforecast._async_register_frontend_resources"):
        yield


def _forecast_payload(peak_hour: int = 12) -> dict:
    today = dt_util.now().astimezone(BERLIN).date()
    days = [today - timedelta(days=1) + timedelta(days=i) for i in range(9)]
    midnight = [int(datetime(d.year, d.month, d.day, tzinfo=BERLIN).timestamp()) for d in days]
    first = midnight[0]
    hours = [first + 3600 * (i + 1) for i in range(24 * 9)]

    def irr(t):
        h = datetime.fromtimestamp(t - 1800, BERLIN).hour
        return max(0, 400 - 60 * abs(h - peak_hour)) if 8 <= h <= 16 else 0

    return {
        "timezone": "Europe/Berlin",
        "daily": {
            "time": midnight,
            "weather_code": [1] * 9,
            "shortwave_radiation_sum": [5.0] * 9,
            "temperature_2m_max": [10] * 9,
            "temperature_2m_min": [3] * 9,
            "sunshine_duration": [20000] * 9,
            "daylight_duration": [32000] * 9,
            "sunrise": [m + 7 * 3600 for m in midnight],
            "sunset": [m + 17 * 3600 for m in midnight],
        },
        "hourly": {
            "time": hours,
            "shortwave_radiation": [irr(t) for t in hours],
            "direct_normal_irradiance": [irr(t) * 1.5 for t in hours],
            "diffuse_radiation": [irr(t) * 0.3 for t in hours],
        },
    }


@pytest.mark.parametrize("tilted", [False, True])
async def test_setup_sensors_and_energy(recorder_mock, enable_custom_integrations, hass: HomeAssistant, no_frontend, aioclient_mock, tilted):
    await hass.config.async_set_time_zone("Europe/Berlin")
    aioclient_mock.get("https://api.open-meteo.com/v1/forecast", json=_forecast_payload())
    aioclient_mock.get("https://archive-api.open-meteo.com/v1/archive", json={"daily": {"time": []}})
    aioclient_mock.get("https://historical-forecast-api.open-meteo.com/v1/forecast", json={"hourly": {}})

    hass.states.async_set(
        "sensor.pv", "100", {"device_class": "energy", "state_class": "total_increasing", "unit_of_measurement": "kWh"}
    )
    options = {"tilt": 46, "azimuth": 150} if tilted else {}
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        minor_version=2,
        title="Home",
        data={"latitude": 51.0, "longitude": 6.9, "solar_sensor": "sensor.pv", "location_name": "Home"},
        options=options,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.minor_version == 3
    sent = [call for call in aioclient_mock.mock_calls if "api.open-meteo.com" in str(call[1])]
    params = sent[0][1].query
    assert params["timeformat"] == "unixtime"
    # The orientation is applied locally, Open-Meteo always gets the same request
    assert params["hourly"] == HOURLY_FIELDS
    assert "tilt" not in params and "azimuth" not in params

    coordinator = hass.data[DOMAIN][entry.entry_id]
    series = coordinator.data["hourly"]
    assert series
    today_total = coordinator.data["forecasts"][0]["expected_kwh"]
    today = dt_util.now().astimezone(BERLIN).date()
    day_sum = sum(k for e, k in series if datetime.fromtimestamp(e, BERLIN).date() == today)
    assert day_sum == pytest.approx(today_total, abs=0.01)

    forecast = await energy.async_get_solar_forecast(hass, entry.entry_id)
    wh = forecast["wh_hours"]
    assert len(wh) == len(series)
    first_key = next(iter(wh))
    assert datetime.fromisoformat(first_key).tzinfo is not None
    assert await energy.async_get_solar_forecast(hass, "unknown") is None

    states = {s.entity_id: s for s in hass.states.async_all("sensor")}
    for suffix in (
        "power_now", "energy_current_hour", "energy_next_hour", "remaining_today",
        "peak_time_today", "peak_time_tomorrow", "best_2h_window", "best_3h_window",
    ):
        matches = [e for e in states if e.endswith(suffix)]
        assert matches, f"missing sensor *{suffix}: {sorted(states)}"
        assert states[matches[0]].state not in ("unavailable",), matches[0]
    today_sensor = [s for e, s in states.items() if e.endswith("solar_forecast_today")][0]
    assert today_sensor.attributes["hourly"]

    # The mean of several models has many decimals, the attributes have few
    coordinator.data["forecasts"][0].update(temp_max=8.924999999999999, temp_min=5.175, radiation_sum=3.14159)
    coordinator.async_update_listeners()
    attributes = hass.states.get(today_sensor.entity_id).attributes
    assert (attributes["temp_max_c"], attributes["temp_min_c"], attributes["radiation_mj_m2"]) == (8.9, 5.2, 3.14)

    peak = [s for e, s in states.items() if e.endswith("peak_time_tomorrow")][0]
    assert datetime.fromisoformat(peak.state).astimezone(BERLIN).hour in ((11, 12) if tilted else (12,))

    # No learned hours yet: manual orientation if set, horizontal otherwise
    power = [s for e, s in states.items() if e.endswith("power_now")][0]
    if tilted:
        assert power.attributes["orientation_source"] == "manual"
        assert (power.attributes["tilt"], power.attributes["azimuth"]) == (46, 150)
    else:
        assert power.attributes["orientation_source"] == "horizontal"
        assert power.attributes["tilt"] is None


async def test_options_flow_orientation(recorder_mock, enable_custom_integrations, hass: HomeAssistant, no_frontend, aioclient_mock):
    aioclient_mock.get("https://api.open-meteo.com/v1/forecast", json=_forecast_payload())
    aioclient_mock.get("https://archive-api.open-meteo.com/v1/archive", json={"daily": {"time": []}})
    aioclient_mock.get("https://historical-forecast-api.open-meteo.com/v1/forecast", json={"hourly": {}})
    hass.states.async_set(
        "sensor.pv", "100", {"device_class": "energy", "state_class": "total_increasing", "unit_of_measurement": "kWh"}
    )
    entry = MockConfigEntry(
        domain=DOMAIN, version=1, minor_version=3, title="Home",
        data={"latitude": 51.0, "longitude": 6.9, "solar_sensor": "sensor.pv", "location_name": "Home"},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == "form"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"solar_sensor": "sensor.pv", "tilt": 46}
    )
    assert result["errors"] == {"base": "orientation_incomplete"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"solar_sensor": "sensor.pv", "tilt": 46, "azimuth": 150, "learn_from": "2026-10-20"}
    )
    assert result["type"] == "create_entry"
    assert entry.options == {"solar_sensor": "sensor.pv", "tilt": 46, "azimuth": 150, "learn_from": "2026-10-20"}


async def test_hourly_learning_from_recorder(recorder_mock, enable_custom_integrations, hass: HomeAssistant, no_frontend, aioclient_mock):
    """Hours learned from recorder statistics, matched with Open-Meteo hours."""
    from homeassistant.components.recorder.models import StatisticMeanType, StatisticMetaData
    from homeassistant.components.recorder.statistics import async_import_statistics
    from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

    await hass.config.async_set_time_zone("Europe/Berlin")
    now = dt_util.utcnow()
    start_day = (now - timedelta(days=5)).astimezone(BERLIN).replace(hour=0, minute=0, second=0, microsecond=0)

    # 5 days of hourly statistics: production 08-16 local, 1 kWh per hour
    rows, total = [], 0.0
    t = start_day
    while t < now.astimezone(BERLIN).replace(hour=0, minute=0, second=0, microsecond=0):
        if 8 <= t.hour < 16:
            total += 1.0
        rows.append({"start": t.astimezone(timezone.utc), "state": total, "sum": total})
        t += timedelta(hours=1)
    metadata = StatisticMetaData(
        has_sum=True, mean_type=StatisticMeanType.NONE, name=None, source="recorder",
        statistic_id="sensor.pv", unit_of_measurement="kWh", unit_class="energy",
    )
    async_import_statistics(hass, metadata, rows)
    await async_wait_recording_done(hass)

    # Historical irradiance: same hours sunny (value at T covers T-1h..T)
    hist_times = [int(r["start"].timestamp()) + 3600 for r in rows]
    hist_vals = [300 if 8 <= r["start"].astimezone(BERLIN).hour < 16 else 0 for r in rows]
    aioclient_mock.get(
        "https://historical-forecast-api.open-meteo.com/v1/forecast",
        json={"hourly": {
            "time": hist_times,
            "shortwave_radiation": hist_vals,
            "direct_normal_irradiance": [v * 2 for v in hist_vals],
            "diffuse_radiation": [v / 3 for v in hist_vals],
        }},
    )
    aioclient_mock.get("https://api.open-meteo.com/v1/forecast", json=_forecast_payload())
    aioclient_mock.get("https://archive-api.open-meteo.com/v1/archive", json={"daily": {"time": []}})
    hass.states.async_set(
        "sensor.pv", str(total), {"device_class": "energy", "state_class": "total_increasing", "unit_of_measurement": "kWh"}
    )
    entry = MockConfigEntry(
        domain=DOMAIN, version=1, minor_version=3, title="Home",
        data={"latitude": 51.0, "longitude": 6.9, "solar_sensor": "sensor.pv", "location_name": "Home"},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = hass.data[DOMAIN][entry.entry_id]
    learned = coordinator._samples
    assert len(learned) == 5 * 8
    for sample in learned:
        assert 8 <= datetime.fromtimestamp(sample.start, BERLIN).hour < 16
        assert sample.energy_kwh == pytest.approx(1.0)
        assert sample.irradiance == Irradiance(300, 600, 100)
    hist_calls = [c for c in aioclient_mock.mock_calls if "historical-forecast" in str(c[1])]
    assert hist_calls[0][1].query["timezone"] == "GMT"
    assert hist_calls[0][1].query["hourly"] == HOURLY_FIELDS
    assert coordinator.data["hourly_learned_hours"] == 40
    # Five days are too few to detect an orientation: horizontal, checked today
    assert coordinator.data["hourly_source"] == "horizontal"
    assert coordinator._detected_on == dt_util.now().date()


@pytest.mark.parametrize(("unit", "scale"), [("Wh", 1000.0), ("kWh", 1.0), ("MWh", 0.001)])
async def test_energy_unit_of_yield_sensor(recorder_mock, enable_custom_integrations, hass: HomeAssistant, no_frontend, aioclient_mock, unit, scale):
    """Issue #3: a yield sensor in Wh or MWh is read as kWh (hours and days)."""
    from homeassistant.components.recorder.models import StatisticMeanType, StatisticMetaData
    from homeassistant.components.recorder.statistics import async_import_statistics
    from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

    await hass.config.async_set_time_zone("Europe/Berlin")
    now = dt_util.utcnow()
    midnight = now.astimezone(BERLIN).replace(hour=0, minute=0, second=0, microsecond=0)
    start_day = midnight - timedelta(days=3)

    # 3 days, 1 kWh per hour from 08 to 16 local, stored in the sensor's unit
    rows, total = [], 0.0
    t = start_day
    while t < midnight:
        if 8 <= t.hour < 16:
            total += 1.0
        rows.append({"start": t.astimezone(timezone.utc), "state": total * scale, "sum": total * scale})
        t += timedelta(hours=1)
    metadata = StatisticMetaData(
        has_sum=True, mean_type=StatisticMeanType.NONE, name=None, source="recorder",
        statistic_id="sensor.pv", unit_of_measurement=unit, unit_class="energy",
    )
    async_import_statistics(hass, metadata, rows)
    await async_wait_recording_done(hass)

    hist_times = [int(r["start"].timestamp()) + 3600 for r in rows]
    hist_vals = [300 if 8 <= r["start"].astimezone(BERLIN).hour < 16 else 0 for r in rows]
    aioclient_mock.get(
        "https://historical-forecast-api.open-meteo.com/v1/forecast",
        json={"hourly": {
            "time": hist_times,
            "shortwave_radiation": hist_vals,
            "direct_normal_irradiance": [v * 2 for v in hist_vals],
            "diffuse_radiation": [v / 3 for v in hist_vals],
        }},
    )
    aioclient_mock.get("https://api.open-meteo.com/v1/forecast", json=_forecast_payload())
    aioclient_mock.get("https://archive-api.open-meteo.com/v1/archive", json={"daily": {"time": []}})
    hass.states.async_set(
        "sensor.pv", str(total * scale), {"device_class": "energy", "state_class": "total_increasing", "unit_of_measurement": unit}
    )
    entry = MockConfigEntry(
        domain=DOMAIN, version=1, minor_version=3, title="Home",
        data={"latitude": 51.0, "longitude": 6.9, "solar_sensor": "sensor.pv", "location_name": "Home"},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = hass.data[DOMAIN][entry.entry_id]
    assert len(coordinator._samples) == 3 * 8
    for sample in coordinator._samples:
        assert sample.energy_kwh == pytest.approx(1.0)

    daily = await coordinator._get_daily_solar_yields()
    assert daily
    assert all(v == pytest.approx(8.0) for v in daily.values()), daily


@pytest.mark.parametrize(
    "stored",
    [
        # Up to 1.1.0: no sensor, energy in the sensor's own unit (here Wh)
        {"format": 2, "samples": [[1792476000, 120.0, 50.0, 80.0, 20.0]], "detected": None, "detected_on": None},
        # Current format, but learned from another yield sensor
        {"format": 3, "sensor": "sensor.other", "samples": [[1792476000, 0.12, 50.0, 80.0, 20.0]], "detected": None, "detected_on": None},
    ],
)
async def test_hourly_store_of_old_format_or_other_sensor_is_relearned(recorder_mock, enable_custom_integrations, hass: HomeAssistant, no_frontend, aioclient_mock, hass_storage, stored):
    """Hours that may be in Wh, or come from another sensor, are learned again."""
    aioclient_mock.get("https://api.open-meteo.com/v1/forecast", json=_forecast_payload())
    aioclient_mock.get("https://archive-api.open-meteo.com/v1/archive", json={"daily": {"time": []}})
    aioclient_mock.get("https://historical-forecast-api.open-meteo.com/v1/forecast", json={"hourly": {}})
    hass.states.async_set(
        "sensor.pv", "100", {"device_class": "energy", "state_class": "total_increasing", "unit_of_measurement": "kWh"}
    )
    entry = MockConfigEntry(
        domain=DOMAIN, version=1, minor_version=3, title="Home",
        data={"latitude": 51.0, "longitude": 6.9, "solar_sensor": "sensor.pv", "location_name": "Home"},
    )
    hass_storage[f"{DOMAIN}_{entry.entry_id}_hourly"] = {
        "version": 1, "minor_version": 1, "key": f"{DOMAIN}_{entry.entry_id}_hourly", "data": stored,
    }
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.data[DOMAIN][entry.entry_id]._samples == []


async def test_old_hourly_store_is_relearned(recorder_mock, enable_custom_integrations, hass: HomeAssistant, no_frontend, aioclient_mock, hass_storage):
    """Hours stored by 1.1.0b1 (one irradiance value) are dropped and learned again."""
    aioclient_mock.get("https://api.open-meteo.com/v1/forecast", json=_forecast_payload())
    aioclient_mock.get("https://archive-api.open-meteo.com/v1/archive", json={"daily": {"time": []}})
    aioclient_mock.get("https://historical-forecast-api.open-meteo.com/v1/forecast", json={"hourly": {}})
    hass.states.async_set(
        "sensor.pv", "100", {"device_class": "energy", "state_class": "total_increasing", "unit_of_measurement": "kWh"}
    )
    entry = MockConfigEntry(
        domain=DOMAIN, version=1, minor_version=3, title="Home",
        data={"latitude": 51.0, "longitude": 6.9, "solar_sensor": "sensor.pv", "location_name": "Home"},
    )
    hass_storage[f"{DOMAIN}_{entry.entry_id}_hourly"] = {
        "version": 1, "minor_version": 1, "key": f"{DOMAIN}_{entry.entry_id}_hourly",
        "data": {"orientation": "46/150", "samples": [[1792476000, 0.12, 50.0]]},
    }
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.data[DOMAIN][entry.entry_id]._samples == []


async def test_offered_as_energy_forecast(recorder_mock, enable_custom_integrations, hass: HomeAssistant, no_frontend, aioclient_mock):
    """The energy settings dialog lists only 'service' integrations as solar forecasts."""
    aioclient_mock.get("https://api.open-meteo.com/v1/forecast", json=_forecast_payload())
    aioclient_mock.get("https://archive-api.open-meteo.com/v1/archive", json={"daily": {"time": []}})
    aioclient_mock.get("https://historical-forecast-api.open-meteo.com/v1/forecast", json={"hourly": {}})
    hass.states.async_set(
        "sensor.pv", "100", {"device_class": "energy", "state_class": "total_increasing", "unit_of_measurement": "kWh"}
    )
    entry = MockConfigEntry(
        domain=DOMAIN, version=1, minor_version=3, title="Home",
        data={"latitude": 51.0, "longitude": 6.9, "solar_sensor": "sensor.pv", "location_name": "Home"},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    # The frontend's solar settings dialog asks for config entries with
    # type_filter ["service"]; other integration types are not listed there.
    from homeassistant.components.energy.websocket_api import async_get_energy_platforms
    from homeassistant.loader import async_get_integration

    integration = await async_get_integration(hass, DOMAIN)
    assert integration.integration_type == "service"
    assert DOMAIN in await async_get_energy_platforms(hass)


async def test_started_hours_frozen_and_morning_kept(recorder_mock, enable_custom_integrations, hass: HomeAssistant, no_frontend, aioclient_mock, freezer):
    """A later forecast does not rewrite hours that have begun; the morning forecast stays."""
    await hass.config.async_set_time_zone("Europe/Berlin")
    freezer.move_to(datetime(2026, 11, 13, 9, 30, tzinfo=BERLIN))
    aioclient_mock.get("https://api.open-meteo.com/v1/forecast", json=_forecast_payload(peak_hour=11))
    aioclient_mock.get("https://archive-api.open-meteo.com/v1/archive", json={"daily": {"time": []}})
    aioclient_mock.get("https://historical-forecast-api.open-meteo.com/v1/forecast", json={"hourly": {}})
    hass.states.async_set(
        "sensor.pv", "100", {"device_class": "energy", "state_class": "total_increasing", "unit_of_measurement": "kWh"}
    )
    entry = MockConfigEntry(
        domain=DOMAIN, version=1, minor_version=3, title="Home",
        data={"latitude": 51.0, "longitude": 6.9, "solar_sensor": "sensor.pv", "location_name": "Home"},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = hass.data[DOMAIN][entry.entry_id]
    first = dict(coordinator.data["hourly"])
    hour = {h: int(datetime(2026, 11, 13, h, tzinfo=BERLIN).timestamp()) for h in range(24)}
    assert coordinator.data["morning"]["date"] == "2026-11-13"

    # One hour later the weather forecast moved the peak into the afternoon
    freezer.move_to(datetime(2026, 11, 13, 10, 30, tzinfo=BERLIN))
    aioclient_mock.clear_requests()
    aioclient_mock.get("https://api.open-meteo.com/v1/forecast", json=_forecast_payload(peak_hour=14))
    aioclient_mock.get("https://archive-api.open-meteo.com/v1/archive", json={"daily": {"time": []}})
    aioclient_mock.get("https://historical-forecast-api.open-meteo.com/v1/forecast", json={"hourly": {}})
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    second = dict(coordinator.data["hourly"])

    # 9:00 and 10:00 had begun: they keep the first forecast; 11:00 and later follow the new one
    assert second[hour[9]] == first[hour[9]]
    assert second[hour[10]] == first[hour[10]]
    assert second[hour[14]] > first[hour[14]]
    assert second[hour[11]] != first[hour[11]]

    # The morning forecast of this hour, recorded as a measurement
    states = {s.entity_id: s for s in hass.states.async_all("sensor")}
    morning = [s for e, s in states.items() if e.endswith("current_hour_morning_forecast")][0]
    assert float(morning.state) == pytest.approx(round(first[hour[10]], 3))
    assert morning.attributes["state_class"] == "measurement"
    current = [s for e, s in states.items() if e.endswith("energy_current_hour")][0]
    assert float(current.state) == pytest.approx(round(first[hour[10]], 3))


async def test_radiation_correction_and_accuracy(recorder_mock, enable_custom_integrations, hass: HomeAssistant, no_frontend, aioclient_mock):
    """Grey days measured brighter than forecast raise the grey-day forecast."""
    from homeassistant.components.recorder.models import StatisticMeanType, StatisticMetaData
    from homeassistant.components.recorder.statistics import async_import_statistics
    from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

    from custom_components.solarforecast.ml_engine import calculate_expected_yield

    await hass.config.async_set_time_zone("Europe/Berlin")
    now = dt_util.utcnow()
    midnight = now.astimezone(BERLIN).replace(hour=0, minute=0, second=0, microsecond=0)

    # 8 days, 1 kWh per hour from 08 to 16 local
    rows, total = [], 0.0
    t = midnight - timedelta(days=8)
    while t < midnight:
        if 8 <= t.hour < 16:
            total += 1.0
        rows.append({"start": t.astimezone(timezone.utc), "state": total, "sum": total})
        t += timedelta(hours=1)
    metadata = StatisticMetaData(
        has_sum=True, mean_type=StatisticMeanType.NONE, name=None, source="recorder",
        statistic_id="sensor.pv", unit_of_measurement="kWh", unit_class="energy",
    )
    async_import_statistics(hass, metadata, rows)
    await async_wait_recording_done(hass)

    dates = [(midnight - timedelta(days=i)).date().isoformat() for i in range(12, -1, -1)]

    def daily(radiation):
        n = len(dates)
        return {
            "time": dates,
            "weather_code": [3] * n,
            "shortwave_radiation_sum": [radiation] * n,
            "temperature_2m_max": [8] * n,
            "temperature_2m_min": [4] * n,
            "sunshine_duration": [0] * n,      # grey: overcast bucket
            "daylight_duration": [28000] * n,
            "sunrise": [f"{d}T08:30" for d in dates],
            "sunset": [f"{d}T16:30" for d in dates],
        }

    # Measured 4 MJ/m², forecast was 2 MJ/m²: ratio 2
    aioclient_mock.get("https://archive-api.open-meteo.com/v1/archive", json={"daily": daily(4.0)})
    aioclient_mock.get(
        "https://historical-forecast-api.open-meteo.com/v1/forecast",
        json={"hourly": {}, "daily": daily(2.0)},
    )
    payload = _forecast_payload()
    payload["daily"]["sunshine_duration"] = [0] * 9
    aioclient_mock.get("https://api.open-meteo.com/v1/forecast", json=payload)
    hass.states.async_set(
        "sensor.pv", str(total), {"device_class": "energy", "state_class": "total_increasing", "unit_of_measurement": "kWh"}
    )
    entry = MockConfigEntry(
        domain=DOMAIN, version=1, minor_version=3, title="Home",
        data={"latitude": 51.0, "longitude": 6.9, "solar_sensor": "sensor.pv", "location_name": "Home"},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = hass.data[DOMAIN][entry.entry_id]
    real = [e for e in coordinator.history if not e.get("is_auto_fill")]
    assert len(real) >= 5
    for e in real:
        assert e["forecast_radiation"] == 2.0
        assert e["forecast_bucket"] == "overcast"
    assert coordinator.data["radiation_correction"] == {"sunny": 1.0, "mixed": 1.0, "overcast": 2.0}

    today = coordinator.data["forecasts"][0]
    uncorrected = calculate_expected_yield(today, coordinator.history)
    assert today["expected_kwh"] == pytest.approx(2 * uncorrected, abs=0.02)

    # No morning forecast of a finished day yet: accuracy unknown
    states = {s.entity_id: s for s in hass.states.async_all("sensor")}
    accuracy = [s for e, s in states.items() if e.endswith("model_accuracy")][0]
    assert accuracy.state == "unknown"
    assert accuracy.attributes["radiation_correction"]["overcast"] == 2.0
    # Hidden since 1.3.0: the accuracy attributes are gone
    for hidden in ("days_compared", "bias_percent", "mean_deviation_kwh"):
        assert hidden not in accuracy.attributes
    assert accuracy.attributes["training_completeness"] > 0


async def test_forecast_archive(recorder_mock, enable_custom_integrations, hass: HomeAssistant, no_frontend, aioclient_mock, freezer, hass_storage):
    """Slots at 0/6/12/18 h, missed ones marked, past days closed with real hours."""
    from homeassistant.components.recorder.models import StatisticMeanType, StatisticMetaData
    from homeassistant.components.recorder.statistics import async_import_statistics
    from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

    await hass.config.async_set_time_zone("Europe/Berlin")
    freezer.move_to(datetime(2026, 12, 22, 9, 30, tzinfo=BERLIN))

    # 22.12.: 0.5 kWh per hour from 10 to 14 local
    rows, total = [], 0.0
    t = datetime(2026, 12, 21, 0, tzinfo=BERLIN)
    while t < datetime(2026, 12, 23, tzinfo=BERLIN):
        if t.day == 22 and 10 <= t.hour < 14:
            total += 0.5
        rows.append({"start": t.astimezone(timezone.utc), "state": total, "sum": total})
        t += timedelta(hours=1)
    async_import_statistics(hass, StatisticMetaData(
        has_sum=True, mean_type=StatisticMeanType.NONE, name=None, source="recorder",
        statistic_id="sensor.pv", unit_of_measurement="kWh", unit_class="energy",
    ), rows)
    await async_wait_recording_done(hass)

    def mock_apis():
        aioclient_mock.clear_requests()
        aioclient_mock.get("https://api.open-meteo.com/v1/forecast", json=_forecast_payload())
        aioclient_mock.get("https://archive-api.open-meteo.com/v1/archive", json={"daily": {"time": []}})
        aioclient_mock.get("https://historical-forecast-api.open-meteo.com/v1/forecast", json={"hourly": {}})

    mock_apis()
    hass.states.async_set(
        "sensor.pv", str(total), {"device_class": "energy", "state_class": "total_increasing", "unit_of_measurement": "kWh"}
    )
    entry = MockConfigEntry(
        domain=DOMAIN, version=1, minor_version=3, title="Home",
        data={"latitude": 51.0, "longitude": 6.9, "solar_sensor": "sensor.pv", "location_name": "Home"},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = hass.data[DOMAIN][entry.entry_id]

    day = coordinator._archive["days"]["2026-12-22"]
    assert day["slots"]["0"] is None             # installed after 06:00
    captured, day_kwh, rest_kwh, bucket, tomorrow = day["slots"]["6"]
    assert day_kwh == pytest.approx(coordinator.data["forecasts"][0]["expected_kwh"], abs=0.01)
    assert 0 < rest_kwh <= day_kwh + 0.01
    assert bucket in ("sunny", "mixed", "overcast")
    assert tomorrow is None

    # 18:05: the slot keeps tomorrow's forecast too
    freezer.move_to(datetime(2026, 12, 22, 18, 5, tzinfo=BERLIN))
    mock_apis()
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    day = coordinator._archive["days"]["2026-12-22"]
    assert day["slots"]["12"] is None              # no update between 12 and 18
    assert day["slots"]["18"][4] == pytest.approx(coordinator.data["forecasts"][1]["expected_kwh"], abs=0.01)
    assert day["slots"]["18"][2] == pytest.approx(0, abs=0.01)  # nothing left after sunset

    # Next morning 03:10: slot 0 caught up late, yesterday closed with its hours
    freezer.move_to(datetime(2026, 12, 23, 3, 10, tzinfo=BERLIN))
    mock_apis()
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    archive = coordinator._archive
    assert archive["days"]["2026-12-23"]["slots"]["0"][0] == int(datetime(2026, 12, 23, 3, 10, tzinfo=BERLIN).timestamp())
    closed = archive["days"]["2026-12-22"]
    start = datetime.fromtimestamp(closed["start"], BERLIN)
    by_hour = {(start + timedelta(hours=i)).hour: v for i, v in enumerate(closed["yield"])}
    assert [by_hour[h] for h in (10, 11, 12, 13)] == [0.5, 0.5, 0.5, 0.5]
    assert by_hour[9] == 0.0 and by_hour[14] == 0.0
    assert len(closed["clear_sky"]) == len(closed["yield"])
    assert max(closed["clear_sky"]) > 100

    # Saved locally, nothing else
    stored = hass_storage[f"{DOMAIN}_{entry.entry_id}_archive"]["data"]
    assert stored["format"] == 1 and "2026-12-22" in stored["days"]
    assert not [c for c in aioclient_mock.mock_calls if "open-meteo" not in str(c[1])]

    # The accuracy sensor stays, unknown
    accuracy = [s for s in hass.states.async_all("sensor") if s.entity_id.endswith("model_accuracy")][0]
    assert accuracy.state == "unknown"


async def test_update_from_one_weather_model(recorder_mock, enable_custom_integrations, hass: HomeAssistant, no_frontend, aioclient_mock, hass_storage):
    """Stored values of one model are fetched again; yields and training days stay."""
    await hass.config.async_set_time_zone("Europe/Berlin")
    models = ("icon_seamless", "ecmwf_ifs", "gfs_seamless", "meteofrance_seamless", "best_match")
    today = dt_util.now().astimezone(BERLIN).date()
    dates = [(today - timedelta(days=i)).isoformat() for i in range(6, 0, -1)]
    noon = [int(datetime.fromisoformat(f"{d}T12:00").replace(tzinfo=BERLIN).timestamp()) for d in dates]
    plain = {
        "time": dates, "weather_code": [3] * 6, "temperature_2m_max": [8] * 6, "temperature_2m_min": [4] * 6,
        "sunshine_duration": [0] * 6, "daylight_duration": [28000] * 6,
        "sunrise": [f"{d}T08:30" for d in dates], "sunset": [f"{d}T16:30" for d in dates],
    }
    past = {"time": dates}
    hours = {"time": [e + 3600 for e in noon]}
    for i, m in enumerate(models):
        past |= {f"{k}_{m}": v for k, v in plain.items() if k != "time"}
        past[f"shortwave_radiation_sum_{m}"] = [99.0 if m == "best_match" else 1.0 + i] * 6   # mean 2.5
        for k in HOURLY_FIELDS.split(","):
            hours[f"{k}_{m}"] = [999 if m == "best_match" else 100 * (i + 1)] * 6             # mean 250
    aioclient_mock.get("https://historical-forecast-api.open-meteo.com/v1/forecast", json={"hourly": hours, "daily": past})
    aioclient_mock.get("https://archive-api.open-meteo.com/v1/archive", json={"daily": {"time": []}})
    aioclient_mock.get("https://api.open-meteo.com/v1/forecast", json=_forecast_payload())
    hass.states.async_set(
        "sensor.pv", "100", {"device_class": "energy", "state_class": "total_increasing", "unit_of_measurement": "kWh"}
    )
    entry = MockConfigEntry(
        domain=DOMAIN, version=1, minor_version=3, title="Home",
        data={"latitude": 51.0, "longitude": 6.9, "solar_sensor": "sensor.pv", "location_name": "Home"},
    )
    key = f"{DOMAIN}_{entry.entry_id}"
    hass_storage[f"{key}_history"] = {"version": 1, "key": f"{key}_history", "data": {
        "data_version": 5,
        "forecast_log": {dates[-1]: {"radiation_sum": 1.0, "sunshine_duration": 0, "daylight_duration": 8, "kwh": 2.0}},
        "history": [{
            "date": d, "yield_kwh": 3.0, "radiation": 5.0, "temp_max": 8, "bucket": "overcast", "optical_index": 0.6,
            "is_auto_fill": False, "forecast_radiation": 1.0, "forecast_bucket": "overcast",
        } for d in dates],
    }}
    hass_storage[f"{key}_hourly"] = {"version": 1, "key": f"{key}_hourly", "data": {
        "format": 3, "sensor": "sensor.pv", "samples": [[e, 0.7, 50, 50, 50] for e in noon],
        "detected": None, "detected_on": None,
    }}
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = hass.data[DOMAIN][entry.entry_id]
    assert [e["yield_kwh"] for e in coordinator.history] == [3.0] * 6
    assert {e["forecast_radiation"] for e in coordinator.history} == {2.5}
    assert coordinator.data["radiation_correction"]["overcast"] == 2.0
    assert [(s.start, s.energy_kwh, s.irradiance) for s in coordinator._samples] == [
        (e, 0.7, Irradiance(250, 250, 250)) for e in noon
    ]
    assert hass_storage[f"{key}_hourly"]["data"]["format"] == 4


@pytest.mark.parametrize("status", [400, 500])
async def test_models_refused_falls_back_to_one(recorder_mock, enable_custom_integrations, hass: HomeAssistant, status):
    """A renamed model must not stop the forecast."""
    import aiohttp
    from custom_components.solarforecast import weather_api

    asked = []

    class Reply:
        def __init__(self, refused):
            self.refused = refused

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        def raise_for_status(self):
            if self.refused:
                raise aiohttp.ClientResponseError(None, (), status=status)

        async def json(self):
            return _forecast_payload()

    class Session:
        def get(self, url, params, timeout):
            asked.append("models" in params)
            return Reply("models" in params)

    result = await weather_api.fetch_forecast(Session(), 51.0, 6.9)
    assert asked == [True, False]
    assert len(result["forecast"]) == 8
    assert result["forecast"][0]["source"] == "single"


async def test_large_system_learns_its_days(recorder_mock, enable_custom_integrations, hass: HomeAssistant, no_frontend, aioclient_mock, caplog):
    """A large system is above index 4 every day; only the odd day is skipped."""
    from homeassistant.components.recorder.models import StatisticMeanType, StatisticMetaData
    from homeassistant.components.recorder.statistics import async_import_statistics
    from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

    await hass.config.async_set_time_zone("Europe/Berlin")
    midnight = dt_util.utcnow().astimezone(BERLIN).replace(hour=0, minute=0, second=0, microsecond=0)
    odd_day = (midnight - timedelta(days=3)).date()

    # 24 kWh a day at 4 MJ/m²: index about 5.8. One day reports three times as much.
    rows, total = [], 0.0
    t = midnight - timedelta(days=9)
    while t < midnight:
        if 8 <= t.hour < 16:
            total += 9.0 if t.date() == odd_day else 3.0
        rows.append({"start": t.astimezone(timezone.utc), "state": total, "sum": total})
        t += timedelta(hours=1)
    metadata = StatisticMetaData(
        has_sum=True, mean_type=StatisticMeanType.NONE, name=None, source="recorder",
        statistic_id="sensor.pv", unit_of_measurement="kWh", unit_class="energy",
    )
    async_import_statistics(hass, metadata, rows)
    await async_wait_recording_done(hass)

    dates = [(midnight - timedelta(days=i)).date().isoformat() for i in range(12, -1, -1)]
    n = len(dates)
    weather = {
        "time": dates,
        "weather_code": [0] * n,
        "shortwave_radiation_sum": [4.0] * n,
        "temperature_2m_max": [8] * n,
        "temperature_2m_min": [4] * n,
        "sunshine_duration": [25000] * n,
        "daylight_duration": [28000] * n,
        "sunrise": [f"{d}T08:30" for d in dates],
        "sunset": [f"{d}T16:30" for d in dates],
    }
    aioclient_mock.get("https://archive-api.open-meteo.com/v1/archive", json={"daily": weather})
    aioclient_mock.get(
        "https://historical-forecast-api.open-meteo.com/v1/forecast", json={"hourly": {}, "daily": weather}
    )
    aioclient_mock.get("https://api.open-meteo.com/v1/forecast", json=_forecast_payload())
    hass.states.async_set(
        "sensor.pv", str(total), {"device_class": "energy", "state_class": "total_increasing", "unit_of_measurement": "kWh"}
    )
    entry = MockConfigEntry(
        domain=DOMAIN, version=1, minor_version=3, title="Home",
        data={"latitude": 51.0, "longitude": 6.9, "solar_sensor": "sensor.pv", "location_name": "Home"},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    real = [e for e in hass.data[DOMAIN][entry.entry_id].history if not e.get("is_auto_fill")]
    assert len(real) >= 6
    assert all(e["optical_index"] > 4 for e in real)
    assert odd_day.isoformat() not in {e["date"] for e in real}
    assert f"Skipping {odd_day.isoformat()}" in caplog.text
