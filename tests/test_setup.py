"""Tests for integration setup lifecycle."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.config import device_registry as config_device_registry
from homeassistant.components.recorder import Recorder
from homeassistant.components.recorder.history import get_significant_states
from homeassistant.components.recorder.statistics import (
    StatisticMeanType,
    async_add_external_statistics,
    async_import_statistics,
    statistics_during_period,
)
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigEntryState,
    ConfigSubentry,
)
from homeassistant.const import (
    CONF_EMAIL,
    CONF_PASSWORD,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import translation
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from yarl import URL

from custom_components.ocea_smart_building import (
    PLATFORMS,
    _async_reconcile_history_caches,
    _async_update_listener,
    async_migrate_entry,
    async_remove_entry,
    async_setup_entry,
)
from custom_components.ocea_smart_building.const import (
    CONF_KNOWN_LOCAL_IDS,
    CONF_LOCAL_ID,
    DOMAIN,
    LEGACY_TRANSITION_KEY,
    SUBENTRY_TYPE_DWELLING,
)
from custom_components.ocea_smart_building.coordinator import (
    OCEAData,
    OCEADataUpdateCoordinator,
    OCEAMeterReading,
)
from custom_components.ocea_smart_building.device.coordinator import DeviceCoordinator
from custom_components.ocea_smart_building.entity import register_meter_devices
from custom_components.ocea_smart_building.history import (
    _history_id,
    _meter_statistic_id,
    history_storage_key,
    history_store,
)
from custom_components.ocea_smart_building.ocea import (
    OCEAAddress,
    OCEAApiClient,
    OCEAApiError,
    OCEAAuthError,
    OCEADataError,
    OCEADevice,
    OCEADwellingDetails,
    OCEAMeter,
)
from custom_components.ocea_smart_building.ocea.client import (
    OCEADeviceList,
    OCEAPdsList,
)
from custom_components.ocea_smart_building.ocea.models import (
    OCEAConsumptionSeries,
    OCEADashboardData,
    OCEADeviceData,
    OCEADwellingReference,
    OCEAOccupation,
    OCEAPdsData,
    OCEAResident,
)
from custom_components.ocea_smart_building.presentation import format_dwelling_title
from custom_components.ocea_smart_building.system_health import system_health_info
from tests.dwelling_helpers import dwelling_details


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_new_pds_are_discovered_without_reloading(
    hass: HomeAssistant,
) -> None:
    """Create PDS devices and entities independently for each dwelling."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        unique_id="resident-id",
        data={CONF_EMAIL: "resident@example.com", CONF_PASSWORD: "synthetic"},
        subentries_data=[
            {
                "data": {CONF_LOCAL_ID: local_id},
                "subentry_type": SUBENTRY_TYPE_DWELLING,
                "title": local_id,
                "unique_id": local_id,
            }
            for local_id in ("local-a", "local-b")
        ],
    )
    entry.add_to_hass(hass)
    points = {
        "local-a": [OCEAPdsData.from_api({"id": "a1", "code": "a1", "fluide": "EauFroide"})],
        "local-b": [],
    }
    devices = {
        "local-a": [OCEADeviceData.from_api({"id": "device-a1", "pdsId": "a1"})],
        "local-b": [],
    }
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = _resident_for(entry)
    client.get_dwelling_details.side_effect = dwelling_details
    client.get_pds.side_effect = lambda local_id: list(points[local_id])
    client.get_appareils.side_effect = lambda local_id: list(devices[local_id])
    client.get_consumptions.return_value = []
    client.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({
        "unite": "m3",
        "consommations": [{
            "date": "2024-01-01", "valeur": 0.1, "fuiteEstimee": 0.01,
            "type": "ConsommationEauResponse",
        }],
    })
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", return_value=client),
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
        patch.object(hass.config_entries, "async_schedule_reload") as reload_entry,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        runtimes = {item.local_id: item for item in entry.runtime_data.dwellings.values()}
        coordinator_a = runtimes["local-a"].coordinator
        coordinator_b = runtimes["local-b"].coordinator
        registry = dr.async_get(hass)
        entities = er.async_get(hass)
        points["local-a"].extend([
            OCEAPdsData.from_api({"id": "a2", "code": "code-a2", "fluide": "EauFroide"}),
            OCEAPdsData.from_api({"id": "a3", "code": "code-a3", "fluide": "EauFroide"}),
            OCEAPdsData.from_api({"id": "a4", "code": "code-a4", "fluide": "Cetc"}),
        ])
        devices["local-a"].extend([
            OCEADeviceData.from_api({"id": "device-a2", "pdsId": "code-a2", "datePose": "2023-01-01"}),
            OCEADeviceData.from_api({"id": "device-a4", "pdsId": "code-a4"}),
        ])
        points["local-b"].append(
            OCEAPdsData.from_api({"id": "b2", "code": "code-b2", "fluide": "EauFroide"})
        )
        await runtimes["local-a"].device_coordinator.async_refresh()
        await coordinator_a.async_refresh()
        await hass.async_block_till_done()
        pds2 = registry.async_get_device(identifiers={(DOMAIN, "pds_a2")})
        pds3 = registry.async_get_device(identifiers={(DOMAIN, "pds_a3")})
        pds4 = registry.async_get_device(identifiers={(DOMAIN, "pds_a4")})
        parent2 = registry.async_get_device(identifiers={(DOMAIN, "device_device-a2")})
        parent4 = registry.async_get_device(identifiers={(DOMAIN, "device_device-a4")})
        assert pds2 is not None and pds3 is not None and pds4 is not None
        assert parent2 is not None and parent4 is not None
        assert pds2.entry_type == dr.DeviceEntryType.SERVICE
        assert pds2.via_device_id == parent2.id
        assert pds3.via_device_id is None
        assert pds4.via_device_id == parent4.id
        assert not er.async_entries_for_device(entities, pds4.id)
        assert registry.async_get_device(identifiers={(DOMAIN, "pds_b2")}) is None
        binary_id = entities.async_get_entity_id("binary_sensor", DOMAIN, f"{DOMAIN}_local-a_a2_fuite_detectee")
        sensor_id = entities.async_get_entity_id("sensor", DOMAIN, f"{DOMAIN}_local-a_a2_fuite")
        assert binary_id is not None and sensor_id is not None
        assert entities.async_get(binary_id).device_id == pds2.id
        assert entities.async_get(sensor_id).device_id == pds2.id
        history_id = _history_id("local-a", coordinator_a.data.meters["a2"].meter)
        count = len(er.async_entries_for_config_entry(entities, entry.entry_id))

        devices["local-a"].append(OCEADeviceData.from_api({"id": "device-a3", "pdsId": "code-a3"}))
        devices["local-a"] = [
            device for device in devices["local-a"] if device.id != "device-a2"
        ]
        devices["local-a"].append(OCEADeviceData.from_api({
            "id": "replacement-a2", "pdsId": "code-a2", "datePose": "2024-01-01"
        }))
        await runtimes["local-a"].device_coordinator.async_refresh()
        await coordinator_a.async_refresh()
        await runtimes["local-a"].device_coordinator.async_refresh()
        await coordinator_a.async_refresh()
        await hass.async_block_till_done()
        parent3 = registry.async_get_device(identifiers={(DOMAIN, "device_device-a3")})
        replacement = registry.async_get_device(identifiers={(DOMAIN, "device_replacement-a2")})
        assert parent3 is not None and replacement is not None
        assert registry.async_get(pds3.id).via_device_id == parent3.id
        assert registry.async_get(pds2.id).via_device_id == replacement.id
        assert entities.async_get(binary_id).device_id == pds2.id
        assert entities.async_get(sensor_id).device_id == pds2.id
        assert _history_id("local-a", coordinator_a.data.meters["a2"].meter) == history_id
        assert len(er.async_entries_for_config_entry(entities, entry.entry_id)) == count

        points["local-a"] = [point for point in points["local-a"] if point.id != "a2"]
        devices["local-a"] = [device for device in devices["local-a"] if device.pds_code != "code-a2"]
        await runtimes["local-a"].device_coordinator.async_refresh()
        await coordinator_a.async_refresh()
        await hass.async_block_till_done()
        assert "a2" not in coordinator_a.data.meters
        assert registry.async_get(pds2.id) is None
        assert registry.async_get(replacement.id) is None
        await runtimes["local-b"].device_coordinator.async_refresh()
        await coordinator_b.async_refresh()
        await hass.async_block_till_done()
        assert registry.async_get_device(identifiers={(DOMAIN, "pds_b2")}) is not None
        reload_entry.assert_not_called()
        assert await hass.config_entries.async_unload(entry.entry_id)

        late = OCEAMeter.from_api({"id": "late", "code": "late", "fluide": "EauFroide"}, None)
        coordinator_a.async_set_updated_data(OCEAData(
            totals={}, meters={"late": OCEAMeterReading(meter=late, value=None, latest_date=None)}
        ))
        await hass.async_block_till_done()
        assert registry.async_get_device(identifiers={(DOMAIN, "pds_late")}) is None
        assert entities.async_get_entity_id(
            "binary_sensor", DOMAIN, f"{DOMAIN}_local-a_late_fuite_detectee"
        ) is None


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_removed_pds_is_rediscovered_without_affecting_other_dwellings(
    hass: HomeAssistant, real_recorder: Recorder,
) -> None:
    """Keep history and the physical parent while recreating stable entity identities."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        unique_id="resident-id",
        data={CONF_EMAIL: "resident@example.com", CONF_PASSWORD: "synthetic"},
        subentries_data=[
            {
                "data": {CONF_LOCAL_ID: local_id},
                "subentry_type": SUBENTRY_TYPE_DWELLING,
                "title": local_id,
                "unique_id": local_id,
            }
            for local_id in ("local-a", "local-b")
        ],
    )
    entry.add_to_hass(hass)
    points = {
        local_id: [OCEAPdsData.from_api({
            "id": local_id, "code": local_id, "fluide": "EauFroide"
        })]
        for local_id in ("local-a", "local-b")
    }
    api = AsyncMock(spec=OCEAApiClient)
    api.get_resident.return_value = _resident_for(entry)
    api.get_dwelling_details.side_effect = dwelling_details
    api.get_pds.side_effect = lambda local_id: list(points[local_id])
    api.get_appareils.side_effect = lambda local_id: [
        OCEADeviceData.from_api({"id": f"meter-{local_id}", "pdsId": local_id})
    ]
    api.get_consumptions.return_value = []
    api.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({
        "unite": "m3",
        "consommations": [{
            "date": "2024-01-01", "valeur": 0.1, "fuiteEstimee": 0.01,
            "type": "ConsommationEauResponse",
        }],
    })
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", return_value=api),
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinators = {
            runtime.local_id: runtime.coordinator
            for runtime in entry.runtime_data.dwellings.values()
        }
        device_coordinators = {
            runtime.local_id: runtime.device_coordinator
            for runtime in entry.runtime_data.dwellings.values()
        }
        registry = dr.async_get(hass)
        entities = er.async_get(hass)
        a = registry.async_get_device(identifiers={(DOMAIN, "pds_local-a")})
        b = registry.async_get_device(identifiers={(DOMAIN, "pds_local-b")})
        assert a is not None and b is not None
        a_entities = er.async_entries_for_device(entities, a.id)
        b_entities = er.async_entries_for_device(entities, b.id)
        assert len(a_entities) == len(b_entities) == 2
        identities = {item.unique_id for item in a_entities}
        parent = registry.async_get(a.via_device_id)
        assert parent is not None
        history_id = _history_id("local-a", coordinators["local-a"].data.meters["local-a"].meter)
        statistic_id = _meter_statistic_id(
            "local-a", coordinators["local-a"].data.meters["local-a"].meter
        )
        cache_data = {"generation": "test", "meters": {"preserved": {}}}
        await history_store(hass, history_storage_key("local-a")).async_save(cache_data)
        start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(hours=5)
        async_add_external_statistics(
            hass,
            {
                "has_sum": True,
                "mean_type": StatisticMeanType.NONE,
                "name": None,
                "source": DOMAIN,
                "statistic_id": statistic_id,
                "unit_class": "volume",
                "unit_of_measurement": "m³",
            },
            [{"start": start, "sum": 42.0}],
        )
        await real_recorder.async_block_till_done()
        points["local-a"] = []
        with patch.object(
            device_coordinators["local-a"], "async_cleanup_missing_pds", new_callable=AsyncMock
        ):
            await device_coordinators["local-a"].async_refresh()
            await device_coordinators["local-a"].async_refresh()
            await coordinators["local-a"].async_refresh()
            await hass.async_block_till_done()
        assert "local-a" not in coordinators["local-a"].data.meters
        assert registry.async_get(a.id) is not None
        assert registry.async_get(parent.id) is not None

        await device_coordinators["local-a"].async_refresh()
        await coordinators["local-a"].async_refresh()
        await hass.async_block_till_done()
        assert registry.async_get(a.id) is None
        assert all(entities.async_get(item.entity_id) is None for item in a_entities)
        assert registry.async_get(parent.id) is not None
        assert registry.async_get(b.id) is not None
        assert all(entities.async_get(item.entity_id) is not None for item in b_entities)
        assert await history_store(hass, history_storage_key("local-a")).async_load() == cache_data
        await real_recorder.async_block_till_done()
        stats = await real_recorder.async_add_executor_job(
            statistics_during_period, hass, start, None, {statistic_id}, "hour", None, {"sum"}
        )
        assert stats[statistic_id][0]["sum"] == 42
        await coordinators["local-a"].async_refresh()
        await hass.async_block_till_done()
        assert registry.async_get_device(identifiers={(DOMAIN, "pds_local-a")}) is None

        points["local-a"].append(OCEAPdsData.from_api({
            "id": "local-a", "code": "local-a", "fluide": "EauFroide"
        }))
        await device_coordinators["local-a"].async_refresh()
        await coordinators["local-a"].async_refresh()
        await hass.async_block_till_done()
        restored = registry.async_get_device(identifiers={(DOMAIN, "pds_local-a")})
        assert restored is not None
        assert {item.unique_id for item in er.async_entries_for_device(entities, restored.id)} == identities
        assert _history_id("local-a", coordinators["local-a"].data.meters["local-a"].meter) == history_id
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
@pytest.mark.parametrize("pds_problem", ["none", "api", "network", "auth", "invalid", "incomplete"])
async def test_empty_device_inventory_preserves_pds_entities_and_history(
    hass: HomeAssistant, real_recorder: Recorder, pds_problem: str,
) -> None:
    """Remove an absent physical meter without removing its PDS or statistics."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    api = AsyncMock(spec=OCEAApiClient)
    api.get_resident.return_value = _resident_for(entry)
    api.get_dwelling_details.side_effect = dwelling_details
    api.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "pds", "code": "code", "fluide": "EauFroide"})
    ]
    api.get_appareils.return_value = [
        OCEADeviceData.from_api({"id": "meter", "pdsId": "code"})
    ]
    api.get_consumptions.return_value = []
    api.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({
        "unite": "m3",
        "consommations": [{
            "date": "2024-01-01", "valeur": 0.1, "fuiteEstimee": 0.01,
            "type": "ConsommationEauResponse",
        }],
    })
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", return_value=api),
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        runtime = next(iter(entry.runtime_data.dwellings.values()))
        coordinator = runtime.coordinator
        registry = dr.async_get(hass)
        entities = er.async_get(hass)
        pds = registry.async_get_device(identifiers={(DOMAIN, "pds_pds")})
        parent = registry.async_get_device(identifiers={(DOMAIN, "device_meter")})
        assert pds is not None and parent is not None
        pds_entities = er.async_entries_for_device(entities, pds.id)
        assert len(pds_entities) == 2
        statistic_id = _meter_statistic_id(
            coordinator.local_id, coordinator.data.meters["pds"].meter
        )
        start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(hours=5)
        async_add_external_statistics(
            hass,
            {
                "has_sum": True,
                "mean_type": StatisticMeanType.NONE,
                "name": None,
                "source": DOMAIN,
                "statistic_id": statistic_id,
                "unit_class": "volume",
                "unit_of_measurement": "m³",
            },
            [{"start": start, "sum": 42.0}],
        )
        await real_recorder.async_block_till_done()

        api.get_appareils.return_value = []
        if pds_problem == "api":
            api.get_pds.side_effect = OCEAApiError("unavailable", status=503)
        elif pds_problem == "network":
            api.get_pds.side_effect = TimeoutError()
        elif pds_problem == "auth":
            api.get_pds.side_effect = OCEAAuthError("invalid")
        elif pds_problem == "invalid":
            api.get_pds.side_effect = OCEADataError("invalid")
        elif pds_problem == "incomplete":
            incomplete = OCEAPdsList()
            incomplete.record_invalid(None)
            api.get_pds.return_value = incomplete
        await runtime.device_coordinator.async_refresh()
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert registry.async_get(parent.id) is None
        assert registry.async_get(pds.id).via_device_id is None
        assert coordinator.data.meters["pds"].meter.device is None
        assert all(entities.async_get(item.entity_id) is not None for item in pds_entities)
        assert _meter_statistic_id(
            coordinator.local_id, coordinator.data.meters["pds"].meter
        ) == statistic_id
        await real_recorder.async_block_till_done()
        stats = await real_recorder.async_add_executor_job(
            statistics_during_period, hass, start, None, {statistic_id}, "hour", None, {"sum"}
        )
        assert stats[statistic_id][0]["sum"] == 42
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("device_problem", ["api", "network", "auth", "invalid", "incomplete", "empty"])
@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_empty_pds_inventory_cleans_only_confirmed_missing_devices(
    hass: HomeAssistant, device_problem: str,
) -> None:
    """A complete PDS inventory is authoritative even when devices fail."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    api = AsyncMock(spec=OCEAApiClient)
    api.get_resident.return_value = _resident_for(entry)
    api.get_dwelling_details.side_effect = dwelling_details
    api.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "pds", "code": "code", "fluide": "EauFroide"})
    ]
    api.get_appareils.return_value = [
        OCEADeviceData.from_api({"id": "meter", "pdsId": "code"})
    ]
    api.get_consumptions.return_value = []
    api.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({})
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", return_value=api),
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        runtime = next(iter(entry.runtime_data.dwellings.values()))
        coordinator = runtime.coordinator
        registry = dr.async_get(hass)
        pds = registry.async_get_device(identifiers={(DOMAIN, "pds_pds")})
        parent = registry.async_get_device(identifiers={(DOMAIN, "device_meter")})
        assert pds is not None and parent is not None
        api.get_pds.return_value = []
        if device_problem == "api":
            api.get_appareils.side_effect = OCEAApiError("unavailable", status=503)
        elif device_problem == "network":
            api.get_appareils.side_effect = TimeoutError()
        elif device_problem == "auth":
            api.get_appareils.side_effect = OCEAAuthError("invalid")
        elif device_problem == "invalid":
            api.get_appareils.side_effect = OCEADataError("invalid")
        elif device_problem == "incomplete":
            incomplete = OCEADeviceList()
            incomplete.record_invalid(None)
            api.get_appareils.return_value = incomplete
        else:
            api.get_appareils.return_value = []
        await runtime.device_coordinator.async_refresh()
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert registry.async_get(pds.id) is None
        assert (registry.async_get(parent.id) is None) is (device_problem == "empty")
        assert not coordinator.data.meters
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("old_present", [False, True])
@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_device_inventory_is_published_when_pds_fails(
    hass: HomeAssistant, old_present: bool,
) -> None:
    """Register valid physical devices without inventing an uncertain PDS association."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    api = AsyncMock(spec=OCEAApiClient)
    api.get_resident.return_value = _resident_for(entry)
    api.get_dwelling_details.side_effect = dwelling_details
    api.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "pds", "code": "code", "fluide": "EauFroide"})
    ]
    old = OCEADeviceData.from_api({"id": "old", "pdsId": "code", "datePose": "2023-01-01"})
    new = OCEADeviceData.from_api({"id": "new", "pdsId": "code", "datePose": "2024-01-01"})
    api.get_appareils.return_value = [old]
    api.get_consumptions.return_value = []
    api.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({})
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", return_value=api),
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        runtime = next(iter(entry.runtime_data.dwellings.values()))
        coordinator = runtime.coordinator
        registry = dr.async_get(hass)
        pds = registry.async_get_device(identifiers={(DOMAIN, "pds_pds")})
        parent = registry.async_get_device(identifiers={(DOMAIN, "device_old")})
        assert pds is not None and parent is not None
        api.get_pds.side_effect = TimeoutError()
        api.get_appareils.return_value = [old, new] if old_present else [new]
        await runtime.device_coordinator.async_refresh()
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert registry.async_get_device(identifiers={(DOMAIN, "device_new")}) is not None
        assert registry.async_get(pds.id).via_device_id == (parent.id if old_present else None)
        assert (registry.async_get(parent.id) is not None) is old_present
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("auth", [False, True])
@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_both_inventories_fail_without_removing_devices(
    hass: HomeAssistant, auth: bool,
) -> None:
    """Two failed inventories cannot establish that either device disappeared."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    api = AsyncMock(spec=OCEAApiClient)
    api.get_resident.return_value = _resident_for(entry)
    api.get_dwelling_details.side_effect = dwelling_details
    api.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "pds", "code": "code", "fluide": "EauFroide"})
    ]
    api.get_appareils.return_value = [
        OCEADeviceData.from_api({"id": "meter", "pdsId": "code"})
    ]
    api.get_consumptions.return_value = []
    api.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({})
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", return_value=api),
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        runtime = next(iter(entry.runtime_data.dwellings.values()))
        coordinator = runtime.coordinator
        registry = dr.async_get(hass)
        pds = registry.async_get_device(identifiers={(DOMAIN, "pds_pds")})
        parent = registry.async_get_device(identifiers={(DOMAIN, "device_meter")})
        assert pds is not None and parent is not None
        api.get_pds.side_effect = TimeoutError()
        api.get_appareils.side_effect = OCEAAuthError("invalid") if auth else TimeoutError()
        await runtime.device_coordinator.async_refresh()
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert coordinator.last_update_success
        assert registry.async_get(pds.id).via_device_id == parent.id
        assert registry.async_get(parent.id) is not None
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
@pytest.mark.parametrize("case", ["current", "legacy", "foreign_entity", "foreign_child"])
async def test_missing_device_is_detached_after_restart_with_pds_error(
    hass: HomeAssistant, case: str,
) -> None:
    """A PDS registry entry must not keep an absent meter after a restart."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    api = AsyncMock(spec=OCEAApiClient)
    api.get_resident.return_value = _resident_for(entry)
    api.get_dwelling_details.side_effect = dwelling_details
    api.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "pds", "code": "code", "fluide": "EauFroide"})
    ]
    api.get_appareils.return_value = [
        OCEADeviceData.from_api({"id": "meter", "pdsId": "code"})
    ]
    api.get_consumptions.return_value = []
    api.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({})
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", return_value=api),
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        registry = dr.async_get(hass)
        pds = registry.async_get_device(identifiers={(DOMAIN, "pds_pds")})
        parent = registry.async_get_device(identifiers={(DOMAIN, "device_meter")})
        assert pds is not None and parent is not None
        if case == "foreign_entity":
            other = MockConfigEntry(domain="other")
            other.add_to_hass(hass)
            er.async_get(hass).async_get_or_create(
                "sensor", "other", "foreign", config_entry=other, device_id=pds.id,
                disabled_by=er.RegistryEntryDisabler.USER,
            )
        elif case == "foreign_child":
            registry.async_get_or_create(
                config_entry_id=entry.entry_id,
                config_subentry_id=next(iter(entry.subentries)),
                identifiers={("other", "child")},
                via_device=(DOMAIN, "device_meter"),
            )
        assert await hass.config_entries.async_unload(entry.entry_id)
        if case == "legacy":
            registry.async_update_device(
                pds.id, new_identifiers={(DOMAIN, "local_pds")}, entry_type=None
            )
        api.get_pds.side_effect = TimeoutError()
        api.get_appareils.return_value = []
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert (registry.async_get(pds.id).via_device_id is None) is (case != "foreign_entity")
        assert (registry.async_get(parent.id) is None) is (case in ("current", "legacy"))
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    "problem", ["api", "network", "auth", "invalid", "incomplete", "unknown", "ambiguous", "duplicate_code"]
)
@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_uncertain_pds_response_defers_cleanup_until_valid(
    hass: HomeAssistant, problem: str,
) -> None:
    """Never infer absence from an invalid, incomplete or ambiguous response."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    points = [
        OCEAPdsData.from_api({"id": pds_id, "code": pds_id, "fluide": "EauFroide"})
        for pds_id in ("a", "b")
    ]
    api = AsyncMock(spec=OCEAApiClient)
    api.get_resident.return_value = _resident_for(entry)
    api.get_dwelling_details.side_effect = dwelling_details
    api.get_pds.return_value = points
    api.get_appareils.return_value = []
    api.get_consumptions.return_value = []
    api.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({})
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", return_value=api),
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        runtime = next(iter(entry.runtime_data.dwellings.values()))
        coordinator = runtime.coordinator
        registry = dr.async_get(hass)
        devices = [
            registry.async_get_device(identifiers={(DOMAIN, f"pds_{pds_id}")})
            for pds_id in ("a", "b")
        ]
        assert all(device is not None for device in devices)
        if problem == "api":
            api.get_pds.side_effect = OCEAApiError("unavailable", status=503)
        elif problem == "network":
            api.get_pds.side_effect = TimeoutError()
        elif problem == "auth":
            api.get_pds.side_effect = OCEAAuthError("invalid")
        elif problem == "invalid":
            api.get_pds.side_effect = OCEADataError("invalid")
        elif problem in ("incomplete", "unknown"):
            incomplete = OCEAPdsList()
            incomplete.record_invalid({"id": "a", "code": "a"} if problem == "incomplete" else None)
            api.get_pds.return_value = incomplete
        elif problem == "ambiguous":
            api.get_pds.return_value = [
                points[0],
                OCEAPdsData.from_api({"id": "a", "code": "other", "fluide": "EauFroide"}),
            ]
        else:
            api.get_pds.return_value = [
                points[0],
                OCEAPdsData.from_api({"id": "new", "code": "a", "fluide": "EauFroide"}),
            ]
        await runtime.device_coordinator.async_refresh()
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert {"a", "b"} <= set(coordinator.data.meters)
        assert all(registry.async_get(device.id) is not None for device in devices)
        api.get_pds.side_effect = None
        api.get_pds.return_value = []
        await runtime.device_coordinator.async_refresh()
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert not coordinator.data.meters
        assert all(registry.async_get(device.id) is None for device in devices)
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_new_pds_reuses_code_without_retaining_absent_pds(
    hass: HomeAssistant,
) -> None:
    """A complete inventory supersedes an absent point even when its code is reused."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    api = AsyncMock(spec=OCEAApiClient)
    api.get_resident.return_value = _resident_for(entry)
    api.get_dwelling_details.side_effect = dwelling_details
    api.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "old", "code": "code", "fluide": "EauFroide"})
    ]
    api.get_appareils.return_value = [
        OCEADeviceData.from_api({"id": "meter", "pdsId": "code"})
    ]
    api.get_consumptions.return_value = []
    api.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({})
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", return_value=api),
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        runtime = next(iter(entry.runtime_data.dwellings.values()))
        coordinator = runtime.coordinator
        registry = dr.async_get(hass)
        old = registry.async_get_device(identifiers={(DOMAIN, "pds_old")})
        parent = registry.async_get_device(identifiers={(DOMAIN, "device_meter")})
        assert old is not None and parent is not None
        api.get_pds.return_value = [
            OCEAPdsData.from_api({"id": "new", "code": "code", "fluide": "EauFroide"})
        ]
        await runtime.device_coordinator.async_refresh()
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        new = registry.async_get_device(identifiers={(DOMAIN, "pds_new")})
        assert registry.async_get(old.id) is None
        assert registry.async_get(parent.id) is not None
        assert new is not None and new.via_device_id == parent.id
        assert set(coordinator.data.meters) == {"new"}
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
@pytest.mark.parametrize(("local_id", "legacy"), [("local", False), ("local", True), ("device", False)])
async def test_missing_pds_cleanup_after_restart(
    hass: HomeAssistant, local_id: str, legacy: bool,
) -> None:
    """A complete empty list removes a previously registered PDS after restart."""
    entry = _account_entry(local_id=local_id)
    entry.add_to_hass(hass)
    api = AsyncMock(spec=OCEAApiClient)
    api.get_resident.return_value = _resident_for(entry)
    api.get_dwelling_details.side_effect = dwelling_details
    api.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "pds", "code": "code", "fluide": "EauFroide"})
    ]
    api.get_appareils.return_value = [OCEADeviceData.from_api({"id": "meter", "pdsId": "code"})]
    api.get_consumptions.return_value = []
    api.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({})
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", return_value=api),
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        registry = dr.async_get(hass)
        pds = registry.async_get_device(identifiers={(DOMAIN, "pds_pds")})
        parent = registry.async_get_device(identifiers={(DOMAIN, "device_meter")})
        assert pds is not None and parent is not None
        assert await hass.config_entries.async_unload(entry.entry_id)
        if legacy:
            registry.async_update_device(
                pds.id, new_identifiers={(DOMAIN, f"{local_id}_pds")}, entry_type=None
            )
        api.get_pds.return_value = []
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert registry.async_get(pds.id) is None
        assert registry.async_get(parent.id) is not None
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_service_identity_is_not_mistaken_for_legacy_identity(hass: HomeAssistant) -> None:
    """A dwelling prefix overlapping a PDS identity must not delete an active PDS."""
    entry = _account_entry(local_id="pds_foo")
    entry.add_to_hass(hass)
    api = AsyncMock(spec=OCEAApiClient)
    api.get_resident.return_value = _resident_for(entry)
    api.get_dwelling_details.side_effect = dwelling_details
    api.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "foo_bar", "code": "code", "fluide": "EauFroide"})
    ]
    api.get_appareils.return_value = []
    api.get_consumptions.return_value = []
    api.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({})
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", return_value=api),
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        runtime = next(iter(entry.runtime_data.dwellings.values()))
        coordinator = runtime.coordinator
        registry = dr.async_get(hass)
        pds = registry.async_get_device(identifiers={(DOMAIN, "pds_foo_bar")})
        assert pds is not None
        await runtime.device_coordinator.async_refresh()
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert registry.async_get(pds.id) is not None
        assert "foo_bar" in coordinator.data.meters
        api.get_pds.return_value = []
        await runtime.device_coordinator.async_refresh()
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert registry.async_get(pds.id) is None
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_missing_pds_with_foreign_entity_is_retained(
    hass: HomeAssistant,
) -> None:
    """Do not delete another integration's entity while removing a PDS."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    other = MockConfigEntry(domain="other")
    other.add_to_hass(hass)
    api = AsyncMock(spec=OCEAApiClient)
    api.get_resident.return_value = _resident_for(entry)
    api.get_dwelling_details.side_effect = dwelling_details
    api.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "pds", "code": "code", "fluide": "EauFroide"})
    ]
    api.get_appareils.return_value = []
    api.get_consumptions.return_value = []
    api.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({})
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", return_value=api),
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        runtime = next(iter(entry.runtime_data.dwellings.values()))
        coordinator = runtime.coordinator
        registry = dr.async_get(hass)
        entities = er.async_get(hass)
        pds = registry.async_get_device(identifiers={(DOMAIN, "pds_pds")})
        assert pds is not None
        foreign = entities.async_get_or_create(
            "sensor", "other", "foreign", config_entry=other, device_id=pds.id,
            disabled_by=er.RegistryEntryDisabler.USER,
        )
        api.get_pds.return_value = []
        await runtime.device_coordinator.async_refresh()
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert registry.async_get(pds.id) is not None
        assert entities.async_get(foreign.entity_id) is not None
        assert "pds" not in coordinator.data.meters
        entities.async_remove(foreign.entity_id)
        await runtime.device_coordinator.async_refresh()
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert registry.async_get(pds.id) is None
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_newer_pds_refresh_cancels_pending_cleanup(hass: HomeAssistant) -> None:
    """A queued removal must recheck the newest response under the update lock."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    api = AsyncMock(spec=OCEAApiClient)
    api.get_resident.return_value = _resident_for(entry)
    api.get_dwelling_details.side_effect = dwelling_details
    point = OCEAPdsData.from_api({"id": "pds", "code": "code", "fluide": "EauFroide"})
    api.get_pds.return_value = [point]
    api.get_appareils.return_value = []
    api.get_consumptions.return_value = []
    api.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({})
    started = asyncio.Event()
    release = asyncio.Event()

    async def delayed_pds(_local_id: str) -> list[OCEAPdsData]:
        started.set()
        await release.wait()
        return [point]

    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", return_value=api),
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        dwelling = next(iter(entry.runtime_data.dwellings.values()))
        coordinator = dwelling.coordinator
        registry = dr.async_get(hass)
        pds = registry.async_get_device(identifiers={(DOMAIN, "pds_pds")})
        assert pds is not None
        api.get_pds.return_value = []
        with patch.object(dwelling.device_coordinator, "async_cleanup_missing_pds", new_callable=AsyncMock):
            await dwelling.device_coordinator.async_refresh()
            await coordinator.async_refresh()
            await hass.async_block_till_done()
        api.get_pds.side_effect = delayed_pds
        device_refresh = hass.async_create_task(dwelling.device_coordinator.async_refresh())
        await started.wait()
        cleanup = hass.async_create_task(
            dwelling.device_coordinator.async_cleanup_missing_pds(dwelling.subentry_id)
        )
        release.set()
        await device_refresh
        refresh = hass.async_create_task(coordinator.async_refresh())
        await refresh
        await cleanup
        await hass.async_block_till_done()
        assert registry.async_get(pds.id) is not None
        assert "pds" in coordinator.data.meters
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_pending_pds_cleanup_during_unload_is_cancelled(hass: HomeAssistant) -> None:
    """A queued removal does not mutate the registry while the entry unloads."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    api = AsyncMock(spec=OCEAApiClient)
    api.get_resident.return_value = _resident_for(entry)
    api.get_dwelling_details.side_effect = dwelling_details
    api.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "pds", "code": "code", "fluide": "EauFroide"})
    ]
    api.get_appareils.return_value = []
    api.get_consumptions.return_value = []
    api.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({})
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", return_value=api),
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        dwelling = next(iter(entry.runtime_data.dwellings.values()))
        coordinator = dwelling.coordinator
        registry = dr.async_get(hass)
        pds = registry.async_get_device(identifiers={(DOMAIN, "pds_pds")})
        assert pds is not None
        api.get_pds.return_value = []
        with patch.object(dwelling.device_coordinator, "async_cleanup_missing_pds", new_callable=AsyncMock):
            await dwelling.device_coordinator.async_refresh()
            await coordinator.async_refresh()
            await hass.async_block_till_done()
        async with dwelling.device_coordinator._update_lock:
            unload = hass.async_create_task(hass.config_entries.async_unload(entry.entry_id))
            async with asyncio.timeout(5):
                while entry.state is not ConfigEntryState.UNLOAD_IN_PROGRESS:
                    await asyncio.sleep(0)
            cleanup = hass.async_create_task(
                dwelling.device_coordinator.async_cleanup_missing_pds(dwelling.subentry_id)
            )
        assert await unload
        await cleanup
        assert registry.async_get(pds.id) is not None


@pytest.mark.parametrize(
    ("old_date", "new_date", "include_old"),
    [
        (None, "2024-01-01", True),
        ("2023-01-01", None, True),
        ("2023-01-01", "2023-01-01", True),
        ("2023-01-01", None, False),
        ("2023-01-01", "2022-01-01", False),
    ],
)
@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_user_cannot_remove_meter_with_ambiguous_dates(
    hass: HomeAssistant, hass_ws_client, old_date: str | None, new_date: str | None,
    include_old: bool,
) -> None:
    """Without ordered installation days an old meter association remains uncertain."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    api = AsyncMock(spec=OCEAApiClient)
    api.get_resident.return_value = _resident_for(entry)
    api.get_dwelling_details.side_effect = dwelling_details
    api.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "pds", "code": "code", "fluide": "EauFroide"})
    ]
    old = OCEADeviceData.from_api({"id": "old", "pdsId": "code", "datePose": old_date})
    new = OCEADeviceData.from_api({"id": "new", "pdsId": "code", "datePose": new_date})
    api.get_appareils.return_value = [old]
    api.get_consumptions.return_value = []
    api.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({})
    config_device_registry.async_setup(hass)
    ws = await hass_ws_client(hass)
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", return_value=api),
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        registry = dr.async_get(hass)
        old_device = registry.async_get_device(identifiers={(DOMAIN, "device_old")})
        pds = registry.async_get_device(identifiers={(DOMAIN, "pds_pds")})
        assert old_device is not None and pds is not None
        dwelling = next(iter(entry.runtime_data.dwellings.values()))
        coordinator = dwelling.coordinator
        api.get_appareils.return_value = [old, new] if include_old else [new]
        await dwelling.device_coordinator.async_refresh()
        await coordinator.async_refresh()
        assert registry.async_get(pds.id).via_device_id == old_device.id
        assert registry.async_get_device(identifiers={(DOMAIN, "device_new")}) is None
        await ws.send_json_auto_id({
            "type": "config/device_registry/remove_config_entry",
            "config_entry_id": entry.entry_id,
            "device_id": old_device.id,
        })
        assert not (await ws.receive_json())["success"]
        assert registry.async_get(old_device.id) is not None
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_restart_requires_evidence_before_replacing_registered_parent(
    hass: HomeAssistant,
) -> None:
    """A partial device list cannot replace the physical parent after restart."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    subentry_id = next(iter(entry.subentries))
    registry = dr.async_get(hass)
    old_parent = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        config_subentry_id=subentry_id,
        identifiers={(DOMAIN, "device_old")},
    )
    pds = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        config_subentry_id=subentry_id,
        identifiers={(DOMAIN, "pds_pds")},
        via_device=(DOMAIN, "device_old"),
    )
    api = AsyncMock(spec=OCEAApiClient)
    api.get_resident.return_value = _resident_for(entry)
    api.get_dwelling_details.side_effect = dwelling_details
    api.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "pds", "code": "code", "fluide": "EauFroide"})
    ]
    old = OCEADeviceData.from_api({"id": "old", "pdsId": "code", "datePose": "2023-01-01"})
    new = OCEADeviceData.from_api({"id": "new", "pdsId": "code", "datePose": "2024-01-01"})
    api.get_appareils.return_value = [new]
    api.get_consumptions.return_value = []
    api.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({})
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", return_value=api),
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        runtime = next(iter(entry.runtime_data.dwellings.values()))
        coordinator = runtime.coordinator
        assert registry.async_get(pds.id).via_device_id == old_parent.id
        assert registry.async_get_device(identifiers={(DOMAIN, "device_new")}) is None
        api.get_appareils.return_value = [old, new]
        await runtime.device_coordinator.async_refresh()
        await coordinator.async_refresh()
        new_parent = registry.async_get_device(identifiers={(DOMAIN, "device_new")})
        assert new_parent is not None
        assert registry.async_get(pds.id).via_device_id == new_parent.id
        assert registry.async_get(old_parent.id) is not None
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_refresh_finishing_during_unload_cannot_add_devices(
    hass: HomeAssistant, hass_ws_client,
) -> None:
    """A poll and queued removal cannot modify registries during unload."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    api = AsyncMock(spec=OCEAApiClient)
    api.get_resident.return_value = _resident_for(entry)
    api.get_dwelling_details.side_effect = dwelling_details
    api.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "missing", "code": "missing", "fluide": "EauFroide"})
    ]
    api.get_appareils.return_value = []
    api.get_consumptions.return_value = []
    api.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({})
    config_device_registry.async_setup(hass)
    ws = await hass_ws_client(hass)
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", return_value=api),
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        dwelling = next(iter(entry.runtime_data.dwellings.values()))
        coordinator = dwelling.coordinator
        registry = dr.async_get(hass)
        missing = registry.async_get_device(identifiers={(DOMAIN, "pds_missing")})
        assert missing is not None
        started = asyncio.Event()
        release = asyncio.Event()
        unloading = asyncio.Event()
        finish_unload = asyncio.Event()
        unload_platforms = hass.config_entries.async_unload_platforms

        async def get_pds(local_id: str) -> list[OCEAPdsData]:
            started.set()
            await release.wait()
            return [OCEAPdsData.from_api({
                "id": "late", "code": "late", "fluide": "EauFroide"
            })]

        async def wait_to_unload(*args) -> bool:
            unloading.set()
            await finish_unload.wait()
            return await unload_platforms(*args)

        api.get_pds.side_effect = get_pds
        refresh = hass.async_create_task(dwelling.device_coordinator.async_refresh())
        await started.wait()
        await ws.send_json_auto_id({
            "type": "config/device_registry/remove_config_entry",
            "config_entry_id": entry.entry_id,
            "device_id": missing.id,
        })
        removal = hass.async_create_task(ws.receive_json())
        with patch.object(
            hass.config_entries, "async_unload_platforms", side_effect=wait_to_unload
        ):
            unload = hass.async_create_task(hass.config_entries.async_unload(entry.entry_id))
            await unloading.wait()
            release.set()
            await refresh
            assert not (await removal)["success"]
            assert registry.async_get(missing.id) is not None
            assert registry.async_get_device(identifiers={(DOMAIN, "pds_late")}) is None
            assert er.async_get(hass).async_get_entity_id(
                "binary_sensor", DOMAIN, f"{DOMAIN}_{coordinator.local_id}_late_fuite_detectee"
            ) is None
            finish_unload.set()
            assert await unload


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_user_removes_obsolete_device(
    hass: HomeAssistant, hass_ws_client,
) -> None:
    """Keep the former physical meter until the user removes it through HA."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    api = AsyncMock(spec=OCEAApiClient)
    api.get_resident.return_value = _resident_for(entry)
    api.get_dwelling_details.side_effect = dwelling_details
    api.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "pds", "code": "code", "fluide": "EauFroide"})
    ]
    old = OCEADeviceData.from_api({"id": "old", "pdsId": "code", "datePose": "2023-01-01"})
    new = OCEADeviceData.from_api({"id": "new", "pdsId": "code", "datePose": "2024-01-01"})
    api.get_appareils.return_value = [old]
    api.get_consumptions.return_value = []
    api.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({
        "unite": "m3",
        "consommations": [{
            "date": "2024-01-01", "valeur": 0.1, "fuiteEstimee": 0.01,
            "type": "ConsommationEauResponse",
        }],
    })
    config_device_registry.async_setup(hass)
    ws = await hass_ws_client(hass)
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", return_value=api),
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        dwelling = next(iter(entry.runtime_data.dwellings.values()))
        coordinator = dwelling.coordinator
        registry = dr.async_get(hass)
        entities = er.async_get(hass)
        pds = registry.async_get_device(identifiers={(DOMAIN, "pds_pds")})
        old_device = registry.async_get_device(identifiers={(DOMAIN, "device_old")})
        assert pds is not None and old_device is not None
        original_entities = {
            item.unique_id: item.entity_id for item in er.async_entries_for_device(entities, pds.id)
        }
        assert len(original_entities) == 2
        history_id = _history_id(coordinator.local_id, coordinator.data.meters["pds"].meter)

        async def remove(device_id: str) -> dict:
            await ws.send_json_auto_id({
                "type": "config/device_registry/remove_config_entry",
                "config_entry_id": entry.entry_id,
                "device_id": device_id,
            })
            return await ws.receive_json()

        assert not (await remove(old_device.id))["success"]
        api.get_appareils.return_value = [old, new]
        await dwelling.device_coordinator.async_refresh()
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        new_device = registry.async_get_device(identifiers={(DOMAIN, "device_new")})
        assert new_device is not None
        assert registry.async_get(pds.id).via_device_id == new_device.id
        assert registry.async_get(old_device.id) is not None
        assert _history_id(coordinator.local_id, coordinator.data.meters["pds"].meter) == history_id
        assert not (await remove(new_device.id))["success"]

        incomplete = OCEADeviceList()
        incomplete.record_invalid(None)
        api.get_appareils.return_value = incomplete
        await dwelling.device_coordinator.async_refresh()
        await coordinator.async_refresh()
        assert not (await remove(old_device.id))["success"]
        assert registry.async_get(old_device.id) is not None
        api.get_appareils.return_value = [old, new]
        await dwelling.device_coordinator.async_refresh()
        await coordinator.async_refresh()
        child = registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            config_subentry_id=next(iter(entry.subentries)),
            identifiers={("foreign", "dependent")},
            via_device=(DOMAIN, "device_old"),
        )
        assert not (await remove(old_device.id))["success"]
        registry.async_remove_device(child.id)
        assert not (await remove(old_device.id))["success"]
        await hass.async_block_till_done()
        assert registry.async_get(old_device.id) is not None
        assert registry.async_get(pds.id).via_device_id == new_device.id
        for unique_id, entity_id in original_entities.items():
            assert entities.async_get(entity_id).unique_id == unique_id
            assert entities.async_get(entity_id).device_id == pds.id
        await dwelling.device_coordinator.async_refresh()
        await coordinator.async_refresh()
        assert registry.async_get_device(identifiers={(DOMAIN, "device_old")}) is not None
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
@pytest.mark.parametrize(
    "blocker",
    ["none", "child", "entity", "shared", "configured_shared", "incomplete", "pds_incomplete",
     "invalid_metadata", "ambiguous_dates", "unknown_dates", "conflicting_metadata",
     "other_refresh", "unload"],
)
async def test_automatic_obsolete_device_cleanup(
    hass: HomeAssistant, blocker: str,
) -> None:
    """Only remove a proven, absent meter when its registry dependencies permit it."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    subentry_id = next(iter(entry.subentries))
    api = AsyncMock(spec=OCEAApiClient)
    api.get_resident.return_value = _resident_for(entry)
    api.get_dwelling_details.side_effect = dwelling_details
    api.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "pds", "code": "code", "fluide": "EauFroide"})
    ]
    old = OCEADeviceData.from_api({"id": "old", "pdsId": "code", "datePose": "2023-01-01"})
    new = OCEADeviceData.from_api({"id": "new", "pdsId": "code", "datePose": "2024-01-01"})
    api.get_appareils.return_value = [old]
    api.get_consumptions.return_value = []
    api.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({"consommations": []})
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", return_value=api),
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        dwelling = next(iter(entry.runtime_data.dwellings.values()))
        coordinator = dwelling.coordinator
        registry = dr.async_get(hass)
        entities = er.async_get(hass)
        old_device = registry.async_get_device(identifiers={(DOMAIN, "device_old")})
        pds = registry.async_get_device(identifiers={(DOMAIN, "pds_pds")})
        assert old_device is not None and pds is not None
        original_entities = {e.entity_id for e in er.async_entries_for_device(entities, pds.id)}
        api.get_appareils.return_value = [old, new]
        await dwelling.device_coordinator.async_refresh()
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert registry.async_get(old_device.id) is not None
        new_device = registry.async_get_device(identifiers={(DOMAIN, "device_new")})
        assert new_device is not None
        assert registry.async_get(pds.id).via_device_id == new_device.id

        child = entity = other = other_lock = None
        if blocker in ("child", "unload"):
            child = registry.async_get_or_create(
                config_entry_id=entry.entry_id,
                config_subentry_id=subentry_id,
                identifiers={("foreign", "child")},
                via_device=(DOMAIN, "device_old"),
            )
        elif blocker == "entity":
            entity = entities.async_get_or_create(
                "sensor", DOMAIN, "old-meter-entity", config_entry=entry,
                device_id=old_device.id, disabled_by=er.RegistryEntryDisabler.USER,
            )
        elif blocker == "shared":
            other = MockConfigEntry(domain="other")
            other.add_to_hass(hass)
            registry.async_update_device(old_device.id, add_config_entry_id=other.entry_id)
        elif blocker == "other_refresh":
            other = MockConfigEntry(domain=DOMAIN, unique_id="other-resident")
            other.add_to_hass(hass)
            other_lock = asyncio.Lock()
            await other_lock.acquire()
            other.runtime_data = SimpleNamespace(dwellings={
                "other": SimpleNamespace(coordinator=SimpleNamespace(
                    local_id="other", _update_lock=other_lock, _meters={}
                ))
            })
        elif blocker == "configured_shared":
            other = _account_entry()
            other.add_to_hass(hass)

        if blocker == "incomplete":
            incomplete = OCEADeviceList()
            incomplete.append(new)
            incomplete.record_invalid(None)
            api.get_appareils.return_value = incomplete
        elif blocker == "invalid_metadata":
            invalid = OCEADeviceData.from_api({
                "id": "invalid", "pdsId": "other", "datePose": "2023-01-01",
                "fc": "invalid",
            })
            api.get_appareils.return_value = [new, invalid]
        elif blocker in ("ambiguous_dates", "unknown_dates"):
            api.get_appareils.return_value = [new, *(
                OCEADeviceData.from_api({
                    "id": device_id, "pdsId": "other",
                    "datePose": "2023-01-01" if blocker == "ambiguous_dates" else None,
                })
                for device_id in ("ambiguous-a", "ambiguous-b")
            )]
        elif blocker == "conflicting_metadata":
            api.get_appareils.return_value = [
                new,
                OCEADeviceData.from_api({"id": "duplicate", "pdsId": "other", "numeroSerie": "one"}),
                OCEADeviceData.from_api({"id": "duplicate", "pdsId": "other", "numeroSerie": "two"}),
            ]
        else:
            api.get_appareils.return_value = [new]
        if blocker == "pds_incomplete":
            points = OCEAPdsList()
            points.extend(api.get_pds.return_value)
            points.record_invalid(None)
            api.get_pds.return_value = points
        await dwelling.device_coordinator.async_refresh()
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert (registry.async_get(old_device.id) is None) is (
            blocker in ("none", "pds_incomplete")
        )

        if child is not None:
            registry.async_remove_device(child.id)
        if entity is not None:
            entities.async_remove(entity.entity_id)
        if other is not None and blocker == "shared":
            registry.async_update_device(old_device.id, remove_config_entry_id=other.entry_id)
        if other is not None and blocker == "configured_shared":
            assert hass.config_entries.async_remove_subentry(other, next(iter(other.subentries)))
        if other_lock is not None:
            other_lock.release()
        if blocker == "unload":
            async with dwelling.device_coordinator._update_lock:
                unload = hass.async_create_task(
                    hass.config_entries.async_unload(entry.entry_id)
                )
                async with asyncio.timeout(5):
                    while entry.state is not ConfigEntryState.UNLOAD_IN_PROGRESS:
                        await asyncio.sleep(0)
                cleanup = hass.async_create_task(
                    dwelling.device_coordinator.async_cleanup_missing_devices(subentry_id)
                )
            assert await unload
            await cleanup
            assert registry.async_get(old_device.id) is not None
            return
        if blocker != "none":
            api.get_appareils.return_value = [new]
            api.get_pds.return_value = [
                OCEAPdsData.from_api({"id": "pds", "code": "code", "fluide": "EauFroide"})
            ]
            await dwelling.device_coordinator.async_refresh()
            await coordinator.async_refresh()
            await hass.async_block_till_done()
            assert registry.async_get(old_device.id) is None
        assert registry.async_get(pds.id).via_device_id == new_device.id
        assert {e.entity_id for e in er.async_entries_for_device(entities, pds.id)} == original_entities
        await dwelling.device_coordinator.async_refresh()
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert registry.async_get_device(identifiers={(DOMAIN, "device_old")}) is None
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    ("language", "fluid", "serial_number", "physical_name", "pds_name", "key"),
    [
        ("fr", "EauFroide", "SERIAL", "Compteur d'eau froide n°SERIAL", "Point de service n°pds", "physical_cold_water"),
        ("fr", "EauChaude", "SERIAL", "Compteur d'eau chaude n°SERIAL", "Point de service n°pds", "physical_hot_water"),
        ("fr", "Cetc", None, "Compteur thermique chaud n°physical", "Point de service n°pds", "physical_heat"),
        ("fr", "Inconnu", "SERIAL", "Compteur n°SERIAL", "Point de service n°pds", "physical"),
        ("en", "EauFroide", "SERIAL", "Cold water meter SERIAL", "Service point pds", "physical_cold_water"),
        ("en", "EauChaude", None, "Hot water meter physical", "Service point pds", "physical_hot_water"),
        ("en", "Cetc", "SERIAL", "Thermal energy meter (heating) SERIAL", "Service point pds", "physical_heat"),
        ("en", "Inconnu", "SERIAL", "Meter SERIAL", "Service point pds", "physical"),
    ],
)
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_registered_device_names(
    hass: HomeAssistant, language: str, fluid: str, serial_number: str | None,
    physical_name: str, pds_name: str, key: str,
) -> None:
    """Translate PDS and physical names without duplicating registry entries."""
    hass.config.language = language
    entry = _account_entry()
    entry.add_to_hass(hass)
    subentry_id = next(iter(entry.subentries))
    local_id = entry.subentries[subentry_id].data[CONF_LOCAL_ID]
    await translation.async_get_translations(hass, language, "device", {DOMAIN})
    meter = OCEAMeter.from_api(
        {"id": "pds", "code": "code", "fluide": fluid},
        {"id": "physical", "pdsId": "code", "numeroSerie": serial_number},
    )
    assert meter.device is not None
    other_device = OCEADevice.from_api({"id": "other", "pdsId": "code"})
    registry = dr.async_get(hass)

    with patch.object(
        registry, "async_get_or_create", wraps=registry.async_get_or_create
    ) as register:
        register_meter_devices(
            hass, entry.entry_id, subentry_id, local_id, {"pds": meter},
            preserve_existing_parent=False,
            physical_devices={
                "physical": (meter.device, "code"),
                "other": (other_device, "code"),
            },
        )
    physical_call = next(
        call.kwargs for call in register.call_args_list
        if call.kwargs["identifiers"] == {(DOMAIN, "device_physical")}
    )
    pds_call = next(
        call.kwargs for call in register.call_args_list
        if call.kwargs["identifiers"] == {(DOMAIN, "pds_pds")}
    )
    assert physical_call["translation_key"] == key
    assert physical_call["translation_placeholders"] == {
        "device_identity": serial_number or "physical"
    }
    assert pds_call["translation_key"] == "pds"
    assert pds_call["translation_placeholders"] == {"pds_id": "pds"}

    pds = registry.async_get_device(identifiers={(DOMAIN, "pds_pds")})
    physical = registry.async_get_device(identifiers={(DOMAIN, "device_physical")})
    assert pds is not None and physical is not None
    assert pds.name == pds_name
    assert pds.model is None and pds.serial_number is None
    assert pds.entry_type is dr.DeviceEntryType.SERVICE
    assert pds.manufacturer == "OCEA Smart Building"
    assert pds.via_device_id == physical.id
    assert physical.name == physical_name
    other = registry.async_get_device(identifiers={(DOMAIN, "device_other")})
    assert other is not None
    assert other.name == physical_name.removesuffix(serial_number or "physical") + "other"
    assert sum(
        (DOMAIN, "device_physical") in device.identifiers
        for device in registry.devices.values()
    ) == 1


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_fluid_change_preserves_custom_device_names(hass: HomeAssistant) -> None:
    """Update translated names without replacing identities or user overrides."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    subentry_id = next(iter(entry.subentries))
    local_id = entry.subentries[subentry_id].data[CONF_LOCAL_ID]
    await translation.async_get_translations(hass, "en", "device", {DOMAIN})
    cold = OCEAMeter.from_api(
        {"id": "pds", "code": "code", "fluide": "EauFroide"},
        {
            "id": "physical", "pdsId": "code", "numeroSerie": "SERIAL",
        },
    )
    hot = replace(cold, pds=replace(cold.pds, fluid="EauChaude"))
    registry = dr.async_get(hass)
    register_meter_devices(
        hass, entry.entry_id, subentry_id, local_id, {"pds": cold},
        preserve_existing_parent=False,
    )
    physical = registry.async_get_device(identifiers={(DOMAIN, "device_physical")})
    pds = registry.async_get_device(identifiers={(DOMAIN, "pds_pds")})
    assert physical is not None and pds is not None
    assert physical.name == "Cold water meter SERIAL"
    registry.async_update_device(physical.id, name_by_user="Custom meter")
    registry.async_update_device(pds.id, name_by_user="Custom PDS")

    with patch.object(
        registry, "async_get_or_create", wraps=registry.async_get_or_create
    ) as register:
        register_meter_devices(
            hass, entry.entry_id, subentry_id, local_id, {"pds": hot},
            preserve_existing_parent=False,
        )
    physical_call = next(
        call.kwargs for call in register.call_args_list
        if call.kwargs["identifiers"] == {(DOMAIN, "device_physical")}
    )
    assert physical_call["translation_key"] == "physical_hot_water"
    assert physical_call["translation_placeholders"] == {"device_identity": "SERIAL"}

    updated_physical = registry.async_get(physical.id)
    updated_pds = registry.async_get(pds.id)
    assert updated_physical is not None and updated_pds is not None
    assert updated_physical.identifiers == {(DOMAIN, "device_physical")}
    assert updated_physical.name == "Hot water meter SERIAL"
    assert updated_physical.name_by_user == "Custom meter"
    assert updated_physical.serial_number == "SERIAL"
    assert updated_physical.manufacturer is None
    assert updated_physical.model is None
    assert updated_physical.sw_version is None
    assert updated_physical.hw_version is None
    assert updated_pds.identifiers == {(DOMAIN, "pds_pds")}
    assert updated_pds.name == "Service point pds"
    assert updated_pds.name_by_user == "Custom PDS"
    assert updated_pds.via_device_id == physical.id


@pytest.mark.parametrize("uncertainty", ["pds", "parent"])
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_uncertain_device_association_preserves_name(
    hass: HomeAssistant, uncertainty: str,
) -> None:
    """Keep the confirmed physical name until the association is reliable again."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    subentry_id = next(iter(entry.subentries))
    local_id = entry.subentries[subentry_id].data[CONF_LOCAL_ID]
    await translation.async_get_translations(hass, "en", "device", {DOMAIN})
    cold = OCEAMeter.from_api(
        {"id": "pds", "code": "code", "fluide": "EauFroide"},
        {"id": "physical", "pdsId": "code", "numeroSerie": "SERIAL"},
    )
    hot = OCEAMeter.from_api(
        {"id": "pds", "code": "code", "fluide": "EauChaude"},
        {"id": "physical", "pdsId": "code", "numeroSerie": "SERIAL"},
    )
    assert hot.device is not None
    registry = dr.async_get(hass)
    register_meter_devices(
        hass, entry.entry_id, subentry_id, local_id, {"pds": cold},
        preserve_existing_parent=False,
    )
    physical = registry.async_get_device(identifiers={(DOMAIN, "device_physical")})
    pds = registry.async_get_device(identifiers={(DOMAIN, "pds_pds")})
    assert physical is not None and pds is not None
    registry.async_update_device(physical.id, name_by_user="Custom meter")
    registry.async_update_device(pds.id, name_by_user="Custom PDS")

    with patch.object(
        registry, "async_get_or_create", wraps=registry.async_get_or_create
    ) as register:
        register_meter_devices(
            hass, entry.entry_id, subentry_id, local_id, {"pds": hot},
            preserve_existing_parent=uncertainty == "parent",
            uncertain_pds_ids={"pds"} if uncertainty == "pds" else set(),
            physical_devices={"physical": (hot.device, "code")},
        )
    physical_call = next(
        call.kwargs for call in register.call_args_list
        if call.kwargs["identifiers"] == {(DOMAIN, "device_physical")}
    )
    assert "translation_key" not in physical_call
    assert "translation_placeholders" not in physical_call
    assert registry.async_get(physical.id).name == "Cold water meter SERIAL"
    assert registry.async_get(physical.id).name_by_user == "Custom meter"
    assert registry.async_get(pds.id).name == "Service point pds"
    assert registry.async_get(pds.id).name_by_user == "Custom PDS"
    assert registry.async_get(pds.id).via_device_id == physical.id

    register_meter_devices(
        hass, entry.entry_id, subentry_id, local_id, {"pds": hot},
        preserve_existing_parent=False, physical_devices={"physical": (hot.device, "code")},
    )
    assert registry.async_get(physical.id).name == "Hot water meter SERIAL"
    assert registry.async_get(physical.id).name_by_user == "Custom meter"
    assert registry.async_get(pds.id).name == "Service point pds"
    assert registry.async_get(pds.id).name_by_user == "Custom PDS"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_unassociated_device_uses_generic_name(hass: HomeAssistant) -> None:
    """Name an unassociated physical device without inventing a fluid."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    subentry_id = next(iter(entry.subentries))
    local_id = entry.subentries[subentry_id].data[CONF_LOCAL_ID]
    await translation.async_get_translations(hass, "en", "device", {DOMAIN})
    meter = OCEAMeter.from_api(
        {"id": "pds", "code": "code", "fluide": "EauFroide"},
        {"id": "physical", "pdsId": "code"},
    )
    assert meter.device is not None
    register_meter_devices(
        hass, entry.entry_id, subentry_id, local_id, {},
        preserve_existing_parent=False, physical_devices={"physical": (meter.device, "code")},
    )
    physical = dr.async_get(hass).async_get_device(
        identifiers={(DOMAIN, "device_physical")}
    )
    assert physical is not None
    assert physical.name == "Meter physical"


@pytest.mark.parametrize("uncertainty", ["pds", "parent"])
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_new_uncertain_device_uses_generic_name(
    hass: HomeAssistant, uncertainty: str,
) -> None:
    """Do not infer a fluid-based name for a new uncertain association."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    subentry_id = next(iter(entry.subentries))
    local_id = entry.subentries[subentry_id].data[CONF_LOCAL_ID]
    await translation.async_get_translations(hass, "en", "device", {DOMAIN})
    meter = OCEAMeter.from_api(
        {"id": "pds", "code": "code", "fluide": "EauFroide"},
        {"id": "physical", "pdsId": "code", "numeroSerie": "SERIAL"},
    )
    assert meter.device is not None
    physical = meter.device
    if uncertainty == "parent":
        meter = OCEAMeter(pds=meter.pds)
    register_meter_devices(
        hass, entry.entry_id, subentry_id, local_id, {"pds": meter},
        preserve_existing_parent=uncertainty == "parent",
        uncertain_pds_ids={"pds"} if uncertainty == "pds" else set(),
        physical_devices={"physical": (physical, "code")},
    )
    registry = dr.async_get(hass)
    physical = registry.async_get_device(identifiers={(DOMAIN, "device_physical")})
    pds = registry.async_get_device(identifiers={(DOMAIN, "pds_pds")})
    assert physical is not None and pds is not None
    assert physical.name == "Meter SERIAL"
    assert pds.via_device_id is None


