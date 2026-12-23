"""Tests for the OCEA Smart Building diagnostics platform."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal
from types import MappingProxyType
from unittest.mock import Mock

import pytest
from homeassistant.components.diagnostics import REDACTED
from homeassistant.config_entries import ConfigSubentry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ocea_smart_building.const import (
    CONF_LOCAL_ID,
    DOMAIN,
    PDS_FLUID_METADATA,
    SUBENTRY_TYPE_DWELLING,
)
from custom_components.ocea_smart_building.coordinator import (
    OCEAAccountRuntime,
    OCEAData,
    OCEADataUpdateCoordinator,
    OCEADwellingRuntime,
    OCEAMeterReading,
)
from custom_components.ocea_smart_building.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.ocea_smart_building.history import OCEAHistoryManager
from custom_components.ocea_smart_building.ocea import OCEAApiClient, OCEAMeter

EMAIL = "resident@example.com"
PASSWORD = "stored-secret"


def _add_subentry(
    hass: HomeAssistant, entry: MockConfigEntry, local_id: str, index: int
) -> ConfigSubentry:
    subentry = ConfigSubentry(
        data=MappingProxyType({CONF_LOCAL_ID: local_id}),
        subentry_type=SUBENTRY_TYPE_DWELLING,
        title=f"Logement {index}",
        unique_id=local_id,
    )
    assert hass.config_entries.async_add_subentry(entry, subentry)
    return subentry


def _coordinator_data(pds_id: str, fluid: str, value: str) -> OCEAData:
    meter = OCEAMeter.from_api(
        {
            "id": pds_id,
            "code": pds_id,
            "fluide": fluid,
            "emplacement": "Cuisine",
        },
        {
            "id": f"device-{pds_id}",
            "pdsId": pds_id,
            "datePose": "2024-01-01",
            "numeroSerie": f"serial-{pds_id}",
            "fc": 1.25,
        },
    )
    return OCEAData(
        totals={PDS_FLUID_METADATA[fluid].dashboard_sensor_key: Decimal(value)},
        meters={
            meter.pds.id: OCEAMeterReading(
                meter=meter,
                value=Decimal(value),
                latest_date=date(2026, 9, 15),
                unit="m3",
            )
        },
    )


def _runtime(
    dwellings: dict[str, OCEADwellingRuntime],
) -> OCEAAccountRuntime:
    session = Mock(closed=False)
    client = OCEAApiClient(
        EMAIL, PASSWORD, user_agent="test", session=session
    )
    return OCEAAccountRuntime(
        session=session, client=client, dwellings=dwellings, known_dwellings={}
    )


async def test_diagnostics_keep_dwelling_data_separate_and_redact_sensitive_data(
    hass: HomeAssistant,
) -> None:
    """Each dwelling has independent status and sensitive values are redacted."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_EMAIL: EMAIL,
            CONF_PASSWORD: PASSWORD,
            "future_token": "private-value",
        },
    )
    entry.add_to_hass(hass)
    first_subentry = _add_subentry(hass, entry, "local-first", 1)
    second_subentry = _add_subentry(hass, entry, "local-second", 2)

    first_client_data = _coordinator_data("pds-first", "EauFroide", "1.23")
    second_client_data = _coordinator_data("pds-second", "EauChaude", "4.56")
    first_coordinator = Mock(
        spec=OCEADataUpdateCoordinator,
        data=first_client_data,
        last_update_success=True,
        last_exception=None,
    )
    second_coordinator = Mock(
        spec=OCEADataUpdateCoordinator,
        data=second_client_data,
        last_update_success=False,
        last_exception=UpdateFailed("private error detail"),
    )
    runtime = _runtime({})
    first_history = OCEAHistoryManager(
        hass, runtime.client, first_coordinator, "local-first", "first"
    )
    second_history = OCEAHistoryManager(
        hass, runtime.client, second_coordinator, "local-second", "second"
    )
    second_history._set_global_retry(dt_util.utcnow())
    runtime.dwellings.update(
        {
            first_subentry.subentry_id: OCEADwellingRuntime(
                first_subentry.subentry_id,
                "local-first",
                first_coordinator,
                first_history,
            ),
            second_subentry.subentry_id: OCEADwellingRuntime(
                second_subentry.subentry_id,
                "local-second",
                second_coordinator,
                second_history,
            ),
        }
    )
    entry.runtime_data = runtime

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert diagnostics["entry_data"] == {
        CONF_EMAIL: REDACTED,
        CONF_PASSWORD: REDACTED,
    }
    assert diagnostics["account"] == {
        "authenticated": False,
        "session_closed": False,
    }
    assert diagnostics["dwellings"] == [
        {
            "subentry_data": {CONF_LOCAL_ID: REDACTED},
            "coordinator": {
                "last_update_success": True,
                "last_error_type": None,
                "data": {
                    "totals": {"eau_froide": 1.23},
                    "meters": [
                        {
                            "meter": {
                                "pds_id": REDACTED,
                                "fluid": "EauFroide",
                                "location": REDACTED,
                                "reading_type": None,
                                "fce": None,
                                "serial_number": REDACTED,
                                "installation_date": "2024-01-01",
                                "correction_factor": 1.25,
                            },
                            "value": 1.23,
                            "latest_date": "2026-09-15",
                            "unit": "m3",
                            "estimated_leak": None,
                            "consent": None,
                            "response_type": None,
                        }
                    ],
                },
            },
            "device_coordinator": {
                "last_update_success": False,
                "last_error_type": None,
                "meter_ids": REDACTED,
                "physical_device_ids": REDACTED,
                "pds_inventory_complete": False,
                "physical_device_inventory_complete": False,
            },
            "history": {
                "worker_running": False,
                "worker_stopped": False,
                "active_series_count": 0,
                "tracked_series_count": 0,
                "retrying_series_count": 0,
                "global_retry_count": 0,
            },
        },
        {
            "subentry_data": {CONF_LOCAL_ID: REDACTED},
            "coordinator": {
                "last_update_success": False,
                "last_error_type": "UpdateFailed",
                "data": {
                    "totals": {"eau_chaude": 4.56},
                    "meters": [
                        {
                            "meter": {
                                "pds_id": REDACTED,
                                "fluid": "EauChaude",
                                "location": REDACTED,
                                "reading_type": None,
                                "fce": None,
                                "serial_number": REDACTED,
                                "installation_date": "2024-01-01",
                                "correction_factor": 1.25,
                            },
                            "value": 4.56,
                            "latest_date": "2026-09-15",
                            "unit": "m3",
                            "estimated_leak": None,
                            "consent": None,
                            "response_type": None,
                        }
                    ],
                },
            },
            "device_coordinator": {
                "last_update_success": False,
                "last_error_type": None,
                "meter_ids": REDACTED,
                "physical_device_ids": REDACTED,
                "pds_inventory_complete": False,
                "physical_device_inventory_complete": False,
            },
            "history": {
                "worker_running": False,
                "worker_stopped": False,
                "active_series_count": 0,
                "tracked_series_count": 0,
                "retrying_series_count": 0,
                "global_retry_count": 1,
            },
        },
    ]
    assert runtime.client.is_authenticated is False
    assert runtime.session.mock_calls == []


