"""Provide info to system health."""

from __future__ import annotations

from collections.abc import Awaitable

from homeassistant.components import system_health
from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN
from .coordinator import OCEAConfigEntry
from .ocea.const import API_BASE

SystemHealthValue = int | bool | dict[str, str] | Awaitable[str | dict[str, str]]


@callback
def async_register(
    hass: HomeAssistant, register: system_health.SystemHealthRegistration
) -> None:
    """Register system health callbacks."""
    register.async_register_info(system_health_info)


async def system_health_info(hass: HomeAssistant) -> dict[str, SystemHealthValue]:
    """Get info for the info page."""
    info: dict[str, SystemHealthValue] = {
        "can_reach_server": system_health.async_check_can_reach_url(hass, API_BASE),
    }

    entries: list[OCEAConfigEntry] = hass.config_entries.async_loaded_entries(DOMAIN)
    dwellings = [
        dwelling
        for entry in entries
        for dwelling in entry.runtime_data.dwellings.values()
    ]
    if dwellings:
        info["last_update_success"] = all(
            dwelling.coordinator.last_update_success for dwelling in dwellings
        )
        info["dwelling_count"] = len(dwellings)
        info["dwelling_status"] = {
            f"Dwelling {index}": (
                "available" if dwelling.coordinator.last_update_success else "unavailable"
            )
            for index, dwelling in enumerate(dwellings, 1)
        }

        data_dwellings = [
            dwelling for dwelling in dwellings if dwelling.coordinator.data is not None
        ]
        if data_dwellings:
            meter_count = sum(
                len(dwelling.coordinator.data.meters) for dwelling in data_dwellings
            )
            available_readings = sum(
                reading.value is not None
                for dwelling in data_dwellings
                if dwelling.coordinator.last_update_success
                for reading in dwelling.coordinator.data.meters.values()
            )
            info["meter_count"] = meter_count
            info["meter_readings_available"] = available_readings
            info["meter_readings_unavailable"] = meter_count - available_readings

    return info