@pytest.mark.parametrize("existing", ["old", "new", "both"])
@pytest.mark.parametrize("serial_number", [None, "SERIAL"])
async def test_pds_registry_migration_preserves_existing_references(
    hass: HomeAssistant, existing: str, serial_number: str | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Migrate the published identity without deleting referenced duplicates."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    subentry_id = next(iter(entry.subentries))
    local_id = entry.subentries[subentry_id].data[CONF_LOCAL_ID]
    registry = dr.async_get(hass)
    entities = er.async_get(hass)
    old = new = None
    if existing in ("old", "both"):
        legacy_parent = registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            config_subentry_id=subentry_id,
            identifiers={("foreign", "parent")},
        )
        old = registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            config_subentry_id=subentry_id,
            identifiers={(DOMAIN, f"{local_id}_pds")},
            via_device=("foreign", "parent"),
            serial_number=serial_number,
        )
        registry.async_update_device(old.id, name_by_user="Custom PDS")
        entity = entities.async_get_or_create(
            "sensor", DOMAIN, "synthetic-legacy", config_entry=entry, device_id=old.id
        )
        child = registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            config_subentry_id=subentry_id,
            identifiers={("foreign", "child")},
            via_device=(DOMAIN, f"{local_id}_pds"),
        )
    if existing in ("new", "both"):
        new = registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            config_subentry_id=subentry_id,
            identifiers={(DOMAIN, "pds_pds")},
        )
    meter = OCEAMeter.from_api(
        {"id": "pds", "code": "code", "fluide": "EauFroide",
         "emplacement": "À côté de la porte du placard"},
        {"id": "physical", "pdsId": "code", "numeroSerie": "SERIAL"},
    )
    register_meter_devices(
        hass, entry.entry_id, subentry_id, local_id, {"pds": meter},
        preserve_existing_parent=False,
    )
    pds = registry.async_get_device(identifiers={(DOMAIN, "pds_pds")})
    physical = registry.async_get_device(identifiers={(DOMAIN, "device_physical")})
    assert pds is not None and physical is not None
    assert pds.via_device_id == physical.id
    assert pds.area_id is None
    assert pds.manufacturer == "OCEA Smart Building"
    assert pds.entry_type == dr.DeviceEntryType.SERVICE
    assert physical.manufacturer is None
    assert physical.serial_number == "SERIAL"
    assert physical.model is None
    assert physical.name
    if existing == "old":
        assert pds.id == old.id
        assert pds.serial_number is None
        assert pds.name_by_user == "Custom PDS"
    if existing == "new":
        assert pds.id == new.id
    if old is not None:
        assert entities.async_get(entity.entity_id).device_id == old.id
        assert registry.async_get(child.id).via_device_id == old.id
    if existing == "both":
        assert registry.async_get(old.id) is not None
        assert registry.async_get(old.id).serial_number == serial_number
        assert registry.async_get(old.id).via_device_id == legacy_parent.id
        assert pds.id == new.id
        assert "Cannot safely merge duplicate" in caplog.text


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_registry_sync_without_platform_listeners(hass: HomeAssistant) -> None:
    """The dwelling listener reparents a PDS even when no platform is loaded."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True) as client,
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
        patch.object(hass.config_entries, "async_forward_entry_setups"),
    ):
        api = client.return_value
        api.get_resident.return_value = _resident_for(entry)
        api.get_dwelling_details.side_effect = dwelling_details
        api.get_pds.return_value = [
            OCEAPdsData.from_api({"id": "pds", "code": "code", "fluide": "EauFroide"})
        ]
        api.get_appareils.return_value = [
            OCEADeviceData.from_api({
                "id": "old", "pdsId": "code", "numeroSerie": "SERIAL", "datePose": "2023-01-01"
            })
        ]
        api.get_consumptions.return_value = []
        api.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({})
        assert await hass.config_entries.async_setup(entry.entry_id)
        registry = dr.async_get(hass)
        pds = registry.async_get_device(identifiers={(DOMAIN, "pds_pds")})
        old = registry.async_get_device(identifiers={(DOMAIN, "device_old")})
        assert pds is not None and old is not None
        assert old.name == "Cold water meter SERIAL"
        assert pds.via_device_id == old.id
        api.get_appareils.return_value = [
            OCEADeviceData.from_api({"id": "new", "pdsId": "code", "datePose": "2024-01-01"}),
            OCEADeviceData.from_api({"id": "extra-device", "pdsId": "extra-code"}),
        ]
        api.get_pds.return_value.append(
            OCEAPdsData.from_api({"id": "extra", "code": "extra-code", "fluide": "Cetc"})
        )
        dwelling = next(iter(entry.runtime_data.dwellings.values()))
        coordinator = dwelling.coordinator
        await dwelling.device_coordinator.async_refresh()
        await coordinator.async_refresh()
        new = registry.async_get_device(identifiers={(DOMAIN, "device_new")})
        assert new is not None
        assert registry.async_get(pds.id).via_device_id == new.id
        extra = registry.async_get_device(identifiers={(DOMAIN, "pds_extra")})
        extra_parent = registry.async_get_device(identifiers={(DOMAIN, "device_extra-device")})
        assert extra is not None and extra_parent is not None
        assert extra.via_device_id == extra_parent.id
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("dependency", ["none", "entity", "child", "entry", "config_reference"])
@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_device_replacement_reparents_existing_pds_safely(
    hass: HomeAssistant, dependency: str,
) -> None:
    """Keep PDS entities and physical devices that may have external references."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True) as client,
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        api = client.return_value
        api.get_resident.return_value = _resident_for(entry)
        api.get_dwelling_details.side_effect = dwelling_details
        api.get_pds.return_value = [
            OCEAPdsData.from_api({"id": "pds-id", "code": "code-distinct", "fluide": "EauFroide"})
        ]
        old = OCEADeviceData.from_api({"id": "old", "pdsId": "code-distinct", "datePose": "2023-01-01"})
        new = OCEADeviceData.from_api({"id": "new", "pdsId": "code-distinct", "datePose": "2024-01-01"})
        api.get_appareils.return_value = [old]
        api.get_consumptions.return_value = []
        api.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({})
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        registry = dr.async_get(hass)
        entities = er.async_get(hass)
        pds = registry.async_get_device(identifiers={(DOMAIN, "pds_pds-id")})
        old_parent = registry.async_get_device(identifiers={(DOMAIN, "device_old")})
        assert pds is not None and old_parent is not None
        assert pds.via_device_id == old_parent.id
        before = {
            entity.unique_id: entity.entity_id
            for entity in er.async_entries_for_config_entry(entities, entry.entry_id)
        }
        subentry_id = next(iter(entry.subentries))
        if dependency == "entity":
            entities.async_get_or_create(
                "sensor", "foreign", "foreign", config_entry=entry, device_id=old_parent.id,
            )
        elif dependency == "child":
            registry.async_get_or_create(
                config_entry_id=entry.entry_id,
                config_subentry_id=subentry_id,
                identifiers={("foreign", "child")},
                via_device=(DOMAIN, "device_old"),
            )
        elif dependency == "entry":
            other = MockConfigEntry(domain="foreign")
            other.add_to_hass(hass)
            registry.async_update_device(old_parent.id, add_config_entry_id=other.entry_id)
        elif dependency == "config_reference":
            other = MockConfigEntry(domain="foreign", data={"device_id": old_parent.id})
            other.add_to_hass(hass)

        dwelling = next(iter(entry.runtime_data.dwellings.values()))
        coordinator = dwelling.coordinator
        api.get_appareils.side_effect = OCEAApiError("unavailable", status=503)
        await dwelling.device_coordinator.async_refresh()
        await coordinator.async_refresh()
        assert registry.async_get(pds.id).via_device_id == old_parent.id
        api.get_appareils.side_effect = None
        api.get_appareils.return_value = []
        await dwelling.device_coordinator.async_refresh()
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert registry.async_get(pds.id).via_device_id is None
        assert (registry.async_get(old_parent.id) is None) is (
            dependency in ("none", "config_reference")
        )
        if dependency == "none":
            api.get_appareils.return_value = [old]
            await dwelling.device_coordinator.async_refresh()
            await coordinator.async_refresh()
            await hass.async_block_till_done()
            old_parent = registry.async_get_device(identifiers={(DOMAIN, "device_old")})
            assert old_parent is not None
            assert registry.async_get(pds.id).via_device_id == old_parent.id
            future = OCEADeviceData.from_api(
                {"id": "future", "pdsId": "code-distinct", "datePose": "2999-01-01"}
            )
            api.get_appareils.return_value = [new, future]
            await dwelling.device_coordinator.async_refresh()
            await coordinator.async_refresh()
            assert registry.async_get(pds.id).via_device_id == old_parent.id
            assert registry.async_get_device(identifiers={(DOMAIN, "device_new")}) is None
            tied = OCEADeviceData.from_api(
                {"id": "tied", "pdsId": "code-distinct", "datePose": "2023-01-01T10:00:00Z"}
            )
            api.get_appareils.return_value = [old, tied]
            await dwelling.device_coordinator.async_refresh()
            await coordinator.async_refresh()
            assert registry.async_get(pds.id).via_device_id == old_parent.id
            assert registry.async_get(old_parent.id) is not None
            api.get_appareils.return_value = [old]
            await dwelling.device_coordinator.async_refresh()
            await coordinator.async_refresh()
            assert registry.async_get(pds.id).via_device_id == old_parent.id
        api.get_appareils.return_value = [old, new]
        await dwelling.device_coordinator.async_refresh()
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        new_parent = registry.async_get_device(identifiers={(DOMAIN, "device_new")})
        assert new_parent is not None
        assert registry.async_get(pds.id).via_device_id == new_parent.id
        assert registry.async_get(old_parent.id) is not None
        if dependency == "config_reference":
            assert other.data["device_id"] == old_parent.id
        for unique_id, entity_id in before.items():
            assert entities.async_get(entity_id).unique_id == unique_id
            assert entities.async_get(entity_id).device_id == pds.id
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    "response", ["failure", "ambiguous", "incomplete", "future", "duplicate_pds"]
)
@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_device_failure_on_restart_preserves_registered_parent(
    hass: HomeAssistant, response: str,
) -> None:
    """Uncertain device data on startup must not erase the parent retained by HA."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    subentry_id = next(iter(entry.subentries))
    registry = dr.async_get(hass)
    parent = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        config_subentry_id=subentry_id,
        identifiers={(DOMAIN, "device_old")},
    )
    pds = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        config_subentry_id=subentry_id,
        identifiers={(DOMAIN, "pds_pds-id")},
        via_device=(DOMAIN, "device_old"),
    )
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True) as client,
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        api = client.return_value
        api.get_resident.return_value = _resident_for(entry)
        api.get_dwelling_details.side_effect = dwelling_details
        api.get_pds.return_value = [
            OCEAPdsData.from_api({"id": "pds-id", "code": "code", "fluide": "EauFroide"})
        ]
        if response == "failure":
            api.get_appareils.side_effect = OCEAApiError("unavailable", status=503)
        elif response == "ambiguous":
            api.get_appareils.return_value = [
                OCEADeviceData.from_api({"id": "a", "pdsId": "code"}),
                OCEADeviceData.from_api({"id": "b", "pdsId": "code"}),
            ]
        elif response == "future":
            api.get_appareils.return_value = [
                OCEADeviceData.from_api({"id": "future", "pdsId": "code", "datePose": "2999-01-01"}),
            ]
        elif response == "duplicate_pds":
            api.get_pds.return_value.append(
                OCEAPdsData.from_api({"id": "other", "code": "code", "fluide": "EauFroide"})
            )
            api.get_appareils.return_value = []
        else:
            incomplete = OCEADeviceList()
            incomplete.record_invalid({"pdsId": "code"})
            api.get_appareils.return_value = incomplete
        api.get_consumptions.return_value = []
        api.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({})
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert registry.async_get(pds.id).via_device_id == parent.id
        dwelling = next(iter(entry.runtime_data.dwellings.values()))
        coordinator = dwelling.coordinator
        assert coordinator.last_update_success
        api.get_appareils.side_effect = None
        api.get_appareils.return_value = []
        if response == "duplicate_pds":
            assert await hass.config_entries.async_unload(entry.entry_id)
            return
        await dwelling.device_coordinator.async_refresh()
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert registry.async_get(pds.id).via_device_id is None
        assert registry.async_get(parent.id) is None
        assert await hass.config_entries.async_unload(entry.entry_id)


def _resident_for(entry: MockConfigEntry) -> OCEAResident:
    """Provide references for the configured synthetic dwellings."""
    return OCEAResident(
        name="",
        dwellings=tuple(
            OCEADwellingReference(local_id, ())
            for subentry in entry.subentries.values()
            if isinstance((local_id := subentry.data.get(CONF_LOCAL_ID)), str)
            and local_id.strip()
        ),
        id="resident-id",
    )


def _account_entry(
    *,
    local_id: str = "local",
    email: str = "resident@example.com",
    password: str = "secret",
) -> MockConfigEntry:
    """Build a parent entry with one dwelling subentry."""
    return MockConfigEntry(
        domain=DOMAIN,
        version=3,
        unique_id="resident-id",
        data={CONF_EMAIL: email, CONF_PASSWORD: password},
        subentries_data=[
            {
                "data": {CONF_LOCAL_ID: local_id},
                "subentry_type": SUBENTRY_TYPE_DWELLING,
                "title": "Logement 1",
                "unique_id": local_id,
            }
        ],
    )


@pytest.mark.parametrize(
    ("version", "extra_data"),
    [(3, {LEGACY_TRANSITION_KEY: "awaiting_restart"})],
)
@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_incompatible_entry_requires_replacement(
    hass: HomeAssistant, version: int, extra_data: dict[str, str]
) -> None:
    """Reject old entries without changing registries or attempting authentication."""
    data = {
        CONF_EMAIL: "resident@example.com",
        CONF_PASSWORD: "synthetic",
        CONF_LOCAL_ID: "local",
        **extra_data,
    }
    entry = MockConfigEntry(domain=DOMAIN, version=version, unique_id="old-id", data=data)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    entity = registry.async_get_or_create("sensor", DOMAIN, "old-sensor", config_entry=entry)
    issue_id = f"legacy_entry_{entry.entry_id}"
    with patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True) as client:
        assert not await hass.config_entries.async_setup(entry.entry_id)
        client.assert_not_called()
        assert entry.version == version
        assert dict(entry.data) == data
        assert registry.async_get(entity.entity_id) == entity
        issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
        assert issue is not None
        assert issue.translation_key == "legacy_entry"
        assert await hass.config_entries.async_remove(entry.entry_id)
        assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_migrate_single_dwelling_and_resume(
    hass: HomeAssistant, version: int
) -> None:
    """Preserve registries and cached history even if migration is interrupted."""
    entry = MockConfigEntry(
        domain=DOMAIN, version=version, unique_id="old-id",
        data={CONF_EMAIL: "resident@example.com", CONF_PASSWORD: "synthetic",
              CONF_LOCAL_ID: "local", "hidden": "value"},
    )
    entry.add_to_hass(hass)
    devices = dr.async_get(hass)
    device = devices.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "local_pds")},
        name="Meter",
    )
    devices.async_update_device(device.id, name_by_user="Custom meter")
    registry = er.async_get(hass)
    leak = registry.async_get_or_create(
        "binary_sensor", DOMAIN, f"{DOMAIN}_local_pds_fuite_detectee",
        config_entry=entry, device_id=device.id, suggested_object_id="custom_leak",
    )
    registry.async_update_entity(leak.entity_id, name="Custom leak")
    obsolete = registry.async_get_or_create(
        "sensor", DOMAIN, f"{DOMAIN}_local_pds_eau_froide", config_entry=entry,
    )
    legacy = history_store(hass, entry.entry_id)
    cache = history_store(hass, history_storage_key("local"))
    await legacy.async_save({"meters": {"existing": {}}})
    with (
        patch.object(Store, "async_save", side_effect=OSError("disk unavailable")),
        pytest.raises(OSError, match="disk unavailable"),
    ):
        await async_migrate_entry(hass, entry)
    assert entry.version == version
    assert len(entry.subentries) == 1
    assert await legacy.async_load() == {"meters": {"existing": {}}}

    assert await async_migrate_entry(hass, entry)
    assert await async_migrate_entry(hass, entry)
    assert entry.version == 3
    assert entry.unique_id is None
    assert entry.data["hidden"] == "value"
    assert CONF_LOCAL_ID not in entry.data
    subentry = next(iter(entry.subentries.values()))
    assert subentry.unique_id == "local"
    assert registry.async_get(leak.entity_id).config_subentry_id == subentry.subentry_id
    assert registry.async_get(leak.entity_id).name == "Custom leak"
    assert registry.async_get(obsolete.entity_id).config_subentry_id == subentry.subentry_id
    current_device = devices.async_get(device.id)
    assert current_device.name_by_user == "Custom meter"
    assert current_device.config_entries_subentries[entry.entry_id] == {subentry.subentry_id}
    assert await cache.async_load() == {"meters": {"existing": {}}}
    assert await history_store(hass, entry.entry_id).async_load() is None

    # Simulate the config entry being saved before either registry.
    registry.async_update_entity(leak.entity_id, config_subentry_id=None)
    devices.async_update_device(
        device.id, add_config_entry_id=entry.entry_id, add_config_subentry_id=None
    )
    devices.async_update_device(
        device.id, remove_config_entry_id=entry.entry_id,
        remove_config_subentry_id=subentry.subentry_id,
    )
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True,
              **{"return_value.get_resident.return_value": _resident_for(entry),
              "return_value.get_dwelling_details.side_effect": dwelling_details,
              "return_value.get_pds.return_value": [
                  OCEAPdsData.from_api({
                      "id": "pds", "code": "pds", "fluide": "EauFroide"
                  })
              ]}),
        patch("custom_components.ocea_smart_building.OCEADataUpdateCoordinator", autospec=True,
              **{"return_value.data": None}),
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        assert entry.unique_id == "resident-id"
        assert registry.async_get(leak.entity_id).config_subentry_id == subentry.subentry_id
        assert devices.async_get(device.id).config_entries_subentries[entry.entry_id] == {
            subentry.subentry_id
        }
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_migrate_does_not_duplicate_dwelling(hass: HomeAssistant) -> None:
    """Reject a duplicate without changing either entry."""
    other = _account_entry()
    other.add_to_hass(hass)
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id="legacy",
        data={CONF_LOCAL_ID: "local"},
    )
    entry.add_to_hass(hass)
    assert not await async_migrate_entry(hass, entry)
    assert entry.version == 2
    assert not entry.subentries


async def test_migration_with_no_history_cache(hass: HomeAssistant) -> None:
    """A 1.2.1 installation did not have a private history cache."""
    entry = MockConfigEntry(
        domain=DOMAIN, version=1, unique_id="legacy",
        data={CONF_EMAIL: "resident@example.com", CONF_PASSWORD: "synthetic",
              CONF_LOCAL_ID: "local"},
    )
    entry.add_to_hass(hass)
    assert await async_migrate_entry(hass, entry)
    assert await history_store(hass, history_storage_key("local")).async_load() is None


async def test_migrated_identity_does_not_replace_an_existing_account(
    hass: HomeAssistant,
) -> None:
    """Leave both entries intact when another entry already owns the resident ID."""
    existing = _account_entry(local_id="other")
    existing.add_to_hass(hass)
    migrated = MockConfigEntry(
        domain=DOMAIN, version=3, unique_id=None,
        data={CONF_EMAIL: "resident@example.com", CONF_PASSWORD: "synthetic"},
        subentries_data=[{
            "data": {CONF_LOCAL_ID: "local"},
            "subentry_type": SUBENTRY_TYPE_DWELLING,
            "title": "Dwelling",
            "unique_id": "local",
        }],
    )
    migrated.add_to_hass(hass)
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True,
              **{"return_value.get_resident.return_value": _resident_for(migrated),
              "return_value.get_dwelling_details.side_effect": dwelling_details}),
        pytest.raises(ConfigEntryError, match="already belongs"),
    ):
        await async_setup_entry(hass, migrated)
    assert existing.unique_id == "resident-id"
    assert migrated.unique_id is None
    assert len(migrated.subentries) == 1


async def test_removing_legacy_entry_removes_only_its_cache(hass: HomeAssistant) -> None:
    """The pre-subentry history cache used the entry ID, not the local ID."""
    entry = MockConfigEntry(domain=DOMAIN, version=2, data={CONF_LOCAL_ID: "local"})
    legacy = history_store(hass, entry.entry_id)
    unrelated = history_store(hass, history_storage_key("other"))
    await legacy.async_save({"meters": {}})
    await unrelated.async_save({"meters": {"other": {}}})
    await async_remove_entry(hass, entry)
    await async_remove_entry(hass, entry)
    assert await legacy.async_load() is None
    assert await unrelated.async_load() == {"meters": {"other": {}}}


async def test_removing_release_121_entry_without_cache(hass: HomeAssistant) -> None:
    """Removing a pre-history installation succeeds even without a store."""
    entry = MockConfigEntry(domain=DOMAIN, version=1, data={CONF_LOCAL_ID: "local"})
    await async_remove_entry(hass, entry)
    await async_remove_entry(hass, entry)


async def test_removing_interrupted_migration_cleans_copied_cache(hass: HomeAssistant) -> None:
    """The cache can be saved before the migrated entry and subentry are persisted."""
    entry = MockConfigEntry(domain=DOMAIN, version=2, data={CONF_LOCAL_ID: "local"})
    await history_store(hass, history_storage_key("local")).async_save({"meters": {}})
    await async_remove_entry(hass, entry)
    assert await history_store(hass, history_storage_key("local")).async_load() is None


async def test_removing_multiple_dwellings_cleans_only_owned_caches(
    hass: HomeAssistant,
) -> None:
    """Remove configured and offline-removed dwelling caches but not another account's."""
    entry = MockConfigEntry(
        domain=DOMAIN, version=3, unique_id="resident-a",
        data={CONF_KNOWN_LOCAL_IDS: ["removed", "local-a"]},
        subentries_data=[
            {
                "data": {CONF_LOCAL_ID: local_id},
                "subentry_type": SUBENTRY_TYPE_DWELLING,
                "title": "Dwelling",
                "unique_id": local_id,
            }
            for local_id in ("local-a", "local-b")
        ],
    )
    entry.add_to_hass(hass)
    other = _account_entry(local_id="other")
    other.add_to_hass(hass)
    for local_id in ("removed", "local-a", "local-b", "other"):
        await history_store(hass, history_storage_key(local_id)).async_save({"meters": {}})
    await async_remove_entry(hass, entry)
    for local_id in ("removed", "local-a", "local-b"):
        assert await history_store(hass, history_storage_key(local_id)).async_load() is None
    assert await history_store(hass, history_storage_key("other")).async_load() == {
        "meters": {}
    }


