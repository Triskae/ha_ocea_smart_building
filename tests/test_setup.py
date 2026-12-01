"""Tests for integration setup lifecycle."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from decimal import Decimal
from types import MappingProxyType
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState, ConfigSubentry
from homeassistant.const import (
    CONF_EMAIL,
    CONF_PASSWORD,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry
from yarl import URL

from custom_components.ocea_smart_building import (
    PLATFORMS,
    async_migrate_entry,
    async_remove_entry,
    async_setup_entry,
)
from custom_components.ocea_smart_building.const import (
    CONF_KNOWN_LOCAL_IDS,
    CONF_LOCAL_ID,
    DOMAIN,
    SUBENTRY_TYPE_DWELLING,
    account_unique_id,
)
from custom_components.ocea_smart_building.history import (
    history_storage_key,
    history_store,
)
from custom_components.ocea_smart_building.ocea import OCEAApiError, OCEAAuthError
from custom_components.ocea_smart_building.ocea.models import (
    OCEAConsumptionSeries,
    OCEADashboardData,
    OCEAPdsData,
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
        unique_id=account_unique_id(email),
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


async def test_migrate_entry_preserves_data_and_identity(hass: HomeAssistant) -> None:
    """Migrate a legacy dwelling into an account parent and subentry."""
    data = {
        CONF_LOCAL_ID: "local-123",
        CONF_EMAIL: "resident@example.com",
        CONF_PASSWORD: "secret",
        "hidden": "value",
    }
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id="local-123", data=data
    )
    entry.add_to_hass(hass)
    entry_id = entry.entry_id
    legacy_history = {"meters": {"existing": {"cursor": "2024-01-01"}}}
    await history_store(hass, entry_id).async_save(legacy_history)

    assert await async_migrate_entry(hass, entry)
    assert entry.unique_id == account_unique_id("resident@example.com")
    assert entry.version == 3
    assert entry.entry_id == entry_id
    assert dict(entry.data) == {
        CONF_EMAIL: "resident@example.com",
        CONF_PASSWORD: "secret",
        "hidden": "value",
    }
    assert len(entry.subentries) == 1
    subentry = next(iter(entry.subentries.values()))
    assert subentry.data[CONF_LOCAL_ID] == "local-123"
    assert subentry.unique_id == "local-123"
    assert (
        await history_store(hass, history_storage_key("local-123")).async_load()
        == legacy_history
    )
    assert await history_store(hass, entry_id).async_load() is None


async def test_migrate_entry_rejects_duplicate_dwelling(hass: HomeAssistant) -> None:
    """Do not overwrite another entry for the same dwelling."""
    existing = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        unique_id=account_unique_id("resident@example.com"),
        data={CONF_EMAIL: "resident@example.com"},
        subentries_data=[
            {
                "data": {CONF_LOCAL_ID: "local-123"},
                "subentry_type": SUBENTRY_TYPE_DWELLING,
                "title": "Logement 1",
                "unique_id": "local-123",
            }
        ],
    )
    existing.add_to_hass(hass)
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id="local-123",
        data={CONF_EMAIL: "resident@example.com", CONF_LOCAL_ID: "local-123"},
    )
    entry.add_to_hass(hass)

    assert not await async_migrate_entry(hass, entry)
    assert entry.version == 2
    assert entry.unique_id == "local-123"
    assert entry.data[CONF_LOCAL_ID] == "local-123"


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_migrate_multiple_entries_and_retry(hass: HomeAssistant) -> None:
    """Transfer a second legacy dwelling without losing its registries or cache."""
    email = "resident@example.com"
    first = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id="local-a",
        data={CONF_EMAIL: email, CONF_PASSWORD: "secret", CONF_LOCAL_ID: "local-a"},
    )
    second = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id="local-b",
        data={CONF_EMAIL: email, CONF_PASSWORD: "secret", CONF_LOCAL_ID: "local-b"},
    )
    first.add_to_hass(hass)
    second.add_to_hass(hass)
    cache = {"meters": {"existing": {"cursor": "2024-01-01"}}}
    await history_store(hass, second.entry_id).async_save(cache)
    device_registry = dr.async_get(hass)
    device = device_registry.async_get_or_create(
        config_entry_id=second.entry_id,
        identifiers={(DOMAIN, "local-b_pds")},
    )
    registry = er.async_get(hass)
    entity = registry.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{DOMAIN}_local-b_pds_fuite_detectee",
        config_entry=second,
        device_id=device.id,
    )
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True) as client,
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        client.return_value.get_pds.return_value = []
        client.return_value.get_appareils.return_value = []
        client.return_value.get_consumptions.return_value = []
        await hass.config_entries.async_setup(first.entry_id)
        await hass.async_block_till_done()
        if second.state is ConfigEntryState.NOT_LOADED:
            assert not await hass.config_entries.async_setup(second.entry_id)
            await hass.async_block_till_done()

        assert second.state is ConfigEntryState.MIGRATION_ERROR
        assert first.state is ConfigEntryState.LOADED
        assert {item.data[CONF_LOCAL_ID] for item in first.subentries.values()} == {
            "local-a",
            "local-b",
        }
        subentry = next(
            item for item in first.subentries.values() if item.data[CONF_LOCAL_ID] == "local-b"
        )
        migrated_entity = registry.async_get(entity.entity_id)
        assert migrated_entity.unique_id == entity.unique_id
        assert migrated_entity.config_entry_id == first.entry_id
        assert migrated_entity.config_subentry_id == subentry.subentry_id
        migrated_device = device_registry.async_get(device.id)
        assert migrated_device.config_entries == {first.entry_id}
        assert migrated_device.config_entries_subentries[first.entry_id] == {
            subentry.subentry_id
        }
        assert await history_store(hass, history_storage_key("local-b")).async_load() == cache
        assert await history_store(hass, second.entry_id).async_load() is None
        assert not await async_migrate_entry(hass, second)
        assert len(first.subentries) == 2
        assert len(first.runtime_data.dwellings) == 2
        assert await hass.config_entries.async_unload(first.entry_id)


async def test_migration_preserves_different_destination_cache(hass: HomeAssistant) -> None:
    """A conflicting cache must not be overwritten or discarded."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id="local",
        data={CONF_EMAIL: "resident@example.com", CONF_LOCAL_ID: "local"},
    )
    entry.add_to_hass(hass)
    source = {"meters": {"legacy": {}}}
    destination = {"meters": {"existing": {}}}
    await history_store(hass, entry.entry_id).async_save(source)
    await history_store(hass, history_storage_key("local")).async_save(destination)

    assert not await async_migrate_entry(hass, entry)
    assert entry.version == 2
    assert not entry.subentries
    assert await history_store(hass, entry.entry_id).async_load() == source
    assert await history_store(hass, history_storage_key("local")).async_load() == destination


