"""Persistence and restart tests for the published-entry migration."""

import os
import subprocess
import sys
from contextlib import asynccontextmanager
from itertools import permutations, product
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_test_home_assistant,
)

from custom_components.ocea_smart_building import (
    _async_resolve_legacy_identity,
    async_migrate_entry,
)
from custom_components.ocea_smart_building.const import (
    CONF_IDENTITY_MIGRATION,
    CONF_LOCAL_ID,
    DOMAIN,
)
from custom_components.ocea_smart_building.ocea.models import OCEAResident

RESIDENT_ID = "7bb10000-0000-4000-8000-000000000001"
_PROCESS_STAGE = "OCEA_TEST_MIGRATION_PROCESS_STAGE"
_PROCESS_DIRECTORY = "OCEA_TEST_MIGRATION_PROCESS_DIRECTORY"


@asynccontextmanager
async def restarted_hass(config_dir: Path):
    """Load real entry and registry stores as a new Home Assistant instance."""
    async with async_test_home_assistant(
        config_dir=str(config_dir), load_registries=False, initial_state=CoreState.not_running
    ) as hass:
        dr.async_setup(hass)
        await hass.config_entries.async_initialize()
        await dr.async_load(hass)
        await er.async_load(hass)
        await ir.async_load(hass)
        hass.set_state(CoreState.running)
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        await hass.async_block_till_done()
        try:
            yield hass
        finally:
            await hass.async_stop(force=True)


def client():
    """Return a synthetic authenticated OCEA client."""
    result = MagicMock()
    result.validate_credentials = AsyncMock()
    result.get_resident = AsyncMock(
        return_value=OCEAResident(name="Synthetic", dwellings=(), resident_id=RESIDENT_ID)
    )
    return result


def test_migration_across_separate_processes(tmp_path: Path) -> None:
    """Verify persisted migration state with a new interpreter for each restart."""
    for stage in ("prepare", "resolve", "verify"):
        environment = os.environ.copy()
        environment[_PROCESS_STAGE] = stage
        environment[_PROCESS_DIRECTORY] = str(tmp_path)
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                f"{__file__}::test_migration_process_worker",
            ],
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"{stage}: {result.stdout}\n{result.stderr}"


@pytest.mark.skipif(_PROCESS_STAGE not in os.environ, reason="subprocess-only test")
async def test_migration_process_worker() -> None:
    """Exercise one migration step without overriding the process identifier."""
    stage = os.environ[_PROCESS_STAGE]
    async with restarted_hass(Path(os.environ[_PROCESS_DIRECTORY])) as hass:
        if stage == "prepare":
            entry = MockConfigEntry(
                domain=DOMAIN,
                version=1,
                unique_id="resident@example.com",
                data={
                    CONF_LOCAL_ID: "dwelling",
                    CONF_EMAIL: "resident@example.com",
                    CONF_PASSWORD: "synthetic",
                    "hidden": "preserved",
                },
            )
            entry.add_to_hass(hass)
            device = dr.async_get(hass).async_get_or_create(
                config_entry_id=entry.entry_id, identifiers={(DOMAIN, "meter")}
            )
            er.async_get(hass).async_get_or_create(
                "sensor", DOMAIN, "meter", config_entry=entry, device_id=device.id
            )
            assert await async_migrate_entry(hass, entry)
            await _async_resolve_legacy_identity(hass, entry, client())
            assert CONF_IDENTITY_MIGRATION in entry.data
            return

        entries = hass.config_entries.async_entries(DOMAIN)
        assert len(entries) == 1
        entry = entries[0]
        assert entry.unique_id == RESIDENT_ID
        assert entry.data["hidden"] == "preserved"
        assert len(entry.subentries) == 1
        subentry_id = next(iter(entry.subentries))
        entities = er.async_get(hass).entities.get_entries_for_config_entry_id(entry.entry_id)
        devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
        assert len(entities) == len(devices) == 1
        assert entities[0].config_subentry_id == subentry_id
        assert devices[0].config_entries_subentries[entry.entry_id] == {subentry_id}
        if stage == "resolve":
            assert CONF_IDENTITY_MIGRATION in entry.data
            await _async_resolve_legacy_identity(hass, entry, client())
        else:
            assert stage == "verify"
        assert CONF_IDENTITY_MIGRATION not in entry.data