async def test_removing_entry_retains_cache_used_by_another_entry(hass: HomeAssistant) -> None:
    """Never remove a dwelling cache while another entry still references it."""
    first = _account_entry()
    first.add_to_hass(hass)
    other = _account_entry()
    other.add_to_hass(hass)
    store = history_store(hass, history_storage_key("local"))
    await store.async_save({"meters": {"existing": {}}})
    await async_remove_entry(hass, first)
    assert await history_store(hass, history_storage_key("local")).async_load() == {
        "meters": {"existing": {}}
    }


async def test_setup_rejects_different_resident_before_creating_entities(
    hass: HomeAssistant,
) -> None:
    """Never set up a dwelling for credentials belonging to another resident."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True) as client,
        patch.object(hass.config_entries, "async_forward_entry_setups") as forward,
        pytest.raises(ConfigEntryAuthFailed, match="does not match"),
    ):
        client.return_value.get_resident.return_value = OCEAResident(
            name="", dwellings=(), id="other-resident"
        )
        await async_setup_entry(hass, entry)
    forward.assert_not_called()


@pytest.mark.parametrize("data", [{}, {CONF_LOCAL_ID: ""}, {CONF_LOCAL_ID: 123}])
async def test_setup_rejects_invalid_dwelling_id_before_creating_entities(
    hass: HomeAssistant, data: dict
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, version=3, unique_id="resident-id",
        data={CONF_EMAIL: "resident@example.com", CONF_PASSWORD: "synthetic"},
        subentries_data=[{
            "data": data, "subentry_type": SUBENTRY_TYPE_DWELLING,
            "title": "Dwelling", "unique_id": None,
        }],
    )
    entry.add_to_hass(hass)
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True) as client,
        patch.object(hass.config_entries, "async_forward_entry_setups") as forward,
    ):
        client.return_value.get_resident.return_value = OCEAResident(
            name="", dwellings=(), id="resident-id"
        )
        assert await async_setup_entry(hass, entry)
        assert not entry.runtime_data.dwellings
    forward.assert_awaited_once()


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_setup_does_not_create_entities_when_pds_identity_is_invalid(
    hass: HomeAssistant,
) -> None:
    entry = _account_entry()
    entry.add_to_hass(hass)
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True) as client,
        patch.object(hass.config_entries, "async_forward_entry_setups") as forward,
    ):
        client.return_value.get_resident.return_value = _resident_for(entry)
        client.return_value.get_dwelling_details.side_effect = dwelling_details
        client.return_value.get_pds.side_effect = lambda _: [
            OCEAPdsData.from_api({"fluide": "EauFroide"})
        ]
        assert await hass.config_entries.async_setup(entry.entry_id)
        assert entry.state is ConfigEntryState.LOADED
        client.return_value.get_pds.assert_awaited_once()
    forward.assert_awaited_once()
    assert not er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)


@pytest.mark.parametrize("existing_id", [None, "established-id"])
async def test_setup_hydrates_only_missing_dwelling_identity(
    hass: HomeAssistant, existing_id: str | None
) -> None:
    """Hydrate a missing subentry ID without changing an established one."""
    entry = MockConfigEntry(
        domain=DOMAIN, version=3, unique_id="resident-id",
        data={CONF_EMAIL: "resident@example.com", CONF_PASSWORD: "synthetic"},
        subentries_data=[{
            "data": {CONF_LOCAL_ID: "local"},
            "subentry_type": SUBENTRY_TYPE_DWELLING,
            "title": "Dwelling",
            "unique_id": existing_id,
        }],
    )
    entry.add_to_hass(hass)
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True,
              **{"return_value.get_resident.return_value": _resident_for(entry),
              "return_value.get_dwelling_details.side_effect": dwelling_details}),
        patch("custom_components.ocea_smart_building.OCEADataUpdateCoordinator", autospec=True,
              **{"return_value.data": None}),
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
        patch.object(hass.config_entries, "async_forward_entry_setups"),
    ):
        assert await async_setup_entry(hass, entry)
    assert next(iter(entry.subentries.values())).unique_id == (existing_id or "local")
    runtime = getattr(entry, "runtime_data", None)
    if runtime is not None:
        await asyncio.gather(*(
            coordinator.async_stop()
            for dwelling in runtime.dwellings.values()
            for coordinator in (dwelling.device_coordinator, dwelling.coordinator)
            if coordinator is not None
        ))


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_removing_unloaded_dwelling_removes_private_cache(
    hass: HomeAssistant,
) -> None:
    entry = _account_entry(local_id="local")
    entry.add_to_hass(hass)
    await history_store(hass, history_storage_key("local")).async_save(
        {"meters": {"existing": {"cursor": "2024-01-01"}}}
    )

    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True, **{"return_value.get_resident.return_value": _resident_for(entry),
              "return_value.get_dwelling_details.side_effect": dwelling_details}),
        patch(
            "custom_components.ocea_smart_building.OCEADataUpdateCoordinator",
            autospec=True,
            **{"return_value.data": None},
        ) as coordinator_class,
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        coordinator_class.return_value.async_config_entry_first_refresh = AsyncMock()
        for _ in range(3):
            assert await hass.config_entries.async_setup(entry.entry_id)
            assert entry.update_listeners.count(_async_update_listener) == 1
            assert await hass.config_entries.async_unload(entry.entry_id)
            assert entry.update_listeners.count(_async_update_listener) == 1

        subentry_id = next(iter(entry.subentries))
        assert hass.config_entries.async_remove_subentry(entry, subentry_id)
        await hass.async_block_till_done()

    assert await history_store(hass, history_storage_key("local")).async_load() is None


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_setup_reconciles_removal_before_entry_first_load(hass: HomeAssistant) -> None:
    """Clean an offline removal on setup without touching another dwelling cache."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        unique_id="resident-id",
        data={
            CONF_EMAIL: "resident@example.com",
            CONF_PASSWORD: "synthetic",
            CONF_KNOWN_LOCAL_IDS: ["removed", "remaining"],
        },
        subentries_data=[{
            "data": {CONF_LOCAL_ID: "remaining"},
            "subentry_type": SUBENTRY_TYPE_DWELLING,
            "title": "Remaining",
            "unique_id": "remaining",
        }],
    )
    entry.add_to_hass(hass)
    removed = history_store(hass, history_storage_key("removed"))
    remaining = history_store(hass, history_storage_key("remaining"))
    await removed.async_save({"meters": {"removed": {}}})
    await remaining.async_save({"meters": {"remaining": {}}})
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True, **{"return_value.get_resident.return_value": _resident_for(entry),
              "return_value.get_dwelling_details.side_effect": dwelling_details}),
        patch(
            "custom_components.ocea_smart_building.OCEADataUpdateCoordinator", autospec=True,
            **{"return_value.data": None},
        ) as coordinator,
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        coordinator.return_value.async_config_entry_first_refresh = AsyncMock()
        assert await hass.config_entries.async_setup(entry.entry_id)
        assert await removed.async_load() is None
        assert await remaining.async_load() == {"meters": {"remaining": {}}}
        assert entry.data[CONF_KNOWN_LOCAL_IDS] == ["remaining"]
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_history_cleanup_failure_preserves_inventory_for_retry(
    hass: HomeAssistant,
) -> None:
    """A failed cache deletion remains visible and is retried on the next setup."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={CONF_KNOWN_LOCAL_IDS: ["removed"]},
    )
    entry.add_to_hass(hass)
    removed = history_store(hass, history_storage_key("removed"))
    await removed.async_save({"meters": {"existing": {}}})
    with (
        patch.object(Store, "async_remove", side_effect=OSError("disk unavailable")),
        pytest.raises(OSError, match="disk unavailable"),
    ):
        await _async_reconcile_history_caches(hass, entry)
    assert entry.data[CONF_KNOWN_LOCAL_IDS] == ["removed"]
    assert await removed.async_load() == {"meters": {"existing": {}}}

    assert await _async_reconcile_history_caches(hass, entry)
    assert entry.data[CONF_KNOWN_LOCAL_IDS] == []
    assert await history_store(hass, history_storage_key("removed")).async_load() is None


async def test_removing_entry_cleans_offline_removed_dwelling_cache(hass: HomeAssistant) -> None:
    """Use the persisted inventory when removing an entry that never loaded."""
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_KNOWN_LOCAL_IDS: ["removed"]}
    )
    store = history_store(hass, history_storage_key("removed"))
    await store.async_save({"meters": {}})
    await async_remove_entry(hass, entry)
    assert await store.async_load() is None


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_one_dwelling_refresh_failure_does_not_block_other(
    hass: HomeAssistant,
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        unique_id="resident-id",
        data={CONF_EMAIL: "resident@example.com", CONF_PASSWORD: "secret"},
        subentries_data=[
            {
                "data": {CONF_LOCAL_ID: "local-a"},
                "subentry_type": SUBENTRY_TYPE_DWELLING,
                "title": "Dwelling A",
                "unique_id": "local-a",
            },
            {
                "data": {CONF_LOCAL_ID: "local-b"},
                "subentry_type": SUBENTRY_TYPE_DWELLING,
                "title": "Dwelling B",
                "unique_id": "local-b",
            },
        ],
    )
    entry.add_to_hass(hass)

    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True, **{"return_value.get_resident.return_value": _resident_for(entry),
              "return_value.get_dwelling_details.side_effect": dwelling_details}),
        patch(
            "custom_components.ocea_smart_building.OCEADataUpdateCoordinator",
            autospec=True,
        ) as coordinator_class,
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        coordinators = [MagicMock(), MagicMock()]
        coordinators[0].async_config_entry_first_refresh = AsyncMock(
            side_effect=ConfigEntryNotReady("unavailable")
        )
        coordinators[1].async_config_entry_first_refresh = AsyncMock()
        for coordinator in coordinators:
            coordinator.async_cleanup_missing_pds = AsyncMock()
            coordinator.async_cleanup_missing_devices = AsyncMock()
            coordinator.async_stop = AsyncMock()
        coordinator_class.side_effect = coordinators
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert len(entry.runtime_data.dwellings) == 1
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_account_models_preserve_occupations_and_runtime_identity(
    hass: HomeAssistant,
) -> None:
    """Keep API-known models distinct from configured and initialized subentries."""
    entry = MockConfigEntry(
        domain=DOMAIN, version=3, unique_id="resident-id",
        data={CONF_EMAIL: "resident@example.com", CONF_PASSWORD: "synthetic"},
        subentries_data=[
            {
                "data": {CONF_LOCAL_ID: local_id},
                "subentry_type": SUBENTRY_TYPE_DWELLING,
                "title": "Synthetic",
                "unique_id": local_id,
            }
            for local_id in ("local-a", "local-b")
        ],
    )
    entry.add_to_hass(hass)
    occupation = OCEAOccupation(datetime(2020, 1, 1, tzinfo=timezone.utc), None, True)
    resident = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [
            {"logementId": local_id, "dateDebut": "2020-01-01T00:00:00Z", "dateFin": None}
            for local_id in ("local-a", "local-b", "local-c")
        ],
    })
    address = OCEAAddress(city="Paris")
    client = AsyncMock()
    client.get_resident.return_value = resident
    client.get_dwelling_details.side_effect = lambda local_id: OCEADwellingDetails.from_api({
        "local": {
            "id": local_id, "adresse": {"ville": address.city},
            "batiment": "B", "etage": "02",
            "numeroPorte": {"local-a": "A1", "local-b": "A2", "local-c": "A3"}[local_id],
        }
    })
    client.get_pds.return_value = []
    client.get_appareils.return_value = []
    client.get_consumptions.return_value = []
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", return_value=client),
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        account = entry.runtime_data
        assert set(account.known_dwellings) == {"local-a", "local-b", "local-c"}
        assert len(account.dwellings) == 2
        assert account.known_dwellings["local-a"] is not account.known_dwellings["local-b"]
        assert format_dwelling_title(
            account.known_dwellings["local-a"],
            no_address="",
        ) == "Paris — B / 02 / A1"
        assert format_dwelling_title(
            account.known_dwellings["local-b"],
            no_address="",
        ) == "Paris — B / 02 / A2"
        for runtime in account.dwellings.values():
            assert runtime.dwelling is account.known_dwellings[runtime.local_id]
            assert runtime.coordinator.dwelling is runtime.dwelling
            assert runtime.dwelling.occupations == (occupation,)
            assert (runtime.dwelling.building, runtime.dwelling.floor) == ("B", "02")
            assert runtime.dwelling.door_number == {"local-a": "A1", "local-b": "A2"}[
                runtime.local_id
            ]
        assert client.get_dwelling_details.await_count == 3
        await next(iter(account.dwellings.values())).coordinator.async_refresh()
        assert client.get_dwelling_details.await_count == 3
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_failed_dwelling_details_retried_without_blocking_others(
    hass: HomeAssistant, freezer,
) -> None:
    """Retry account discovery without manufacturing an incomplete dwelling."""
    entry = MockConfigEntry(
        domain=DOMAIN, version=3, unique_id="resident-id",
        data={CONF_EMAIL: "resident@example.com", CONF_PASSWORD: "synthetic"},
        subentries_data=[
            {
                "data": {CONF_LOCAL_ID: local_id},
                "subentry_type": SUBENTRY_TYPE_DWELLING,
                "title": "Synthetic",
                "unique_id": local_id,
            }
            for local_id in ("local-a", "local-b")
        ],
    )
    entry.add_to_hass(hass)
    client = AsyncMock()
    client.get_resident.return_value = _resident_for(entry)
    attempts = 0

    def details(local_id: str) -> OCEADwellingDetails:
        nonlocal attempts
        if local_id == "local-a":
            attempts += 1
            if attempts == 1:
                raise OCEAApiError("temporary", status=500)
        return dwelling_details(local_id)

    client.get_dwelling_details.side_effect = details
    client.get_pds.return_value = []
    client.get_appareils.return_value = []
    client.get_consumptions.return_value = []
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", return_value=client),
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
        patch(
            "custom_components.ocea_smart_building.system_health.system_health"
            ".async_check_can_reach_url",
            return_value="ok",
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        assert set(entry.runtime_data.known_dwellings) == {"local-b"}
        assert {runtime.local_id for runtime in entry.runtime_data.dwellings.values()} == {"local-b"}
        info = await system_health_info(hass)
        assert await info["can_reach_server"] == "ok"
        assert info["dwelling_count"] == 2
        assert info["dwellings_available"] == 1
        assert info["dwellings_unavailable"] == 1
        assert info["last_update_success"] is False
        freezer.tick(timedelta(hours=5))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert set(entry.runtime_data.known_dwellings) == {"local-a", "local-b"}
        assert {runtime.local_id for runtime in entry.runtime_data.dwellings.values()} == {
            "local-a", "local-b"
        }
        assert attempts == 2
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (OCEAApiError("unavailable", status=500), ConfigEntryNotReady),
        (OCEAApiError("unauthorized", status=401), ConfigEntryAuthFailed),
        (OCEAAuthError("unauthorized"), ConfigEntryAuthFailed),
    ],
)
async def test_dwelling_detail_failure_when_no_runtime_can_start(
    hass: HomeAssistant, failure: Exception, expected: type[Exception],
) -> None:
    """Authentication errors are distinct from retriable discovery failures."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True) as client,
        pytest.raises(expected),
    ):
        client.return_value.get_resident.return_value = _resident_for(entry)
        client.return_value.get_dwelling_details.side_effect = failure
        await async_setup_entry(hass, entry)
    assert client.call_args.kwargs["session"].closed


