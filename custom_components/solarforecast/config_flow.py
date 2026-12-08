"""Config flow for Solar Forecast integration."""

from __future__ import annotations

import logging
from typing import Any

import aiohttp
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import homeassistant.helpers.config_validation as cv

from .const import (
    CONF_AZIMUTH,
    CONF_CELL_TEMP_OFFSET,
    CONF_CITY,
    CONF_LATITUDE,
    CONF_LEARN_FROM,
    CONF_LOCATION_MODE,
    CONF_LOCATION_NAME,
    CONF_LONGITUDE,
    CONF_SOLAR_SENSOR,
    CONF_TEMP_COEFFICIENT,
    CONF_TILT,
    DEFAULT_CELL_TEMP_OFFSET,
    DEFAULT_TEMP_COEFFICIENT,
    DOMAIN,
    LOCATION_MODE_CITY,
    LOCATION_MODE_HOME,
)
from .weather_api import search_location

_LOGGER = logging.getLogger(__name__)

# Units the recorder can convert to kWh (issue #3: Fronius reports Wh)
ENERGY_UNITS = {"Wh", "kWh", "MWh"}


async def _get_energy_dashboard_solar_sensors(hass: HomeAssistant) -> list[str]:
    """Return entity_ids configured as solar production sources in the HA Energy Dashboard."""
    try:
        from homeassistant.components.energy.data import async_get_manager
    except ImportError:
        return []

    manager = await async_get_manager(hass)
    if not manager.data:
        return []

    return [
        source["stat_energy_from"]
        for source in manager.data.get("energy_sources", [])
        if source.get("type") == "solar" and source.get("stat_energy_from")
    ]


async def _get_energy_sensors(hass: HomeAssistant) -> dict[str, str]:
    """Return {entity_id: friendly_name} of candidate solar production sensors.

    Prefers the sensor(s) already configured as solar sources in the HA
    Energy Dashboard - that's normally set up already and unambiguous, so
    the user doesn't have to pick their solar sensor out of every energy
    sensor in the house a second time. Falls back to scanning all energy
    sensors if the Energy Dashboard has no solar source configured yet.
    """
    entity_reg = er.async_get(hass)

    def _label(entity_id: str, state) -> str:
        entry = entity_reg.async_get(entity_id)
        friendly_name = state.attributes.get("friendly_name", entity_id)
        if entry and entry.name:
            friendly_name = entry.name
        return f"{friendly_name} ({entity_id})"

    sensors: dict[str, str] = {}
    for entity_id in await _get_energy_dashboard_solar_sensors(hass):
        state = hass.states.get(entity_id)
        if state is not None:
            sensors[entity_id] = _label(entity_id, state)
    if sensors:
        return sensors

    # Fallback: no solar source configured in the Energy Dashboard yet.
    for state in hass.states.async_all("sensor"):
        entity_id = state.entity_id
        device_class = state.attributes.get("device_class")
        state_class = state.attributes.get("state_class")
        unit = state.attributes.get("unit_of_measurement", "")

        if device_class == SensorDeviceClass.ENERGY or (
            state_class in ("total", "total_increasing") and unit in ENERGY_UNITS
        ):
            sensors[entity_id] = _label(entity_id, state)

    return sensors


class SolarForecastConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle the Solar Forecast config flow."""

    VERSION = 1
    MINOR_VERSION = 3

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}
        self._location_results: list[dict] = []

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.FlowResult:
        """Step 1: Choose location mode and solar sensor."""
        errors: dict[str, str] = {}
        energy_sensors = await _get_energy_sensors(self.hass)

        if not energy_sensors:
            errors["base"] = "no_energy_sensors"

        if user_input is not None and not errors:
            location_mode = user_input[CONF_LOCATION_MODE]
            self._data.update(user_input)

            if location_mode == LOCATION_MODE_HOME:
                self._data[CONF_LATITUDE] = self.hass.config.latitude
                self._data[CONF_LONGITUDE] = self.hass.config.longitude
                self._data[CONF_LOCATION_NAME] = self.hass.config.location_name or "Home"
                return await self.async_step_advanced()

            # City search mode
            city = user_input.get(CONF_CITY, "").strip()
            if not city:
                errors[CONF_CITY] = "city_required"
            else:
                session = async_get_clientsession(self.hass)
                try:
                    results = await search_location(session, city)
                    if not results:
                        errors[CONF_CITY] = "city_not_found"
                    elif len(results) == 1:
                        self._data[CONF_LATITUDE] = results[0]["latitude"]
                        self._data[CONF_LONGITUDE] = results[0]["longitude"]
                        self._data[CONF_LOCATION_NAME] = results[0]["display_name"]
                        return await self.async_step_advanced()
                    else:
                        self._location_results = results
                        return await self.async_step_pick_location()
                except aiohttp.ClientError:
                    errors["base"] = "cannot_connect"

        default_sensor = next(iter(energy_sensors), None)
        sensor_marker = (
            vol.Required(CONF_SOLAR_SENSOR, default=default_sensor)
            if default_sensor
            else vol.Required(CONF_SOLAR_SENSOR)
        )
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_LOCATION_MODE, default=LOCATION_MODE_HOME
                ): vol.In(
                    {
                        LOCATION_MODE_HOME: "Use HA home location",
                        LOCATION_MODE_CITY: "Search for a city",
                    }
                ),
                vol.Optional(CONF_CITY, default=""): str,
                sensor_marker: vol.In(energy_sensors),
            }
        )

        return self.async_show_form(
            step_id="user",
            data_schema=schema,
            errors=errors,
        )

    async def async_step_pick_location(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.FlowResult:
        """Step 1b: Let user pick from multiple city results."""
        if user_input is not None:
            chosen = user_input["location"]
            for r in self._location_results:
                if r["display_name"] == chosen:
                    self._data[CONF_LATITUDE] = r["latitude"]
                    self._data[CONF_LONGITUDE] = r["longitude"]
                    self._data[CONF_LOCATION_NAME] = r["display_name"]
                    break
            return await self.async_step_advanced()

        choices = {r["display_name"]: r["display_name"] for r in self._location_results}
        schema = vol.Schema({vol.Required("location"): vol.In(choices)})
        return self.async_show_form(step_id="pick_location", data_schema=schema)

    async def async_step_advanced(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.FlowResult:
        """Skipped during setup – defaults are applied automatically.

        Advanced parameters (temp coefficient, cell temp offset) are available
        for adjustment via the Options Flow (gear icon) after setup.
        """
        self._data.setdefault(CONF_TEMP_COEFFICIENT, DEFAULT_TEMP_COEFFICIENT)
        self._data.setdefault(CONF_CELL_TEMP_OFFSET, DEFAULT_CELL_TEMP_OFFSET)
        title = self._data.get(CONF_LOCATION_NAME, "Solar Forecast")
        return self.async_create_entry(title=title, data=self._data)

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> SolarForecastOptionsFlow:
        return SolarForecastOptionsFlow(config_entry)


class SolarForecastOptionsFlow(config_entries.OptionsFlow):
    """Allow the user to change the solar sensor and parameters after setup."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._config_entry = config_entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.FlowResult:
        errors: dict[str, str] = {}
        energy_sensors = await _get_energy_sensors(self.hass)

        # Options override data – same merge as coordinator
        current = {**self._config_entry.data, **self._config_entry.options}

        if user_input is not None:
            has_tilt = user_input.get(CONF_TILT) is not None
            has_azimuth = user_input.get(CONF_AZIMUTH) is not None
            if has_tilt != has_azimuth:
                errors["base"] = "orientation_incomplete"
            else:
                # Keep advanced values set earlier (not part of this form)
                kept = {
                    key: current[key]
                    for key in (CONF_TEMP_COEFFICIENT, CONF_CELL_TEMP_OFFSET)
                    if key in self._config_entry.options
                }
                cleaned = {k: v for k, v in user_input.items() if v not in (None, "")}
                return self.async_create_entry(title="", data={**kept, **cleaned})

        current_sensor = current.get(CONF_SOLAR_SENSOR)
        default_sensor = (
            current_sensor
            if current_sensor in energy_sensors
            else next(iter(energy_sensors), current_sensor)
        )
        sensor_marker = (
            vol.Required(CONF_SOLAR_SENSOR, default=default_sensor)
            if default_sensor
            else vol.Required(CONF_SOLAR_SENSOR)
        )

        schema = vol.Schema(
            {
                sensor_marker: vol.In(energy_sensors),
                vol.Optional(CONF_TILT): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=0, max=90, step=1, unit_of_measurement="°",
                        mode=selector.NumberSelectorMode.BOX,
                    )
                ),
                vol.Optional(CONF_AZIMUTH): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=0, max=359, step=1, unit_of_measurement="°",
                        mode=selector.NumberSelectorMode.BOX,
                    )
                ),
                vol.Optional(CONF_LEARN_FROM): selector.DateSelector(),
            }
        )
        suggested = {
            key: current[key]
            for key in (CONF_TILT, CONF_AZIMUTH, CONF_LEARN_FROM)
            if current.get(key) not in (None, "")
        }
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            errors=errors,
        )