async def test_migration_persists_across_real_restarts(tmp_path: Path) -> None:
    """Reload all four stores rather than relying on in-memory migration state."""
    async with restarted_hass(tmp_path) as hass:
        entry = MockConfigEntry(
            domain=DOMAIN,
            version=1,
            unique_id="resident@example.com",
            data={
                CONF_LOCAL_ID: "dwelling",
                CONF_EMAIL: "resident@example.com",
                CONF_PASSWORD: "synthetic",
                "hidden": "preserved",
            },
        )
        entry.add_to_hass(hass)
        entry_id = entry.entry_id
        devices = dr.async_get(hass)
        device = devices.async_get_or_create(
            config_entry_id=entry_id, identifiers={(DOMAIN, "meter")}
        )
        entity = er.async_get(hass).async_get_or_create(
            "sensor", DOMAIN, "meter", config_entry=entry, device_id=device.id
        )
        entity_id, device_id = entity.entity_id, device.id
        assert await async_migrate_entry(hass, entry)

    async with restarted_hass(tmp_path) as hass:
        entry = hass.config_entries.async_get_entry(entry_id)
        assert entry is not None
        with patch("custom_components.ocea_smart_building._MIGRATION_PROCESS_ID", "first"):
            await _async_resolve_legacy_identity(hass, entry, client())
        subentry_id = next(iter(entry.subentries))

    async with restarted_hass(tmp_path) as hass:
        entry = hass.config_entries.async_get_entry(entry_id)
        assert entry is not None
        assert er.async_get(hass).async_get(entity_id).config_subentry_id == subentry_id
        assert dr.async_get(hass).async_get(device_id).config_entries_subentries[entry_id] == {
            subentry_id
        }
        with patch("custom_components.ocea_smart_building._MIGRATION_PROCESS_ID", "second"):
            await _async_resolve_legacy_identity(hass, entry, client())
        assert entry.unique_id == RESIDENT_ID
        assert entry.data["hidden"] == "preserved"
        assert CONF_IDENTITY_MIGRATION not in entry.data


@pytest.mark.parametrize("journal,entry_saved,entities_saved,devices_saved", product((False, True), repeat=4))
async def test_recovery_from_independent_store_snapshots(
    tmp_path: Path,
    journal: bool,
    entry_saved: bool,
    entities_saved: bool,
    devices_saved: bool,
) -> None:
    """Reload every old/new store combination through Home Assistant's real stores."""
    source = tmp_path / "source"
    source.mkdir()
    async with restarted_hass(source) as hass:
        entry = MockConfigEntry(
            domain=DOMAIN,
            version=1,
            unique_id="resident@example.com",
            data={
                CONF_LOCAL_ID: "dwelling",
                CONF_EMAIL: "resident@example.com",
                CONF_PASSWORD: "synthetic",
                "hidden": "preserved",
            },
        )
        entry.add_to_hass(hass)
        entry_id = entry.entry_id
        device = dr.async_get(hass).async_get_or_create(
            config_entry_id=entry_id, identifiers={(DOMAIN, "meter")}
        )
        entity = er.async_get(hass).async_get_or_create(
            "sensor", DOMAIN, "meter", config_entry=entry, device_id=device.id
        )
        entity_id, device_id = entity.entity_id, device.id
        assert await async_migrate_entry(hass, entry)

    filenames = (
        f"{DOMAIN}_migration.{entry_id}",
        "core.config_entries",
        "core.entity_registry",
        "core.device_registry",
    )
    storage = source / ".storage"
    old = {name: (storage / name).read_bytes() for name in filenames[1:]}
    async with restarted_hass(source) as hass:
        entry = hass.config_entries.async_get_entry(entry_id)
        assert entry is not None
        with patch("custom_components.ocea_smart_building._MIGRATION_PROCESS_ID", "source"):
            await _async_resolve_legacy_identity(hass, entry, client())
        subentry_id = next(iter(entry.subentries))
    new = {name: (storage / name).read_bytes() for name in filenames}

    target = tmp_path / "recovery"
    target_storage = target / ".storage"
    target_storage.mkdir(parents=True)
    for name, saved in zip(filenames, (journal, entry_saved, entities_saved, devices_saved)):
        if saved:
            (target_storage / name).write_bytes(new[name])
        elif name in old:
            (target_storage / name).write_bytes(old[name])

    may_reconcile = (journal and entry_saved) or (
        not journal and not entry_saved and not entities_saved and not devices_saved
    )
    async with restarted_hass(target) as hass:
        entry = hass.config_entries.async_get_entry(entry_id)
        assert entry is not None
        registry = er.async_get(hass)
        devices = dr.async_get(hass)
        before_entity = registry.async_get(entity_id)
        before_device = devices.async_get(device_id)
        before_data = dict(entry.data)
        before_unique_id = entry.unique_id
        before_subentries = dict(entry.subentries)
        with patch("custom_components.ocea_smart_building._MIGRATION_PROCESS_ID", "recovery"):
            if may_reconcile:
                await _async_resolve_legacy_identity(hass, entry, client())
            else:
                with pytest.raises(ConfigEntryError):
                    await _async_resolve_legacy_identity(hass, entry, client())
                assert dict(entry.data) == before_data
                assert entry.unique_id == before_unique_id
                assert dict(entry.subentries) == before_subentries
                assert registry.async_get(entity_id) == before_entity
                assert devices.async_get(device_id) == before_device
                return
        assert entry.unique_id == RESIDENT_ID
        assert entry.entry_id == entry_id
        assert entry.data["hidden"] == "preserved"
        assert len(entry.subentries) == 1
        actual_subentry_id = next(iter(entry.subentries))
        if journal:
            assert actual_subentry_id == subentry_id
        assert registry.async_get(entity_id).config_subentry_id == actual_subentry_id
        assert devices.async_get(device_id).config_entries_subentries[entry_id] == {
            actual_subentry_id
        }

    async with restarted_hass(target) as hass:
        entry = hass.config_entries.async_get_entry(entry_id)
        assert entry is not None
        if CONF_IDENTITY_MIGRATION in entry.data:
            with patch("custom_components.ocea_smart_building._MIGRATION_PROCESS_ID", "verified"):
                await _async_resolve_legacy_identity(hass, entry, client())
        assert CONF_IDENTITY_MIGRATION not in entry.data
        assert entry.unique_id == RESIDENT_ID
        assert er.async_get(hass).async_get(entity_id).config_subentry_id == actual_subentry_id
        assert dr.async_get(hass).async_get(device_id).config_entries_subentries[entry_id] == {
            actual_subentry_id
        }


