"""Tests for integration setup lifecycle."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from types import MappingProxyType
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from attrs import fields
from homeassistant.components.recorder import Recorder
from homeassistant.components.recorder.history import get_significant_states
from homeassistant.components.recorder.statistics import (
    StatisticMeanType,
    async_import_statistics,
    statistics_during_period,
)
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigEntryDisabler,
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
    _async_resolve_legacy_identity,
    _async_update_listener,
    async_migrate_entry,
    async_remove_entry,
    async_setup_entry,
)
from custom_components.ocea_smart_building.const import (
    CONF_IDENTITY_MIGRATION,
    CONF_KNOWN_LOCAL_IDS,
    CONF_LOCAL_ID,
    DOMAIN,
    MIGRATION_AWAITING_RESTART,
    MIGRATION_PENDING,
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
    OCEAResident,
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


async def test_migrate_published_entry_preserves_registry_and_repeats(
    hass: HomeAssistant, real_recorder: Recorder,
) -> None:
    """Keep the original entry and its registries while resolving the resident."""
    resident_id = "7bb10000-0000-4000-8000-000000000001"
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        unique_id="resident@example.com",
        data={
            CONF_LOCAL_ID: "local",
            CONF_EMAIL: "resident@example.com",
            CONF_PASSWORD: "synthetic",
            "hidden": "preserved",
        },
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    devices = dr.async_get(hass)
    device = devices.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "meter")}
    )
    entity = registry.async_get_or_create(
        "sensor", DOMAIN, "meter", config_entry=entry, device_id=device.id
    )
    entity = registry.async_update_entity(
        entity.entity_id, name="Custom name", icon="mdi:water"
    )
    start = dt_util.utcnow() - timedelta(minutes=1)
    stats_start = dt_util.utcnow().replace(
        minute=0, second=0, microsecond=0
    ) - timedelta(hours=5)
    async_import_statistics(
        hass,
        {
            "has_sum": True,
            "mean_type": StatisticMeanType.NONE,
            "name": None,
            "source": "recorder",
            "statistic_id": entity.entity_id,
            "unit_class": "energy",
            "unit_of_measurement": "kWh",
        },
        [{"start": stats_start, "sum": 42.0}],
    )
    hass.states.async_set(entity.entity_id, "42")
    await hass.async_block_till_done()
    await real_recorder.async_block_till_done()

    def history():
        return get_significant_states(
            hass, start, entity_ids=[entity.entity_id], significant_changes_only=False
        )

    def statistics():
        return statistics_during_period(
            hass, stats_start, None, {entity.entity_id}, "hour", None, {"sum"}
        )

    before_history = await real_recorder.async_add_executor_job(history)
    before_stats = await real_recorder.async_add_executor_job(statistics)
    assert [state.state for state in before_history[entity.entity_id]] == ["42"]
    assert before_stats[entity.entity_id][0]["sum"] == 42.0
    client = MagicMock()
    client.validate_credentials = AsyncMock()
    client.get_resident = AsyncMock(
        return_value=OCEAResident(name="Synthetic", dwellings=(), resident_id=resident_id)
    )

    assert await async_migrate_entry(hass, entry)
    assert entry.data[CONF_IDENTITY_MIGRATION] == MIGRATION_PENDING
    original_entry_id = entry.entry_id
    await _async_resolve_legacy_identity(hass, entry, client)
    assert entry.entry_id == original_entry_id
    assert entry.unique_id == resident_id
    assert entry.data["hidden"] == "preserved"
    assert entry.data[CONF_IDENTITY_MIGRATION] == MIGRATION_AWAITING_RESTART
    subentry = next(iter(entry.subentries.values()))
    migrated = registry.async_get(entity.entity_id)
    assert migrated.unique_id == entity.unique_id
    assert migrated.name == entity.name
    assert migrated.device_id == device.id
    assert migrated.config_subentry_id == subentry.subentry_id
    for attribute in fields(type(entity)):
        if attribute.name not in {"config_subentry_id", "modified_at"}:
            assert getattr(migrated, attribute.name) == getattr(entity, attribute.name)
    assert devices.async_get(device.id).config_entries_subentries[entry.entry_id] == {
        subentry.subentry_id
    }
    await _async_resolve_legacy_identity(hass, entry, client)
    assert len(entry.subentries) == 1
    assert entry.data[CONF_IDENTITY_MIGRATION] == MIGRATION_AWAITING_RESTART
    await hass.async_block_till_done()
    await real_recorder.async_block_till_done()
    after_history = await real_recorder.async_add_executor_job(history)
    assert [state.state for state in after_history[entity.entity_id]] == ["42"]
    assert await real_recorder.async_add_executor_job(statistics) == before_stats


async def test_migration_stops_if_subentry_deleted_during_journal_write(
    hass: HomeAssistant,
) -> None:
    """Do not transfer registries after a concurrent subentry deletion."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        unique_id="resident@example.com",
        data={
            CONF_LOCAL_ID: "local",
            CONF_EMAIL: "resident@example.com",
            CONF_PASSWORD: "synthetic",
        },
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    entity = registry.async_get_or_create("sensor", DOMAIN, "meter", config_entry=entry)
    client = MagicMock()
    client.validate_credentials = AsyncMock()
    client.get_resident = AsyncMock(
        return_value=OCEAResident(
            name="Synthetic",
            dwellings=(),
            resident_id="7bb10000-0000-4000-8000-000000000001",
        )
    )
    await async_migrate_entry(hass, entry)
    original_save = Store.async_save
    saves = 0

    async def save_then_delete(store: Store, data: object) -> None:
        nonlocal saves
        await original_save(store, data)
        saves += 1
        if saves == 2:
            subentry_id = next(iter(entry.subentries))
            hass.config_entries.async_remove_subentry(entry, subentry_id)

    with (
        patch.object(Store, "async_save", save_then_delete),
        pytest.raises(ConfigEntryError),
    ):
        await _async_resolve_legacy_identity(hass, entry, client)
    assert entry.unique_id == "resident@example.com"
    assert not entry.subentries
    assert registry.async_get(entity.entity_id).config_subentry_id is None


