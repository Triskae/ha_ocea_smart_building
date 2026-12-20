"""Diagnostics support for OCEA Smart Building."""

from __future__ import annotations

from typing import TypedDict

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant

from .const import CONF_LOCAL_ID, PDS_FLUID_METADATA
from .coordinator import OCEAConfigEntry, OCEADataUpdateCoordinator

# Meter identifiers and location details can identify a dwelling.
TO_REDACT = {
    CONF_EMAIL,
    CONF_PASSWORD,
    CONF_LOCAL_ID,
    "pds_id",
    "serial_number",
    "location",
}


class MeterDiagnostics(TypedDict):
    """Meter metadata included in diagnostics."""

    pds_id: str
    fluid: str
    location: str | None
    reading_type: str | None
    fce: float | None
    serial_number: str | None
    installation_date: str | None
    correction_factor: float | None


class ReadingDiagnostics(TypedDict):
    """Consumption reading included in diagnostics."""

    meter: MeterDiagnostics
    value: float | None
    latest_date: str | None
    unit: str | None
    estimated_leak: float | None
    consent: bool | None
    response_type: str | None


class CoordinatorDiagnostics(TypedDict):
    """Coordinator data included in diagnostics."""

    last_update_success: bool
    last_error_type: str | None
    data: CoordinatorDataDiagnostics | None


class CoordinatorDataDiagnostics(TypedDict):
    """Data from one dwelling coordinator."""

    totals: dict[str, float]
    meters: list[ReadingDiagnostics]


class AccountDiagnostics(TypedDict):
    """Shared account resources included in diagnostics."""

    authenticated: bool
    session_closed: bool


class DwellingDiagnostics(TypedDict):
    """Diagnostics for one configured dwelling."""

    subentry_data: dict[str, object]
    coordinator: CoordinatorDiagnostics
    history: dict[str, bool | int]


class EntryDiagnostics(TypedDict):
    """Diagnostics payload for the account and its dwellings."""

    entry_data: dict[str, object]
    account: AccountDiagnostics
    dwellings: list[DwellingDiagnostics]


def _coordinator_data_diagnostics(
    coordinator: OCEADataUpdateCoordinator,
) -> CoordinatorDataDiagnostics | None:
    """Return sanitized-shape data for one dwelling coordinator."""
    data = coordinator.data
    if data is None:
        return None

    allowed_totals = {
        metadata.dashboard_sensor_key for metadata in PDS_FLUID_METADATA.values()
    }
    return {
        "totals": {
            key: float(value)
            for key, value in data.totals.items()
            if key in allowed_totals
        },
        "meters": [
            {
                "meter": {
                    "pds_id": reading.meter.pds.id,
                    "fluid": reading.meter.pds.fluid,
                    "location": reading.meter.pds.location,
                    "reading_type": reading.meter.pds.reading_type,
                    "fce": reading.meter.pds.fce,
                    "serial_number": (
                        reading.meter.device.serial_number if reading.meter.device else None
                    ),
                    "installation_date": (
                        reading.meter.device.installation_date if reading.meter.device else None
                    ),
                    "correction_factor": (
                        reading.meter.device.correction_factor if reading.meter.device else None
                    ),
                },
                "value": float(reading.value) if reading.value is not None else None,
                "latest_date": (
                    reading.latest_date.isoformat()
                    if reading.latest_date is not None
                    else None
                ),
                "unit": reading.unit,
                "estimated_leak": (
                    float(reading.estimated_leak)
                    if reading.estimated_leak is not None
                    else None
                ),
                "consent": reading.consent,
                "response_type": reading.response_type,
            }
            for reading in data.meters.values()
        ],
    }


def _coordinator_diagnostics(
    coordinator: OCEADataUpdateCoordinator,
) -> CoordinatorDiagnostics:
    """Return status and data for one dwelling coordinator."""
    exception = coordinator.last_exception
    return {
        "last_update_success": coordinator.last_update_success,
        "last_error_type": (
            type(exception).__name__
            if exception is not None and not coordinator.last_update_success
            else None
        ),
        "data": _coordinator_data_diagnostics(coordinator),
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: OCEAConfigEntry
) -> dict[str, object]:
    """Return account diagnostics with independently scoped dwelling data."""
    runtime = entry.runtime_data
    return async_redact_data(
        EntryDiagnostics(
            entry_data={
                key: entry.data[key]
                for key in (CONF_EMAIL, CONF_PASSWORD)
                if key in entry.data
            },
            account={
                "authenticated": runtime.client.is_authenticated,
                "session_closed": runtime.session.closed,
            },
            dwellings=[
                {
                    "subentry_data": {
                        CONF_LOCAL_ID: entry.subentries[dwelling.subentry_id].data[
                            CONF_LOCAL_ID
                        ]
                    },
                    "coordinator": _coordinator_diagnostics(dwelling.coordinator),
                    "history": dwelling.history.diagnostics,
                }
                for dwelling in runtime.dwellings.values()
            ],
        ),
        TO_REDACT,
    )