def test_snapshot_matrix_covers_write_order_prefixes() -> None:
    """Map all 24 write orders and prefixes to the exercised store combinations."""
    stores = ("journal", "entry", "entities", "devices")
    snapshots = set()
    impossible = 0
    for order in permutations(stores):
        for count in range(5):
            saved = set(order[:count])
            snapshots.add(tuple(store in saved for store in stores))
            if saved and "journal" not in saved:
                impossible += 1
    assert snapshots == set(product((False, True), repeat=4))
    # Registry and entry writes happen only after the journal's awaited write.
    assert impossible == 36


@pytest.mark.parametrize("entry_deleted,entity_deleted,device_deleted", product((False, True), repeat=3))
async def test_deleted_subentry_snapshots_are_not_recreated(
    tmp_path: Path, entry_deleted: bool, entity_deleted: bool, device_deleted: bool
) -> None:
    """Block when any persisted store reveals a native subentry deletion."""
    source = tmp_path / "source"
    source.mkdir()
    async with restarted_hass(source) as hass:
        entry = MockConfigEntry(
            domain=DOMAIN,
            version=1,
            unique_id="resident@example.com",
            data={
                CONF_LOCAL_ID: "dwelling",
                CONF_EMAIL: "resident@example.com",
                CONF_PASSWORD: "synthetic",
            },
        )
        entry.add_to_hass(hass)
        entry_id = entry.entry_id
        device = dr.async_get(hass).async_get_or_create(
            config_entry_id=entry_id, identifiers={(DOMAIN, "meter")}
        )
        entity = er.async_get(hass).async_get_or_create(
            "sensor", DOMAIN, "meter", config_entry=entry, device_id=device.id
        )
        entity_id, device_id = entity.entity_id, device.id
        assert await async_migrate_entry(hass, entry)
        with patch("custom_components.ocea_smart_building._MIGRATION_PROCESS_ID", "source"):
            await _async_resolve_legacy_identity(hass, entry, client())
        subentry_id = next(iter(entry.subentries))

    filenames = (
        f"{DOMAIN}_migration.{entry_id}",
        "core.config_entries",
        "core.entity_registry",
        "core.device_registry",
    )
    storage = source / ".storage"
    before = {name: (storage / name).read_bytes() for name in filenames}
    async with restarted_hass(source) as hass:
        entry = hass.config_entries.async_get_entry(entry_id)
        assert entry is not None
        assert hass.config_entries.async_remove_subentry(entry, subentry_id)
        await hass.async_block_till_done()
        assert er.async_get(hass).async_get(entity_id) is None
        assert dr.async_get(hass).async_get(device_id) is None
    after = {name: (storage / name).read_bytes() for name in filenames}

    target = tmp_path / "recovery"
    target_storage = target / ".storage"
    target_storage.mkdir(parents=True)
    for name, deleted in zip(filenames, (False, entry_deleted, entity_deleted, device_deleted)):
        (target_storage / name).write_bytes((after if deleted else before)[name])

    async with restarted_hass(target) as hass:
        entry = hass.config_entries.async_get_entry(entry_id)
        assert entry is not None
        entities = er.async_get(hass)
        devices = dr.async_get(hass)
        original_subentries = dict(entry.subentries)
        original_entity = entities.async_get(entity_id)
        original_device = devices.async_get(device_id)
        with patch("custom_components.ocea_smart_building._MIGRATION_PROCESS_ID", "recovery"):
            if entry_deleted or entity_deleted or device_deleted:
                with pytest.raises(ConfigEntryError):
                    await _async_resolve_legacy_identity(hass, entry, client())
                assert entry.subentries == original_subentries
                assert entities.async_get(entity_id) == original_entity
                assert devices.async_get(device_id) == original_device
                assert CONF_IDENTITY_MIGRATION in entry.data
            else:
                # No persisted trace can distinguish this case from no deletion.
                await _async_resolve_legacy_identity(hass, entry, client())
                assert CONF_IDENTITY_MIGRATION not in entry.data