async def test_migration_rechecks_collision_after_journal_write(hass: HomeAssistant) -> None:
    """Do not reindex the entry if another entry acquired the resident identity."""
    resident_id = "7bb10000-0000-4000-8000-000000000001"
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        unique_id="resident@example.com",
        data={
            CONF_LOCAL_ID: "local",
            CONF_EMAIL: "resident@example.com",
            CONF_PASSWORD: "synthetic",
        },
    )
    entry.add_to_hass(hass)
    client = MagicMock()
    client.validate_credentials = AsyncMock()
    client.get_resident = AsyncMock(
        return_value=OCEAResident(name="Synthetic", dwellings=(), resident_id=resident_id)
    )
    await async_migrate_entry(hass, entry)
    original_save = Store.async_save
    saves = 0

    async def save_then_add_collision(store: Store, data: object) -> None:
        nonlocal saves
        await original_save(store, data)
        saves += 1
        if saves == 2:
            MockConfigEntry(domain=DOMAIN, version=3, unique_id=resident_id).add_to_hass(hass)

    with (
        patch.object(Store, "async_save", save_then_add_collision),
        pytest.raises(ConfigEntryError),
    ):
        await _async_resolve_legacy_identity(hass, entry, client)
    assert entry.unique_id == "resident@example.com"
    assert hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, resident_id) is not entry


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (OCEAAuthError("invalid"), ConfigEntryAuthFailed),
        (OCEAApiError("unauthorized", status=401), ConfigEntryAuthFailed),
        (OCEAApiError("temporary", status=500), ConfigEntryNotReady),
        (TimeoutError(), ConfigEntryNotReady),
        (OCEAApiError("forbidden", status=403), ConfigEntryError),
    ],
)
async def test_legacy_identity_errors_preserve_entry_and_allow_retry(
    hass: HomeAssistant, failure: Exception, expected: type[Exception]
) -> None:
    """Keep the original entry and registries intact when authentication fails."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        unique_id="resident@example.com",
        data={
            CONF_LOCAL_ID: "local",
            CONF_EMAIL: "resident@example.com",
            CONF_PASSWORD: "synthetic",
            "hidden": "preserved",
        },
    )
    entry.add_to_hass(hass)
    await async_migrate_entry(hass, entry)
    original_data = dict(entry.data)
    client = MagicMock()
    client.validate_credentials = AsyncMock(side_effect=failure)
    with pytest.raises(expected):
        await _async_resolve_legacy_identity(hass, entry, client)
    assert dict(entry.data) == original_data
    assert entry.unique_id == "resident@example.com"
    assert not entry.subentries

    client.validate_credentials.side_effect = None
    client.get_resident = AsyncMock(
        return_value=OCEAResident(
            name="Synthetic",
            dwellings=(),
            resident_id="7bb10000-0000-4000-8000-000000000001",
        )
    )
    await _async_resolve_legacy_identity(hass, entry, client)
    assert entry.data["hidden"] == "preserved"


@pytest.mark.parametrize(
    ("resident_data", "message"),
    [
        ({}, "missing"),
        ({"id": None}, "null"),
        ({"id": ""}, "Invalid"),
        ({"id": 123}, "Invalid"),
    ],
)
async def test_legacy_identity_invalid_response_is_explicit(
    hass: HomeAssistant, resident_data: dict[str, object], message: str
) -> None:
    """Distinguish absent, null, empty and non-string identifiers."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        unique_id="resident@example.com",
        data={
            CONF_LOCAL_ID: "local",
            CONF_EMAIL: "resident@example.com",
            CONF_PASSWORD: "synthetic",
        },
    )
    entry.add_to_hass(hass)
    await async_migrate_entry(hass, entry)
    client = MagicMock()
    client.validate_credentials = AsyncMock()

    async def get_resident():
        return OCEAResident.from_api({"resident": resident_data})

    client.get_resident = get_resident
    with pytest.raises(ConfigEntryError, match=message):
        await _async_resolve_legacy_identity(hass, entry, client)
    assert entry.unique_id == "resident@example.com"
    assert not entry.subentries
    assert entry.data[CONF_IDENTITY_MIGRATION] == MIGRATION_PENDING