async def test_migration_does_not_transfer_another_accounts_dwelling(
    hass: HomeAssistant,
) -> None:
    """A globally identified dwelling already configured by another account stays intact."""
    owner = _account_entry(email="owner@example.com")
    owner.add_to_hass(hass)
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id="local",
        data={CONF_EMAIL: "other@example.com", CONF_LOCAL_ID: "local"},
    )
    entry.add_to_hass(hass)
    source = {"meters": {"legacy": {}}}
    await history_store(hass, entry.entry_id).async_save(source)

    assert not await async_migrate_entry(hass, entry)
    assert not entry.subentries
    assert len(owner.subentries) == 1
    assert await history_store(hass, entry.entry_id).async_load() == source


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
        patch("custom_components.ocea_smart_building.OCEAApiClient"),
        patch(
            "custom_components.ocea_smart_building.OCEADataUpdateCoordinator",
            autospec=True,
        ) as coordinator_class,
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        coordinator_class.return_value.async_config_entry_first_refresh = AsyncMock()
        assert await hass.config_entries.async_setup(entry.entry_id)
        assert await hass.config_entries.async_unload(entry.entry_id)

        subentry_id = next(iter(entry.subentries))
        assert hass.config_entries.async_remove_subentry(entry, subentry_id)
        await hass.async_block_till_done()

    assert await history_store(hass, history_storage_key("local")).async_load() is None


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_one_dwelling_refresh_failure_does_not_block_other(
    hass: HomeAssistant,
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        unique_id=account_unique_id("resident@example.com"),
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
        patch("custom_components.ocea_smart_building.OCEAApiClient"),
        patch(
            "custom_components.ocea_smart_building.OCEADataUpdateCoordinator",
            autospec=True,
        ) as coordinator_class,
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        coordinators = [MagicMock(), MagicMock()]
        coordinators[0].async_config_entry_first_refresh = AsyncMock(
            side_effect=OCEAApiError("forbidden", status=403)
        )
        coordinators[1].async_config_entry_first_refresh = AsyncMock()
        coordinator_class.side_effect = coordinators
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert len(entry.runtime_data.dwellings) == 2
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_parent_remains_loaded_when_last_dwelling_is_removed(
    hass: HomeAssistant,
) -> None:
    """A parent with zero dwellings stays loaded and can accept a new subentry."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    client = AsyncMock()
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
async def test_migration_and_reload_preserve_leaks_without_restoring_consumption(
    hass: HomeAssistant,
) -> None:
    """Migrate an existing registry and keep only the leak entities active."""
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
    leak = registry.async_get_or_create(
        "sensor", DOMAIN, f"{DOMAIN}_local_pds-1_fuite", config_entry=entry
    )
    leak_binary = registry.async_get_or_create(
        "binary_sensor", DOMAIN, f"{DOMAIN}_local_pds-1_fuite_detectee", config_entry=entry
    )

    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True) as client,
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        client.return_value.get_pds.return_value = [
            OCEAPdsData.from_api({"id": "pds-1", "fluide": "EauFroide"})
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
            assert entry.version == 3
            assert entry.unique_id == account_unique_id("resident@example.com")
            assert dict(entry.data) == {
                CONF_EMAIL: "resident@example.com",
                CONF_PASSWORD: "secret",
                CONF_KNOWN_LOCAL_IDS: ["local"],
                "hidden": "value",
            }
            assert hass.states.get(leak.entity_id).state == "0.01"
            assert hass.states.get(leak_binary.entity_id).state == "on"
            for old in old_entities:
                state = hass.states.get(old.entity_id)
                assert state is None or state.state == "unavailable"
                assert registry.async_get(old.entity_id) is not None
            assert await hass.config_entries.async_unload(entry.entry_id)


async def test_removing_entry_removes_cached_history(hass: HomeAssistant) -> None:
    """Removing an entry removes its cache, not Recorder statistics."""
    entry = MockConfigEntry(domain=DOMAIN)
    await history_store(hass, entry.entry_id).async_save({"meters": {}})
    await async_remove_entry(hass, entry)
    assert await history_store(hass, entry.entry_id).async_load() is None


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_unload_cancels_history_task(hass: HomeAssistant) -> None:
    """An ongoing history request is cancelled before unloading the entry."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def blocked_resident() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    with patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True) as client:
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
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True) as client,
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
        caplog.at_level(logging.INFO, logger="custom_components.ocea_smart_building.coordinator"),
    ):
        api = client.return_value
        api.get_pds.return_value = [
            OCEAPdsData.from_api({"id": pds_id, "fluide": "EauFroide"})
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


@pytest.mark.parametrize("method", ["get_pds", "get_consumptions", "get_pds_consumption"])
@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_auth_failure_during_setup_or_update_starts_reauth(
    hass: HomeAssistant, method: str
) -> None:
    """Authentication failures during discovery and updates start reauthentication."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True) as client,
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        api = client.return_value
        api.get_pds.return_value = [OCEAPdsData.from_api({"id": "pds", "fluide": "EauFroide"})]
        api.get_appareils.return_value = []
        api.get_consumptions.return_value = []
        api.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({"consommations": []})
        if method == "get_pds":
            api.get_pds.side_effect = OCEAAuthError("API authentication failed: HTTP 401")
            assert not await hass.config_entries.async_setup(entry.entry_id)
        else:
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
            getattr(api, method).side_effect = OCEAAuthError("API authentication failed: HTTP 401")
            await next(iter(entry.runtime_data.dwellings.values())).coordinator.async_refresh()
        await hass.async_block_till_done()
        flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        assert any(
            flow["context"]["source"] == SOURCE_REAUTH
            and flow["context"]["entry_id"] == entry.entry_id
            for flow in flows
        )
        if method != "get_pds":
            assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_setup_keeps_only_water_leak_entities(
    hass: HomeAssistant,
) -> None:
    """Water leaks remain entities, while CETC cannot create leak entities."""
    entry = _account_entry()
    entry.add_to_hass(hass)
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True) as client,
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        client.return_value.get_pds.return_value = [
            OCEAPdsData.from_api({"id": "pds-1", "fluide": "EauFroide"}),
            OCEAPdsData.from_api({"id": "pds-2", "fluide": "Cetc"}),
            OCEAPdsData.from_api({"id": "pds-3", "fluide": "CETC"}),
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
        patch("custom_components.ocea_smart_building.OCEAApiClient"),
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
        assert await async_setup_entry(hass, entry)

    dwelling = next(iter(entry.runtime_data.dwellings.values()))
    assert dwelling.coordinator is coordinator_class.return_value
    assert dwelling.local_id == "local-123"
    assert coordinator_class.call_args.args[3] == "local-123"
    forward_entry_setups.assert_awaited_once_with(entry, PLATFORMS)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_setup_closes_client_when_first_refresh_fails(
    hass: HomeAssistant,
) -> None:
    """Test a failed initial refresh does not leak the HTTP session."""
    entry = _account_entry(local_id="local-123")
    entry.add_to_hass(hass)

    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient") as client_class,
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
        patch("custom_components.ocea_smart_building.OCEAApiClient") as client_class,
        patch("custom_components.ocea_smart_building.OCEADataUpdateCoordinator", autospec=True) as coordinator_class,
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
        patch("custom_components.ocea_smart_building.OCEAApiClient") as client_class,
        patch("custom_components.ocea_smart_building.OCEADataUpdateCoordinator", autospec=True),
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
        patch("custom_components.ocea_smart_building.OCEAApiClient") as client_class,
        patch("custom_components.ocea_smart_building.OCEADataUpdateCoordinator", autospec=True),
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
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True) as client,
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
    ):
        client.return_value.get_pds.return_value = [
            OCEAPdsData.from_api({"id": "pds-1", "fluide": "EauFroide"})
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