async def test_corrupt_journal_remains_blocked_after_restart(tmp_path: Path) -> None:
    """HA's corruption recovery must not turn a journal into a fresh migration."""
    async with restarted_hass(tmp_path) as hass:
        entry = MockConfigEntry(
            domain=DOMAIN,
            version=1,
            unique_id="resident@example.com",
            data={
                CONF_LOCAL_ID: "dwelling",
                CONF_EMAIL: "resident@example.com",
                CONF_PASSWORD: "synthetic",
            },
        )
        entry.add_to_hass(hass)
        entry_id = entry.entry_id
        assert await async_migrate_entry(hass, entry)
    journal_path = tmp_path / ".storage" / f"{DOMAIN}_migration.{entry_id}"
    journal_path.write_text("{", encoding="utf-8")

    for _ in range(2):
        async with restarted_hass(tmp_path) as hass:
            entry = hass.config_entries.async_get_entry(entry_id)
            assert entry is not None
            with pytest.raises(ConfigEntryError, match="journal is corrupt"):
                await _async_resolve_legacy_identity(hass, entry, client())
            assert entry.unique_id == "resident@example.com"
            assert not entry.subentries
            assert CONF_IDENTITY_MIGRATION in entry.data
    assert list(journal_path.parent.glob(f"{journal_path.name}.corrupt.*"))