async def test_unconfigured_forbidden_dwelling_does_not_schedule_reload(
    hass: HomeAssistant,
) -> None:
    """An inaccessible unconfigured dwelling must not cause endless reloads."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    resident = replace(
        _resident_for(entry),
        dwellings=(*_resident_for(entry).dwellings, OCEADwellingReference("other", ())),
    )

    def details(local_id: str) -> OCEADwellingDetails:
        if local_id == "other":
            raise OCEAApiError("forbidden", status=403)
        return dwelling_details(local_id)

    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True) as client,
        patch("custom_components.ocea_smart_building.OCEADataUpdateCoordinator", autospec=True,
              **{"return_value.data": None}),
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
        patch.object(hass.config_entries, "async_forward_entry_setups"),
        patch("custom_components.ocea_smart_building.async_call_later") as call_later,
    ):
        client.return_value.get_resident.return_value = resident
        client.return_value.get_dwelling_details.side_effect = details
        assert await async_setup_entry(hass, entry)
        assert set(entry.runtime_data.known_dwellings) == {"local"}
        call_later.assert_not_called()
    runtime = getattr(entry, "runtime_data", None)
    if runtime is not None:
        await asyncio.gather(*(
            coordinator.async_stop()
            for dwelling in runtime.dwellings.values()
            for coordinator in (dwelling.device_coordinator, dwelling.coordinator)
            if coordinator is not None
        ))


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
@pytest.mark.parametrize("failure", [OCEADataError("invalid details"), OCEAApiError("forbidden", status=403)])
async def test_permanent_dwelling_error_does_not_reload_or_block_other(
    hass: HomeAssistant, failure: Exception
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, version=3, unique_id="resident-id",
        data={CONF_EMAIL: "resident@example.com", CONF_PASSWORD: "synthetic"},
        subentries_data=[
            {
                "data": {CONF_LOCAL_ID: local_id},
                "subentry_type": SUBENTRY_TYPE_DWELLING,
                "title": "Synthetic",
                "unique_id": local_id,
            }
            for local_id in ("local-a", "local-b")
        ],
    )
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = _resident_for(entry)

    def details(local_id: str) -> OCEADwellingDetails:
        if local_id == "local-a":
            raise failure
        return dwelling_details(local_id)

    client.get_dwelling_details.side_effect = details
    client.get_pds.return_value = []
    client.get_appareils.return_value = []
    client.get_consumptions.return_value = []
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", return_value=client),
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
        patch("custom_components.ocea_smart_building.async_call_later") as call_later,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        assert {item.local_id for item in entry.runtime_data.dwellings.values()} == {"local-b"}
        call_later.assert_not_called()
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
@pytest.mark.parametrize(
    "failure",
    [OCEADataError("invalid devices"), OCEAApiError("unavailable", status=503)],
)
async def test_device_request_failure_is_isolated_to_dwelling(
    hass: HomeAssistant, failure: Exception
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, version=3, unique_id="resident-id",
        data={CONF_EMAIL: "resident@example.com", CONF_PASSWORD: "synthetic"},
        subentries_data=[
            {
                "data": {CONF_LOCAL_ID: local_id},
                "subentry_type": SUBENTRY_TYPE_DWELLING,
                "title": "Synthetic",
                "unique_id": local_id,
            }
            for local_id in ("local-a", "local-b")
        ],
    )
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = _resident_for(entry)
    client.get_dwelling_details.side_effect = dwelling_details
    client.get_pds.side_effect = lambda local_id: [
        OCEAPdsData.from_api({"id": local_id, "code": local_id, "fluide": "EauFroide"})
    ]

    def devices(local_id):
        if local_id == "local-a":
            raise failure
        return []

    client.get_appareils.side_effect = devices
    client.get_consumptions.return_value = []
    client.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({})
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", return_value=client),
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
        patch("custom_components.ocea_smart_building.async_call_later") as call_later,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        runtimes = {item.local_id: item for item in entry.runtime_data.dwellings.values()}
        assert runtimes["local-b"].coordinator.last_update_success
        assert runtimes["local-a"].coordinator.last_update_success
        call_later.assert_not_called()
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_all_permanent_dwelling_errors_load_account_without_retry(hass: HomeAssistant) -> None:
    entry = _account_entry()
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = _resident_for(entry)
    client.get_dwelling_details.side_effect = OCEADataError("invalid details")
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", return_value=client),
        patch("custom_components.ocea_smart_building.async_call_later") as call_later,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        assert not entry.runtime_data.dwellings
        call_later.assert_not_called()
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_malformed_dwelling_response_retries_setup(hass: HomeAssistant) -> None:
    """A malformed JSON body is temporary even when its HTTP status is 200."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = _resident_for(entry)
    client.get_dwelling_details.side_effect = OCEAApiError(
        "Invalid API JSON response"
    )
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", return_value=client),
        pytest.raises(ConfigEntryNotReady),
    ):
        await async_setup_entry(hass, entry)