async def test_diagnostics_with_no_physical_device(hass: HomeAssistant) -> None:
    """Keep device fields empty when a PDS has no confirmed physical device."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_EMAIL: EMAIL})
    entry.add_to_hass(hass)
    subentry = _add_subentry(hass, entry, "local-only", 1)
    runtime = _runtime({})
    data = _coordinator_data("pds", "EauFroide", "1")
    reading = data.meters["pds"]
    data.meters["pds"] = replace(reading, meter=replace(reading.meter, device=None))
    coordinator = Mock(
        spec=OCEADataUpdateCoordinator,
        data=data,
        last_update_success=True,
        last_exception=None,
    )
    history = OCEAHistoryManager(hass, runtime.client, coordinator, "local-only", "only")
    runtime.dwellings[subentry.subentry_id] = OCEADwellingRuntime(
        subentry.subentry_id, "local-only", coordinator, history
    )
    entry.runtime_data = runtime

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    meter = diagnostics["dwellings"][0]["coordinator"]["data"]["meters"][0]["meter"]
    assert meter["serial_number"] is None
    assert meter["installation_date"] is None
    assert meter["correction_factor"] is None


async def test_diagnostics_filter_totals_using_fluid_metadata(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Include new metadata keys and exclude totals not in the metadata."""
    monkeypatch.setitem(
        PDS_FLUID_METADATA,
        "NewFluid",
        replace(PDS_FLUID_METADATA["EauFroide"], dashboard_sensor_key="new_total"),
    )
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_EMAIL: EMAIL})
    entry.add_to_hass(hass)
    subentry = _add_subentry(hass, entry, "local-only", 1)
    runtime = _runtime({})
    coordinator = Mock(
        spec=OCEADataUpdateCoordinator,
        data=OCEAData(
            totals={"new_total": Decimal("12.34"), "unknown": Decimal(5)},
            meters={},
        ),
        last_update_success=True,
        last_exception=None,
    )
    history = OCEAHistoryManager(hass, runtime.client, coordinator, "local-only", "only")
    runtime.dwellings[subentry.subentry_id] = OCEADwellingRuntime(
        subentry.subentry_id, "local-only", coordinator, history
    )
    entry.runtime_data = runtime

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert diagnostics["dwellings"][0]["coordinator"]["data"]["totals"] == {
        "new_total": 12.34
    }


async def test_diagnostics_without_configured_dwellings(hass: HomeAssistant) -> None:
    """Account diagnostics are available before a dwelling is configured."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_EMAIL: EMAIL})
    entry.add_to_hass(hass)
    entry.runtime_data = _runtime({})

    assert await async_get_config_entry_diagnostics(hass, entry) == {
        "entry_data": {CONF_EMAIL: REDACTED},
        "account": {"authenticated": False, "session_closed": False},
        "dwellings": [],
    }


async def test_diagnostics_for_single_dwelling_without_coordinator_data(
    hass: HomeAssistant,
) -> None:
    """A single dwelling remains identifiable as its own diagnostic record."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_EMAIL: EMAIL})
    entry.add_to_hass(hass)
    subentry = _add_subentry(hass, entry, "local-only", 1)
    runtime = _runtime({})
    coordinator = Mock(
        spec=OCEADataUpdateCoordinator,
        data=None,
        last_update_success=True,
        last_exception=None,
    )
    history = OCEAHistoryManager(
        hass, runtime.client, coordinator, "local-only", "only"
    )
    runtime.dwellings[subentry.subentry_id] = OCEADwellingRuntime(
        subentry.subentry_id, "local-only", coordinator, history
    )
    entry.runtime_data = runtime

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert len(diagnostics["dwellings"]) == 1
    assert diagnostics["dwellings"][0]["subentry_data"] == {
        CONF_LOCAL_ID: REDACTED
    }
    assert diagnostics["dwellings"][0]["coordinator"]["data"] is None