@pytest.mark.parametrize("entities_saved,devices_saved", product((False, True), repeat=2))
async def test_interruption_after_registry_transfer_before_identity_write(
    tmp_path: Path, entities_saved: bool, devices_saved: bool
) -> None:
    """Recover a persisted subentry and registry transfer with the legacy unique ID."""
    async with restarted_hass(tmp_path) as hass:
        entry = MockConfigEntry(
            domain=DOMAIN,
            version=1,
            unique_id="resident@example.com",
            data={
                CONF_LOCAL_ID: "dwelling",
                CONF_EMAIL: "resident@example.com",
                CONF_PASSWORD: "synthetic",
            },
        )
        entry.add_to_hass(hass)
        entry_id = entry.entry_id
        device = dr.async_get(hass).async_get_or_create(
            config_entry_id=entry_id, identifiers={(DOMAIN, "meter")}
        )
        entity = er.async_get(hass).async_get_or_create(
            "sensor", DOMAIN, "meter", config_entry=entry, device_id=device.id
        )
        entity_id, device_id = entity.entity_id, device.id
        assert await async_migrate_entry(hass, entry)

    entity_path = tmp_path / ".storage" / "core.entity_registry"
    device_path = tmp_path / ".storage" / "core.device_registry"
    old_entities = entity_path.read_bytes()
    old_devices = device_path.read_bytes()
    async with restarted_hass(tmp_path) as hass:
        entry = hass.config_entries.async_get_entry(entry_id)
        assert entry is not None
        with (
            patch.object(
                hass.config_entries, "async_update_entry", side_effect=RuntimeError("interrupted")
            ),
            pytest.raises(RuntimeError, match="interrupted"),
            patch("custom_components.ocea_smart_building._MIGRATION_PROCESS_ID", "source"),
        ):
            await _async_resolve_legacy_identity(hass, entry, client())
        subentry_id = next(iter(entry.subentries))

    if not entities_saved:
        entity_path.write_bytes(old_entities)
    if not devices_saved:
        device_path.write_bytes(old_devices)
    async with restarted_hass(tmp_path) as hass:
        entry = hass.config_entries.async_get_entry(entry_id)
        assert entry is not None
        assert entry.unique_id == "resident@example.com"
        assert er.async_get(hass).async_get(entity_id).config_subentry_id == (
            subentry_id if entities_saved else None
        )
        assert dr.async_get(hass).async_get(device_id).config_entries_subentries[entry_id] == (
            {subentry_id} if devices_saved else {None}
        )
        with patch("custom_components.ocea_smart_building._MIGRATION_PROCESS_ID", "recovery"):
            await _async_resolve_legacy_identity(hass, entry, client())
        assert entry.unique_id == RESIDENT_ID
        assert CONF_IDENTITY_MIGRATION in entry.data
        assert er.async_get(hass).async_get(entity_id).config_subentry_id == subentry_id
        assert dr.async_get(hass).async_get(device_id).config_entries_subentries[entry_id] == {
            subentry_id
        }

    async with restarted_hass(tmp_path) as hass:
        entry = hass.config_entries.async_get_entry(entry_id)
        assert entry is not None
        with patch("custom_components.ocea_smart_building._MIGRATION_PROCESS_ID", "verified"):
            await _async_resolve_legacy_identity(hass, entry, client())
        assert CONF_IDENTITY_MIGRATION not in entry.data
        assert set(entry.subentries) == {subentry_id}


async def test_interruption_after_journal_before_subentry_blocks(tmp_path: Path) -> None:
    """A missing subentry after journal persistence is ambiguous, not recreated."""
    async with restarted_hass(tmp_path) as hass:
        entry = MockConfigEntry(
            domain=DOMAIN,
            version=1,
            unique_id="resident@example.com",
            data={
                CONF_LOCAL_ID: "dwelling",
                CONF_EMAIL: "resident@example.com",
                CONF_PASSWORD: "synthetic",
            },
        )
        entry.add_to_hass(hass)
        entry_id = entry.entry_id
        assert await async_migrate_entry(hass, entry)
        with (
            patch.object(
                hass.config_entries, "async_add_subentry", side_effect=RuntimeError("interrupted")
            ),
            pytest.raises(RuntimeError, match="interrupted"),
        ):
            await _async_resolve_legacy_identity(hass, entry, client())

    async with restarted_hass(tmp_path) as hass:
        entry = hass.config_entries.async_get_entry(entry_id)
        assert entry is not None
        with pytest.raises(ConfigEntryError, match="manual review"):
            await _async_resolve_legacy_identity(hass, entry, client())
        assert entry.unique_id == "resident@example.com"
        assert not entry.subentries
        assert CONF_IDENTITY_MIGRATION in entry.data