async def test_unconfigured_temporary_failure_does_not_retry_whole_setup(
    hass: HomeAssistant,
) -> None:
    entry = _account_entry()
    entry.add_to_hass(hass)
    resident = replace(
        _resident_for(entry),
        dwellings=(*_resident_for(entry).dwellings, OCEADwellingReference("other", ())),
    )
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = resident

    def details(local_id: str) -> OCEADwellingDetails:
        if local_id == "other":
            raise OCEAApiError("unavailable", status=503)
        raise OCEADataError("invalid details")

    client.get_dwelling_details.side_effect = details
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", return_value=client),
        patch.object(hass.config_entries, "async_forward_entry_setups"),
        patch("custom_components.ocea_smart_building.async_call_later") as call_later,
    ):
        assert await async_setup_entry(hass, entry)
        assert not entry.runtime_data.dwellings
        call_later.assert_called_once()


async def test_all_dwellings_unavailable_retries_setup(hass: HomeAssistant) -> None:
    """Retry promptly through Home Assistant when no dwelling initializes."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True,
              **{"return_value.get_resident.return_value": _resident_for(entry),
              "return_value.get_dwelling_details.side_effect": dwelling_details}) as client,
        patch("custom_components.ocea_smart_building.OCEADataUpdateCoordinator", autospec=True,
              **{"return_value.data": None})
        as coordinator,
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True)
        as history,
        pytest.raises(ConfigEntryNotReady, match="No OCEA dwelling"),
    ):
        coordinator.return_value.async_config_entry_first_refresh.side_effect = ConfigEntryNotReady
        await async_setup_entry(hass, entry)
    history.return_value.async_stop.assert_not_awaited()
    assert client.call_args.kwargs["session"].closed


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
@pytest.mark.parametrize("failures_before_success", [1, 3])
async def test_failed_dwelling_recovers_and_creates_entities(
    hass: HomeAssistant, freezer, caplog: pytest.LogCaptureFixture, failures_before_success: int
) -> None:
    """A first discovery failure must not stop another dwelling or prevent later recovery."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        unique_id="resident-id",
        data={CONF_EMAIL: "resident@example.com", CONF_PASSWORD: "synthetic"},
        subentries_data=[
            {
                "data": {CONF_LOCAL_ID: local_id},
                "subentry_type": SUBENTRY_TYPE_DWELLING,
                "title": local_id,
                "unique_id": local_id,
            }
            for local_id in ("local-a", "local-b")
        ],
    )
    entry.add_to_hass(hass)
    failures = {"local-a": failures_before_success}
    client = AsyncMock()
    client.get_dwelling_details.side_effect = dwelling_details
    client.get_resident.return_value = _resident_for(entry)

    async def get_pds(local_id: str):
        if failures.get(local_id, 0):
            failures[local_id] -= 1
            raise OCEAApiError("temporary", status=500)
        return [OCEAPdsData.from_api({"id": f"pds-{local_id}", "code": f"pds-{local_id}", "fluide": "EauFroide"})]

    client.get_pds.side_effect = get_pds
    client.get_appareils.return_value = []
    client.get_consumptions.return_value = []
    client.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({
        "unite": "m3",
        "consommations": [{
            "date": "2024-01-01",
            "valeur": 0.1,
            "fuiteEstimee": 0.01,
            "type": "ConsommationEauResponse",
        }],
    })
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", return_value=client),
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        registry = er.async_get(hass)
        first_unique = f"{DOMAIN}_local-a_pds-local-a_fuite_detectee"
        second_unique = f"{DOMAIN}_local-b_pds-local-b_fuite_detectee"
        assert registry.async_get_entity_id("binary_sensor", DOMAIN, first_unique) is None
        assert registry.async_get_entity_id("binary_sensor", DOMAIN, second_unique) is not None
        dwelling = next(
            item for item in entry.runtime_data.dwellings.values() if item.local_id == "local-a"
        )
        runtime = entry.runtime_data
        warnings = [
            record.getMessage() for record in caplog.records
            if record.name == "custom_components.ocea_smart_building.coordinator"
        ]
        assert any("Unable to refresh OCEA PDS" in message for message in warnings)
        assert all(
            sensitive not in message
            for message in warnings
            for sensitive in ("local-a", "resident@example.com", "synthetic")
        )
        for remaining in range(failures_before_success):
            calls_before = client.get_pds.await_count
            freezer.tick(timedelta(seconds=1))
            async_fire_time_changed(hass)
            await hass.async_block_till_done()
            assert client.get_pds.await_count == calls_before
            freezer.tick(timedelta(hours=5, seconds=-1))
            async_fire_time_changed(hass)
            await hass.async_block_till_done()
            await dwelling.device_coordinator.async_refresh()
            await dwelling.coordinator.async_refresh()
            assert entry.runtime_data is runtime
        binary_id = registry.async_get_entity_id("binary_sensor", DOMAIN, first_unique)
        sensor_id = registry.async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}_local-a_pds-local-a_fuite"
        )
        assert binary_id is not None and hass.states.get(binary_id).state == "on"
        assert sensor_id is not None and hass.states.get(sensor_id).state == "0.01"
        assert registry.async_get(binary_id).config_subentry_id == dwelling.subentry_id
        assert sum(
            call.args == ("local-b",) for call in client.get_consumptions.await_args_list
        ) >= failures_before_success + 1
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_device_coordinator_recovers_after_first_refresh_failure(
    hass: HomeAssistant,
    freezer,
) -> None:
    """A temporary first inventory failure must keep the device coordinator schedulable."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    api = AsyncMock(spec=OCEAApiClient)
    api.get_resident.return_value = _resident_for(entry)
    api.get_dwelling_details.side_effect = dwelling_details
    api.get_pds.side_effect = [
        TimeoutError(),
        [OCEAPdsData.from_api({
            "id": "pds-recovered",
            "code": "pds-recovered",
            "fluide": "EauFroide",
        })],
    ]
    api.get_appareils.side_effect = [
        TimeoutError(),
        [OCEADeviceData.from_api({
            "id": "device-recovered",
            "pdsId": "pds-recovered",
            "datePose": "2024-01-01",
        })],
    ]
    api.get_consumptions.return_value = []
    api.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({})

    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", return_value=api),
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        runtime = next(iter(entry.runtime_data.dwellings.values()))
        assert runtime.coordinator.last_update_success
        assert not runtime.device_coordinator.last_update_success
        assert runtime.device_coordinator._unsub_refresh is not None
        assert not runtime.device_coordinator._shutdown_requested

        freezer.tick(timedelta(hours=5))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()

        assert runtime.device_coordinator.last_update_success
        assert "pds-recovered" in runtime.device_coordinator.meters
        data = runtime.device_coordinator.data
        assert data is not None
        assert data.pds_inventory_complete
        assert data.physical_device_inventory_complete
        assert "pds-recovered" in data.meters
        assert "device-recovered" in data.physical_devices
        with pytest.raises(TypeError):
            data.meters["immutable"] = data.meters["pds-recovered"]
        with pytest.raises(TypeError):
            data.physical_devices["immutable"] = data.physical_devices["device-recovered"]
        assert entry.runtime_data.dwellings[runtime.subentry_id] is runtime
        assert runtime.device_coordinator._unsub_refresh is not None
        assert not runtime.device_coordinator._shutdown_requested
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_consumption_first_refresh_failure_stops_pending_device_coordinator(
    hass: HomeAssistant,
) -> None:
    """A failed dwelling runtime must stop a device coordinator before registration."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    api = AsyncMock(spec=OCEAApiClient)
    api.get_resident.return_value = _resident_for(entry)
    api.get_dwelling_details.side_effect = dwelling_details
    api.get_pds.return_value = [
        OCEAPdsData.from_api({
            "id": "pds",
            "code": "pds",
            "fluide": "EauFroide",
        })
    ]
    api.get_appareils.return_value = []
    api.get_consumptions.side_effect = OCEADataError("invalid consumption")

    instances: list[DeviceCoordinator] = []
    consumption_instances: list[OCEADataUpdateCoordinator] = []

    def create_device_coordinator(*args):
        coordinator = DeviceCoordinator(*args)
        coordinator.async_stop = AsyncMock(wraps=coordinator.async_stop)
        instances.append(coordinator)
        return coordinator

    def create_consumption_coordinator(*args):
        coordinator = OCEADataUpdateCoordinator(*args)
        coordinator.async_stop = AsyncMock(wraps=coordinator.async_stop)
        consumption_instances.append(coordinator)
        return coordinator

    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", return_value=api),
        patch(
            "custom_components.ocea_smart_building.DeviceCoordinator",
            side_effect=create_device_coordinator,
        ),
        patch(
            "custom_components.ocea_smart_building.OCEADataUpdateCoordinator",
            side_effect=create_consumption_coordinator,
        ),
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)

    assert entry.runtime_data.dwellings == {}
    assert len(instances) == 1
    assert len(consumption_instances) == 1
    instances[0].async_stop.assert_awaited_once()
    consumption_instances[0].async_stop.assert_awaited_once()
    assert instances[0]._unsub_refresh is None
    assert instances[0]._shutdown_requested
    assert consumption_instances[0]._unsub_refresh is None
    assert consumption_instances[0]._shutdown_requested


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_parent_remains_loaded_when_last_dwelling_is_removed(
    hass: HomeAssistant,
) -> None:
    """A parent with zero dwellings stays loaded and can accept a new subentry."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    client = AsyncMock()
    client.get_dwelling_details.side_effect = dwelling_details
    client.get_resident.return_value = _resident_for(entry)
    client.get_pds.return_value = []
    client.get_appareils.return_value = []
    client.get_consumptions.return_value = []

    with (
        patch(
            "custom_components.ocea_smart_building.OCEAApiClient",
            return_value=client,
        ),
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        subentry_id = next(iter(entry.subentries))
        assert hass.config_entries.async_remove_subentry(entry, subentry_id)
        await hass.async_block_till_done()

        assert entry.state.name == "LOADED"
        assert not entry.runtime_data.dwellings
        assert entry.update_listeners

        assert hass.config_entries.async_add_subentry(
            entry,
            ConfigSubentry(
                data=MappingProxyType({CONF_LOCAL_ID: "local"}),
                subentry_type=SUBENTRY_TYPE_DWELLING,
                title="Logement 1",
                unique_id="local",
            ),
        )
        await hass.async_block_till_done()
        assert entry.state.name == "LOADED"
        assert len(entry.runtime_data.dwellings) == 1
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_migrating_legacy_entry_preserves_recorder_data(
    hass: HomeAssistant, real_recorder: Recorder,
) -> None:
    """Keep leak entities and Recorder data without recreating old sensors."""
    data = {
        CONF_EMAIL: "resident@example.com",
        CONF_PASSWORD: "secret",
        CONF_LOCAL_ID: "local",
        "hidden": "value",
    }
    entry = MockConfigEntry(domain=DOMAIN, version=1, unique_id="resident@example.com", data=data)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    old_entities = [
        registry.async_get_or_create("sensor", DOMAIN, unique_id, config_entry=entry)
        for unique_id in (
            f"{DOMAIN}_local_eau_froide",
            f"{DOMAIN}_local_pds-1_eau_froide",
        )
    ]
    old_leak = registry.async_get_or_create(
        "sensor", DOMAIN, f"{DOMAIN}_local_pds-1_fuite",
        config_entry=entry, suggested_object_id="custom_leak",
    )
    registry.async_update_entity(old_leak.entity_id, name="Custom leak")
    start = dt_util.utcnow() - timedelta(minutes=1)
    stats_start = dt_util.utcnow().replace(
        minute=0, second=0, microsecond=0
    ) - timedelta(hours=5)
    for old in old_entities:
        hass.states.async_set(old.entity_id, "42")
        async_import_statistics(
            hass,
            {
                "has_sum": True,
                "mean_type": StatisticMeanType.NONE,
                "name": None,
                "source": "recorder",
                "statistic_id": old.entity_id,
                "unit_class": "volume",
                "unit_of_measurement": "m³",
            },
            [{"start": stats_start, "sum": 42.0}],
        )
    await hass.async_block_till_done()
    await real_recorder.async_block_till_done()

    def recorded_statistics():
        return statistics_during_period(
            hass, stats_start, None, {old.entity_id for old in old_entities},
            "hour", None, {"sum"},
        )

    before_stats = await real_recorder.async_add_executor_job(recorded_statistics)
    assert all(before_stats[old.entity_id][0]["sum"] == 42 for old in old_entities)
    for old in old_entities:
        hass.states.async_remove(old.entity_id)

    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True, **{"return_value.get_resident.return_value": _resident_for(entry),
              "return_value.get_dwelling_details.side_effect": dwelling_details}) as client,
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        client.return_value.get_resident.return_value = OCEAResident(
            name="Synthetic",
            dwellings=(OCEADwellingReference("local", ()),),
            id="resident-id",
        )
        client.return_value.get_pds.return_value = [
            OCEAPdsData.from_api({"id": "pds-1", "code": "pds-1", "fluide": "EauFroide"})
        ]
        client.return_value.get_appareils.return_value = []
        client.return_value.get_consumptions.return_value = [
            OCEADashboardData.from_api({"fluide": "EauFroide", "valeur": "1"})
        ]
        client.return_value.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({
            "unite": "m3",
            "consommations": [{
                "date": "2024-01-01",
                "valeur": 0.1,
                "fuiteEstimee": 0.01,
                "type": "ConsommationEauResponse",
            }],
        })
        for _ in range(2):
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
            leak_id = registry.async_get_entity_id(
                "sensor", DOMAIN, f"{DOMAIN}_local_pds-1_fuite"
            )
            binary_id = registry.async_get_entity_id(
                "binary_sensor", DOMAIN, f"{DOMAIN}_local_pds-1_fuite_detectee"
            )
            assert hass.states.get(leak_id).state == "0.01"
            assert leak_id == old_leak.entity_id
            assert registry.async_get(leak_id).name == "Custom leak"
            assert hass.states.get(binary_id).state == "on"
            subentry_id = next(iter(entry.subentries))
            for entity_id in (leak_id, binary_id):
                current = registry.async_get(entity_id)
                assert current.config_subentry_id == subentry_id
            for old in old_entities:
                state = hass.states.get(old.entity_id)
                assert state is None or state.state == "unavailable"
                assert registry.async_get(old.entity_id) is not None
            assert await hass.config_entries.async_unload(entry.entry_id)
    await real_recorder.async_block_till_done()
    assert await real_recorder.async_add_executor_job(recorded_statistics) == before_stats
    history = await real_recorder.async_add_executor_job(
        lambda: get_significant_states(
            hass, start, entity_ids=[old.entity_id for old in old_entities],
            significant_changes_only=False,
        )
    )
    assert all(
        any(state.state == "42" for state in history[old.entity_id])
        for old in old_entities
    )


async def test_removing_entry_removes_cached_history(hass: HomeAssistant) -> None:
    """Removing an entry removes its cache, not Recorder statistics."""
    entry = _account_entry()
    store = history_store(hass, history_storage_key("local"))
    await store.async_save({"meters": {}})
    await async_remove_entry(hass, entry)
    assert await store.async_load() is None


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_unload_cancels_history_task(hass: HomeAssistant) -> None:
    """An ongoing history request is cancelled before unloading the entry."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    started = asyncio.Event()
    cancelled = asyncio.Event()

    calls = 0

    async def blocked_resident() -> OCEAResident:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _resident_for(entry)
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    with patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True, **{"return_value.get_resident.return_value": _resident_for(entry),
              "return_value.get_dwelling_details.side_effect": dwelling_details}) as client:
        client.return_value.get_resident.side_effect = blocked_resident
        client.return_value.get_pds.return_value = []
        client.return_value.get_appareils.return_value = []
        client.return_value.get_consumptions.return_value = []
        assert await hass.config_entries.async_setup(entry.entry_id)
        await asyncio.wait_for(started.wait(), timeout=3)
        assert await hass.config_entries.async_unload(entry.entry_id)
        assert cancelled.is_set()
        assert not any(
            task.get_name() == "OCEA consumption history" and not task.done()
            for task in asyncio.all_tasks()
        )


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_meter_availability_and_logging_transitions(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Keep other meters available and distinguish a failed fetch from missing data."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    good = OCEAConsumptionSeries.from_api({
        "consommations": [{
            "date": "2026-09-15",
            "valeur": 1,
            "fuiteEstimee": 0.1,
            "type": "ConsommationEauResponse",
        }],
    })
    missing = OCEAConsumptionSeries.from_api({"consommations": []})
    responses: dict[str, OCEAConsumptionSeries | Exception] = {
        "pds-1": good,
        "pds-2": good,
    }

    async def meter_reading(
        _local_id: str, pds_id: str, _payload: object
    ) -> OCEAConsumptionSeries:
        response = responses[pds_id]
        if isinstance(response, Exception):
            raise response
        return response

    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True, **{"return_value.get_resident.return_value": _resident_for(entry),
              "return_value.get_dwelling_details.side_effect": dwelling_details}) as client,
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
        caplog.at_level(logging.INFO, logger="custom_components.ocea_smart_building.coordinator"),
    ):
        api = client.return_value
        api.get_pds.return_value = [
            OCEAPdsData.from_api({"id": pds_id, "code": pds_id, "fluide": "EauFroide"})
            for pds_id in responses
        ]
        api.get_appareils.return_value = []
        api.get_consumptions.return_value = []
        api.get_pds_consumption.side_effect = meter_reading
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        ids = {entity.unique_id: entity.entity_id for entity in entities}
        sensor = ids[f"{DOMAIN}_local_pds-1_fuite"]
        binary = ids[f"{DOMAIN}_local_pds-1_fuite_detectee"]
        other = ids[f"{DOMAIN}_local_pds-2_fuite_detectee"]
        coordinator = next(iter(entry.runtime_data.dwellings.values())).coordinator

        assert hass.states.get(sensor).state == "0.1"
        assert hass.states.get(binary).state == "on"

        responses["pds-1"] = TimeoutError("sensitive-placeholder")
        for _ in range(2):
            await coordinator.async_refresh()
            await hass.async_block_till_done()
            assert hass.states.get(sensor).state == STATE_UNAVAILABLE
            assert hass.states.get(binary).state == STATE_UNAVAILABLE
            assert hass.states.get(other).state == "on"

        responses["pds-1"] = missing
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert hass.states.get(sensor).state == STATE_UNKNOWN
        assert hass.states.get(binary).state == STATE_UNKNOWN

        responses["pds-1"] = good
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert hass.states.get(sensor).state == "0.1"
        assert hass.states.get(binary).state == "on"

        api.get_consumptions.side_effect = OCEAApiError("temporarily unavailable")
        for _ in range(2):
            await coordinator.async_refresh()
            await hass.async_block_till_done()
            assert hass.states.get(sensor).state == STATE_UNAVAILABLE
            assert hass.states.get(binary).state == STATE_UNAVAILABLE
            assert hass.states.get(other).state == STATE_UNAVAILABLE
        api.get_consumptions.side_effect = None
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert hass.states.get(binary).state == "on"

        messages = [
            record.getMessage()
            for record in caplog.records
            if record.name == "custom_components.ocea_smart_building.coordinator"
        ]
        assert messages.count("1 OCEA meter(s) became unavailable") == 1
        assert messages.count("1 OCEA meter(s) became available again") == 1
        assert messages.count(
            "Error fetching ocea_smart_building data: Error fetching data: temporarily unavailable"
        ) == 1
        assert messages.count("Fetching ocea_smart_building data recovered") == 1
        assert all(
            "sensitive-placeholder" not in message and "pds-1" not in message
            for message in messages
        )
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    "method", ["get_pds", "get_appareils", "get_consumptions", "get_pds_consumption"]
)
@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_auth_failure_during_setup_or_update_starts_reauth(
    hass: HomeAssistant, method: str
) -> None:
    """Authentication failures during discovery and updates start reauthentication."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True, **{"return_value.get_resident.return_value": _resident_for(entry),
              "return_value.get_dwelling_details.side_effect": dwelling_details}) as client,
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        api = client.return_value
        api.get_pds.return_value = [OCEAPdsData.from_api({"id": "pds", "code": "pds", "fluide": "EauFroide"})]
        api.get_appareils.return_value = []
        api.get_consumptions.return_value = []
        api.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({"consommations": []})
        if method == "get_pds":
            api.get_pds.side_effect = OCEAAuthError("API authentication failed: HTTP 401")
            assert await hass.config_entries.async_setup(entry.entry_id)
        else:
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
            getattr(api, method).side_effect = OCEAAuthError("API authentication failed: HTTP 401")
            dwelling = next(iter(entry.runtime_data.dwellings.values()))
            await dwelling.device_coordinator.async_refresh()
            await dwelling.coordinator.async_refresh()
        await hass.async_block_till_done()
        flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        assert any(
            flow["context"]["source"] == SOURCE_REAUTH
            and flow["context"]["entry_id"] == entry.entry_id
            for flow in flows
        )
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_setup_keeps_only_water_leak_entities(
    hass: HomeAssistant,
) -> None:
    """Water leaks remain entities, while CETC cannot create leak entities."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True, **{"return_value.get_resident.return_value": _resident_for(entry),
              "return_value.get_dwelling_details.side_effect": dwelling_details}) as client,
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        client.return_value.get_pds.return_value = [
            OCEAPdsData.from_api({"id": "pds-1", "code": "pds-1", "fluide": "EauFroide"}),
            OCEAPdsData.from_api({"id": "pds-2", "code": "pds-2", "fluide": "Cetc"}),
            OCEAPdsData.from_api({"id": "pds-3", "code": "pds-3", "fluide": "CETC"}),
        ]
        client.return_value.get_appareils.return_value = []
        client.return_value.get_consumptions.return_value = [
            OCEADashboardData.from_api({"fluide": "EauFroide", "valeur": "1"}),
            OCEADashboardData.from_api({"fluide": "Cetc", "valeur": "2"}),
        ]
        client.return_value.get_pds_consumption.side_effect = [
            OCEAConsumptionSeries.from_api({
                "unite": "m3",
                "consommations": [
                    {
                        "date": "2024-01-01",
                        "valeur": 0.1,
                        "fuiteEstimee": 0.01,
                        "type": "ConsommationEauResponse",
                    }
                ],
            }),
            OCEAConsumptionSeries.from_api({
                "unite": "kWh",
                "consommations": [
                    {
                        "date": "2024-01-01",
                        "valeur": 1,
                        "type": "ConsommationResponse",
                    }
                ],
            }),
            OCEAConsumptionSeries.from_api({
                "unite": "m3",
                "consommations": [
                    {
                        "date": "2024-01-01",
                        "valeur": 0.1,
                        "fuiteEstimee": 0.01,
                        "type": "ConsommationEauResponse",
                    }
                ],
            }),
            OCEAConsumptionSeries.from_api({
                "unite": "kWh",
                "consommations": [
                    {
                        "date": "2024-01-01",
                        "valeur": 1,
                        "type": "ConsommationResponse",
                    }
                ],
            }),
        ]
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        assert {entity.unique_id for entity in entities} == {
            f"{DOMAIN}_local_pds-1_fuite",
            f"{DOMAIN}_local_pds-1_fuite_detectee",
        }
        subentry_id = next(iter(entry.subentries))
        assert {entity.config_subentry_id for entity in entities} == {subentry_id}
        coordinator = next(iter(entry.runtime_data.dwellings.values())).coordinator
        assert set(coordinator.data.meters) == {"pds-1", "pds-2"}
        assert coordinator.data.meters["pds-2"].unit == "kWh"
        await coordinator.async_request_refresh()
        await hass.async_block_till_done()
        entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        assert {entity.unique_id for entity in entities} == {
            f"{DOMAIN}_local_pds-1_fuite",
            f"{DOMAIN}_local_pds-1_fuite_detectee",
        }
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_setup_stores_coordinator_in_entry_runtime_data(
    hass: HomeAssistant,
) -> None:
    """Test the coordinator is stored on the loaded config entry."""
    entry = _account_entry(local_id="local-123")
    entry.add_to_hass(hass)

    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True, **{"return_value.get_resident.return_value": _resident_for(entry),
              "return_value.get_dwelling_details.side_effect": dwelling_details}),
        patch(
            "custom_components.ocea_smart_building.OCEADataUpdateCoordinator"
        ) as coordinator_class,
        patch("custom_components.ocea_smart_building.OCEAHistoryManager"),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            new_callable=AsyncMock,
        ) as forward_entry_setups,
    ):
        coordinator_class.return_value.async_config_entry_first_refresh = AsyncMock()
        coordinator_class.return_value.async_cleanup_missing_devices = AsyncMock()
        coordinator_class.return_value.async_cleanup_missing_pds = AsyncMock()
        coordinator_class.return_value.async_stop = AsyncMock()
        assert await async_setup_entry(hass, entry)

    dwelling = next(iter(entry.runtime_data.dwellings.values()))
    assert dwelling.coordinator is coordinator_class.return_value
    assert dwelling.local_id == "local-123"
    assert coordinator_class.call_args.args[3] is dwelling.dwelling
    forward_entry_setups.assert_awaited_once_with(entry, PLATFORMS)
    await asyncio.gather(
        dwelling.device_coordinator.async_stop(),
        dwelling.coordinator.async_stop(),
    )


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (OCEAAuthError("invalid"), ConfigEntryAuthFailed),
        (OCEAApiError("temporary", status=500), ConfigEntryNotReady),
        (TimeoutError(), ConfigEntryNotReady),
    ],
)
async def test_account_authentication_checked_without_dwellings(
    hass: HomeAssistant, failure: Exception, expected: type[Exception]
) -> None:
    """Authentication errors are account-level even with no configured dwellings."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        unique_id="resident-id",
        data={CONF_EMAIL: "resident@example.com", CONF_PASSWORD: "synthetic"},
    )
    entry.add_to_hass(hass)
    with patch(
        "custom_components.ocea_smart_building.OCEAApiClient", autospec=True
    ) as client_class:
        client_class.return_value.validate_credentials.side_effect = failure
        with pytest.raises(expected):
            await async_setup_entry(hass, entry)
    assert client_class.call_args.kwargs["session"].closed


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_setup_closes_client_when_first_refresh_fails(
    hass: HomeAssistant,
) -> None:
    """Test a failed initial refresh does not leak the HTTP session."""
    entry = _account_entry(local_id="local-123")
    entry.add_to_hass(hass)

    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True, **{"return_value.get_resident.return_value": _resident_for(entry),
              "return_value.get_dwelling_details.side_effect": dwelling_details}) as client_class,
        patch(
            "custom_components.ocea_smart_building.OCEADataUpdateCoordinator"
        ) as coordinator_class,
    ):
        coordinator_class.return_value.async_config_entry_first_refresh.side_effect = (
            RuntimeError("refresh failed")
        )

        with pytest.raises(RuntimeError, match="refresh failed"):
            await async_setup_entry(hass, entry)

    assert client_class.call_args.kwargs["session"].closed


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_setup_detaches_session_when_cancelled(hass: HomeAssistant) -> None:
    """Cancellation during first refresh releases the isolated session."""
    entry = _account_entry(local_id="local-123")
    entry.add_to_hass(hass)
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True, **{"return_value.get_resident.return_value": _resident_for(entry),
              "return_value.get_dwelling_details.side_effect": dwelling_details}) as client_class,
        patch("custom_components.ocea_smart_building.OCEADataUpdateCoordinator", autospec=True,
              **{"return_value.data": None}) as coordinator_class,
    ):
        coordinator_class.return_value.async_config_entry_first_refresh.side_effect = asyncio.CancelledError
        with pytest.raises(asyncio.CancelledError):
            await async_setup_entry(hass, entry)
    assert client_class.call_args.kwargs["session"].closed


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_setup_detaches_session_when_platform_setup_fails(
    hass: HomeAssistant,
) -> None:
    """A platform setup error also releases the session."""
    entry = _account_entry(local_id="local-123")
    entry.add_to_hass(hass)
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True, **{"return_value.get_resident.return_value": _resident_for(entry),
              "return_value.get_dwelling_details.side_effect": dwelling_details}) as client_class,
        patch("custom_components.ocea_smart_building.OCEADataUpdateCoordinator", autospec=True,
              **{"return_value.data": None}),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            new_callable=AsyncMock,
            side_effect=RuntimeError("platform setup failed"),
        ),
        pytest.raises(RuntimeError, match="platform setup failed"),
    ):
        await async_setup_entry(hass, entry)
    assert client_class.call_args.kwargs["session"].closed


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_session_is_detached_after_entry_unload(hass: HomeAssistant) -> None:
    """The isolated session is alive during setup and detached after unload."""
    entry = _account_entry(local_id="local-123")
    entry.add_to_hass(hass)
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True, **{"return_value.get_resident.return_value": _resident_for(entry),
              "return_value.get_dwelling_details.side_effect": dwelling_details}) as client_class,
        patch("custom_components.ocea_smart_building.OCEADataUpdateCoordinator", autospec=True,
              **{"return_value.data": None}),
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
        patch.object(hass.config_entries, "async_forward_entry_setups", new_callable=AsyncMock),
        patch.object(hass.config_entries, "async_unload_platforms", new_callable=AsyncMock, return_value=True),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        session = client_class.call_args.kwargs["session"]
        url = URL("https://login.example.test/")
        session.cookie_jar.update_cookies({"csrf": "test=="}, response_url=url)
        assert session.cookie_jar.filter_cookies(url)["csrf"].coded_value == "test=="
        assert not session.closed
        assert await hass.config_entries.async_unload(entry.entry_id)
        assert session.closed


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_unload_removes_sensor_update_listener(hass: HomeAssistant) -> None:
    """The dynamic sensor listener is removed with the config entry."""
    entry = _account_entry(local_id="local-123")
    entry.add_to_hass(hass)
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True, **{"return_value.get_resident.return_value": _resident_for(entry),
              "return_value.get_dwelling_details.side_effect": dwelling_details}) as client,
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        client.return_value.get_pds.return_value = [
            OCEAPdsData.from_api({"id": "pds-1", "code": "pds-1", "fluide": "EauFroide"})
        ]
        client.return_value.get_appareils.return_value = []
        client.return_value.get_consumptions.return_value = [
            OCEADashboardData.from_api({"fluide": "EauFroide", "valeur": "1"})
        ]
        client.return_value.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api(
            {"consommations": []}
        )

        assert await hass.config_entries.async_setup(entry.entry_id)
        coordinator = next(iter(entry.runtime_data.dwellings.values())).coordinator
        registry = er.async_get(hass)
        assert not any(
            entity.unique_id.endswith("_fuite")
            for entity in er.async_entries_for_config_entry(registry, entry.entry_id)
        )
        data = coordinator.data
        reading = data.meters["pds-1"]
        coordinator.async_set_updated_data(
            replace(data, meters={"pds-1": replace(reading, estimated_leak=Decimal("0.1"))})
        )
        await hass.async_block_till_done()
        assert any(
            entity.unique_id.endswith("_fuite")
            for entity in er.async_entries_for_config_entry(registry, entry.entry_id)
        )
        assert await hass.config_entries.async_unload(entry.entry_id)
        assert not coordinator._listeners