async def test_failed_migration_journal_write_preserves_entry(hass: HomeAssistant) -> None:
    """Never start registry changes when writing the journal fails."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        unique_id="resident@example.com",
        data={
            CONF_LOCAL_ID: "local",
            CONF_EMAIL: "resident@example.com",
            CONF_PASSWORD: "synthetic",
        },
    )
    entry.add_to_hass(hass)
    await async_migrate_entry(hass, entry)
    client = MagicMock()
    client.validate_credentials = AsyncMock()
    client.get_resident = AsyncMock(
        return_value=OCEAResident(
            name="Synthetic",
            dwellings=(),
            resident_id="7bb10000-0000-4000-8000-000000000001",
        )
    )
    with (
        patch.object(Store, "async_save", side_effect=OSError("disk unavailable")),
        pytest.raises(OSError),
    ):
        await _async_resolve_legacy_identity(hass, entry, client)
    assert entry.unique_id == "resident@example.com"
    assert not entry.subentries
    assert entry.data[CONF_IDENTITY_MIGRATION] == MIGRATION_PENDING


async def test_disabled_legacy_entry_does_not_block_other_migration(hass: HomeAssistant) -> None:
    """An unloaded disabled entry still blocks new accounts, not enabled migrations."""
    disabled = MockConfigEntry(
        domain=DOMAIN,
        entry_id="a",
        version=1,
        disabled_by=ConfigEntryDisabler.USER,
        unique_id="disabled@example.com",
        data={CONF_EMAIL: "disabled@example.com", CONF_LOCAL_ID: "other"},
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="b",
        version=1,
        unique_id="resident@example.com",
        data={
            CONF_LOCAL_ID: "local",
            CONF_EMAIL: "resident@example.com",
            CONF_PASSWORD: "synthetic",
        },
    )
    disabled.add_to_hass(hass)
    entry.add_to_hass(hass)
    await async_migrate_entry(hass, entry)
    client = MagicMock()
    client.validate_credentials = AsyncMock()
    client.get_resident = AsyncMock(
        return_value=OCEAResident(
            name="Synthetic",
            dwellings=(),
            resident_id="7bb10000-0000-4000-8000-000000000001",
        )
    )
    await _async_resolve_legacy_identity(hass, entry, client)
    assert entry.unique_id == "7bb10000-0000-4000-8000-000000000001"
    assert disabled.version == 1
    assert disabled.unique_id == "disabled@example.com"


async def test_simultaneous_legacy_migrations_do_not_merge(hass: HomeAssistant) -> None:
    """Serialize identity resolution so a collision is detected before mutation."""
    entries = [
        MockConfigEntry(
            domain=DOMAIN,
            version=1,
            unique_id=f"resident-{index}@example.com",
            data={
                CONF_LOCAL_ID: f"local-{index}",
                CONF_EMAIL: f"resident-{index}@example.com",
                CONF_PASSWORD: "synthetic",
            },
        )
        for index in range(2)
    ]
    for entry in entries:
        entry.add_to_hass(hass)
        assert await async_migrate_entry(hass, entry)
    started = asyncio.Event()
    release = asyncio.Event()
    client = MagicMock()
    client.validate_credentials = AsyncMock()

    async def get_resident():
        started.set()
        await release.wait()
        return OCEAResident(
            name="Synthetic",
            dwellings=(),
            resident_id="7bb10000-0000-4000-8000-000000000001",
        )

    client.get_resident = get_resident
    first = asyncio.create_task(_async_resolve_legacy_identity(hass, entries[0], client))
    await started.wait()
    second = asyncio.create_task(_async_resolve_legacy_identity(hass, entries[1], client))
    release.set()
    assert await first is None
    with pytest.raises(ConfigEntryError, match="another entry"):
        await second
    assert entries[0].unique_id == "7bb10000-0000-4000-8000-000000000001"
    assert entries[1].unique_id == "resident-1@example.com"
    assert not entries[1].subentries
    assert len(hass.config_entries.async_entries(DOMAIN)) == 2


async def test_migrate_entry_preserves_data_and_identity(hass: HomeAssistant) -> None:
    """Keep the original data untouched until identity has been resolved."""
    data = {
        CONF_LOCAL_ID: "local-123",
        CONF_EMAIL: "resident@example.com",
        CONF_PASSWORD: "secret",
        "hidden": "value",
    }
    entry = MockConfigEntry(
        domain=DOMAIN, version=1, unique_id="resident@example.com", data=data
    )
    entry.add_to_hass(hass)
    entry_id = entry.entry_id
    legacy_history = {"meters": {"existing": {"cursor": "2024-01-01"}}}
    await history_store(hass, entry_id).async_save(legacy_history)

    assert await async_migrate_entry(hass, entry)
    assert entry.unique_id == "resident@example.com"
    assert entry.version == 3
    assert entry.entry_id == entry_id
    assert dict(entry.data) == {**data, CONF_IDENTITY_MIGRATION: MIGRATION_PENDING}
    assert not entry.subentries
    assert await history_store(hass, entry_id).async_load() == legacy_history


async def test_migrate_entry_rejects_unpublished_version(hass: HomeAssistant) -> None:
    """Do not migrate an unsupported development entry."""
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
    """A resident collision never merges or alters either entry."""
    resident_id = "7bb10000-0000-4000-8000-000000000001"
    first = MockConfigEntry(
        domain=DOMAIN, version=3, unique_id=resident_id,
        data={CONF_EMAIL: "first@example.com"},
    )
    second = MockConfigEntry(
        domain=DOMAIN, version=1, unique_id="second@example.com",
        data={CONF_EMAIL: "second@example.com", CONF_PASSWORD: "synthetic", CONF_LOCAL_ID: "local-b"},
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
    client = MagicMock()
    client.validate_credentials = AsyncMock()
    client.get_resident = AsyncMock(
        return_value=OCEAResident(name="Synthetic", dwellings=(), resident_id=resident_id)
    )
    assert await async_migrate_entry(hass, second)
    for _ in range(2):
        with pytest.raises(ConfigEntryError):
            await _async_resolve_legacy_identity(hass, second, client)
        assert registry.async_get(entity.entity_id).config_entry_id == second.entry_id
        assert device_registry.async_get(device.id).config_entries == {second.entry_id}
        assert not first.subentries and not second.subentries
        assert second.unique_id == "second@example.com"
        assert await history_store(hass, second.entry_id).async_load() == cache


async def test_unsupported_version_preserves_caches(hass: HomeAssistant) -> None:
    """Rejecting an unpublished version leaves both caches unchanged."""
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
        version=1,
        unique_id="other@example.com",
        data={
            CONF_EMAIL: "other@example.com",
            CONF_PASSWORD: "synthetic",
            CONF_LOCAL_ID: "local",
        },
    )
    entry.add_to_hass(hass)
    source = {"meters": {"legacy": {}}}
    await history_store(hass, entry.entry_id).async_save(source)

    client = MagicMock()
    client.validate_credentials = AsyncMock()
    client.get_resident = AsyncMock(
        return_value=OCEAResident(
            name="Synthetic",
            dwellings=(),
            resident_id="7bb10000-0000-4000-8000-000000000001",
        )
    )
    assert await async_migrate_entry(hass, entry)
    with pytest.raises(ConfigEntryError):
        await _async_resolve_legacy_identity(hass, entry, client)
    assert not entry.subentries
    assert entry.unique_id == "other@example.com"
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
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True),
        patch(
            "custom_components.ocea_smart_building.OCEADataUpdateCoordinator",
            autospec=True,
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
        unique_id="7bb10000-0000-4000-8000-000000000001",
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
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True),
        patch(
            "custom_components.ocea_smart_building.OCEADataUpdateCoordinator", autospec=True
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
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True),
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
@pytest.mark.parametrize("failures_before_success", [1, 3])
async def test_failed_dwelling_recovers_and_creates_entities(
    hass: HomeAssistant, freezer, caplog: pytest.LogCaptureFixture, failures_before_success: int
) -> None:
    """A first discovery failure must not stop another dwelling or prevent later recovery."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        unique_id="7bb10000-0000-4000-8000-000000000001",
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

    async def get_pds(local_id: str):
        if failures.get(local_id, 0):
            failures[local_id] -= 1
            raise OCEAApiError("temporary", status=500)
        return [OCEAPdsData.from_api({"id": f"pds-{local_id}", "fluide": "EauFroide"})]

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
            if record.name == "custom_components.ocea_smart_building"
        ]
        assert any("Unable to initialize an OCEA dwelling" in message for message in warnings)
        assert all(
            sensitive not in message
            for message in warnings
            for sensitive in ("local-a", dwelling.subentry_id, "resident@example.com", "synthetic")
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
            assert entry.runtime_data is runtime
            if remaining < failures_before_success - 1:
                assert registry.async_get_entity_id("binary_sensor", DOMAIN, first_unique) is None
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
        client.return_value.get_resident.return_value = OCEAResident(
            name="Synthetic",
            dwellings=(),
            resident_id="7bb10000-0000-4000-8000-000000000001",
        )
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
            assert entry.unique_id == "7bb10000-0000-4000-8000-000000000001"
            assert dict(entry.data) == {
                CONF_EMAIL: "resident@example.com",
                CONF_PASSWORD: "secret",
                CONF_LOCAL_ID: "local",
                CONF_IDENTITY_MIGRATION: MIGRATION_AWAITING_RESTART,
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
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True),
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
        unique_id="7bb10000-0000-4000-8000-000000000001",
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
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True) as client_class,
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
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True) as client_class,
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
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True) as client_class,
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
        patch("custom_components.ocea_smart_building.OCEAApiClient", autospec=True) as client_class,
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