@pytest.mark.parametrize("stage", ["association_save", "journal_removal"])
async def test_subentry_deletion_during_migration_persistence(
    tmp_path: Path, stage: str
) -> None:
    """A native deletion at an asynchronous boundary must not be undone."""
    async with restarted_hass(tmp_path) as hass:
        entry = MockConfigEntry(
            domain=DOMAIN,
            version=1,
            unique_id="resident@example.com",
            data={
                CONF_LOCAL_ID: "dwelling",
                CONF_EMAIL: "resident@example.com",
                CONF_PASSWORD: "synthetic",
            },
        )
        entry.add_to_hass(hass)
        entry_id = entry.entry_id
        device = dr.async_get(hass).async_get_or_create(
            config_entry_id=entry_id, identifiers={(DOMAIN, "meter")}
        )
        entity = er.async_get(hass).async_get_or_create(
            "sensor", DOMAIN, "meter", config_entry=entry, device_id=device.id
        )
        entity_id, device_id = entity.entity_id, device.id
        assert await async_migrate_entry(hass, entry)
        if stage == "journal_removal":
            with patch("custom_components.ocea_smart_building._MIGRATION_PROCESS_ID", "prepare"):
                await _async_resolve_legacy_identity(hass, entry, client())

        original_save = Store.async_save
        original_remove = Store.async_remove
        journal_key = f"{DOMAIN}_migration.{entry_id}"
        saves = 0

        async def delete_subentry() -> None:
            subentry_id = next(iter(entry.subentries))
            assert hass.config_entries.async_remove_subentry(entry, subentry_id)
            await hass.async_block_till_done()

        async def save_with_deletion(store: Store, data: object) -> None:
            nonlocal saves
            await original_save(store, data)
            if store.key == journal_key:
                saves += 1
                if stage == "association_save" and saves == 2:
                    await delete_subentry()

        async def remove_with_deletion(store: Store) -> None:
            await original_remove(store)
            if stage == "journal_removal" and store.key == journal_key:
                await delete_subentry()

        with (
            patch.object(Store, "async_save", save_with_deletion),
            patch.object(Store, "async_remove", remove_with_deletion),
            patch("custom_components.ocea_smart_building._MIGRATION_PROCESS_ID", "recovery"),
            pytest.raises(ConfigEntryError),
        ):
            await _async_resolve_legacy_identity(hass, entry, client())
        assert not entry.subentries
        assert CONF_IDENTITY_MIGRATION in entry.data

    async with restarted_hass(tmp_path) as hass:
        entry = hass.config_entries.async_get_entry(entry_id)
        assert entry is not None
        with pytest.raises(ConfigEntryError):
            await _async_resolve_legacy_identity(hass, entry, client())
        assert not entry.subentries
        assert CONF_IDENTITY_MIGRATION in entry.data
        if stage == "journal_removal":
            assert er.async_get(hass).async_get(entity_id) is None
            assert dr.async_get(hass).async_get(device_id) is None
        else:
            assert er.async_get(hass).async_get(entity_id).config_subentry_id is None
            assert dr.async_get(hass).async_get(device_id) is not None


async def test_interruption_after_journal_removal_blocks_safely(tmp_path: Path) -> None:
    """A missing journal with a pending marker must not silently finish migration."""
    async with restarted_hass(tmp_path) as hass:
        entry = MockConfigEntry(
            domain=DOMAIN,
            version=1,
            unique_id="resident@example.com",
            data={
                CONF_LOCAL_ID: "dwelling",
                CONF_EMAIL: "resident@example.com",
                CONF_PASSWORD: "synthetic",
                "hidden": "preserved",
            },
        )
        entry.add_to_hass(hass)
        entry_id = entry.entry_id
        assert await async_migrate_entry(hass, entry)
        with patch("custom_components.ocea_smart_building._MIGRATION_PROCESS_ID", "prepare"):
            await _async_resolve_legacy_identity(hass, entry, client())
        subentry_id = next(iter(entry.subentries))

    async with restarted_hass(tmp_path) as hass:
        entry = hass.config_entries.async_get_entry(entry_id)
        assert entry is not None
        with (
            patch("custom_components.ocea_smart_building._MIGRATION_PROCESS_ID", "verify"),
            patch.object(
                hass.config_entries, "async_update_entry", side_effect=RuntimeError("interrupted")
            ),
            pytest.raises(RuntimeError, match="interrupted"),
        ):
            await _async_resolve_legacy_identity(hass, entry, client())

    async with restarted_hass(tmp_path) as hass:
        entry = hass.config_entries.async_get_entry(entry_id)
        assert entry is not None
        with pytest.raises(ConfigEntryError, match="journal is missing"):
            await _async_resolve_legacy_identity(hass, entry, client())
        assert entry.unique_id == RESIDENT_ID
        assert entry.data["hidden"] == "preserved"
        assert set(entry.subentries) == {subentry_id}
        assert CONF_IDENTITY_MIGRATION in entry.data
