"""The OCEA Smart Building integration."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from types import MappingProxyType
from uuid import uuid4
from weakref import WeakKeyDictionary

from aiohttp import ClientError, CookieJar
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.translation import async_get_translations

from .const import (
    CONF_IDENTITY_MIGRATION,
    CONF_KNOWN_LOCAL_IDS,
    CONF_LOCAL_ID,
    DOMAIN,
    MIGRATION_AWAITING_RESTART,
    MIGRATION_PENDING,
    SUBENTRY_TYPE_DWELLING,
    UA,
)
from .coordinator import (
    OCEAAccountRuntime,
    OCEAConfigEntry,
    OCEADataUpdateCoordinator,
    OCEADwellingRuntime,
)
from .history import OCEAHistoryManager, history_storage_key, history_store
from .ocea import OCEAApiClient, OCEAApiError, OCEAAuthError, OCEAResidentIdentityError

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BINARY_SENSOR]
_MIGRATION_PROCESS_ID = uuid4().hex
_MIGRATION_LOCKS: WeakKeyDictionary[HomeAssistant, asyncio.Lock] = WeakKeyDictionary()


def _find_dwelling_subentry(entry: ConfigEntry, local_id: str) -> ConfigSubentry | None:
    """Find a dwelling subentry by its stable OCEA local ID."""
    return next(
        (
            subentry
            for subentry in entry.subentries.values()
            if subentry.subentry_type == SUBENTRY_TYPE_DWELLING
            and subentry.data.get(CONF_LOCAL_ID) == local_id
        ),
        None,
    )


async def _dwelling_fallback_title(hass: HomeAssistant) -> str:
    """Return the translated config-subentry type used for legacy entries."""
    translations = await async_get_translations(
        hass, hass.config.language, "config_subentries", {DOMAIN}
    )
    key = f"component.{DOMAIN}.config_subentries.{SUBENTRY_TYPE_DWELLING}.entry_type"
    return translations.get(
        key,
        "Logement" if hass.config.language.lower().startswith("fr") else "Dwelling",
    )


def _transfer_legacy_registry(
    hass: HomeAssistant,
    legacy_entry: ConfigEntry,
    parent_entry: ConfigEntry,
    subentry: ConfigSubentry,
) -> None:
    """Move legacy dwelling entities and devices before the old entry is removed."""
    entity_registry = er.async_get(hass)
    for entity in entity_registry.entities.get_entries_for_config_entry_id(
        legacy_entry.entry_id
    ):
        entity_registry.async_update_entity(
            entity.entity_id,
            config_entry_id=parent_entry.entry_id,
            config_subentry_id=subentry.subentry_id,
        )

    device_registry = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(device_registry, legacy_entry.entry_id):
        device_registry.async_update_device(
            device.id,
            add_config_entry_id=parent_entry.entry_id,
            add_config_subentry_id=subentry.subentry_id,
        )
        if legacy_entry.entry_id != parent_entry.entry_id:
            device_registry.async_update_device(
                device.id, remove_config_entry_id=legacy_entry.entry_id
            )
        elif None in device.config_entries_subentries[legacy_entry.entry_id]:
            device_registry.async_update_device(
                device.id,
                remove_config_entry_id=legacy_entry.entry_id,
                remove_config_subentry_id=None,
            )


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Mark a published legacy entry for authenticated identity resolution."""
    if entry.version >= 3:
        return True
    if entry.version != 1:
        _LOGGER.error("Cannot migrate an unsupported OCEA configuration version")
        return False
    local_id = entry.data.get(CONF_LOCAL_ID)
    email = entry.data.get(CONF_EMAIL)
    if not isinstance(local_id, str) or not local_id.strip():
        _LOGGER.error("Cannot migrate OCEA entry: dwelling identifier is missing")
        return False
    if not isinstance(email, str) or not email.strip():
        _LOGGER.error("Cannot migrate OCEA entry: account email is missing")
        return False

    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, CONF_IDENTITY_MIGRATION: MIGRATION_PENDING},
        version=3,
    )
    return True


async def _async_resolve_legacy_identity(
    hass: HomeAssistant, entry: ConfigEntry, client: OCEAApiClient
) -> None:
    """Resolve and reconcile one published legacy entry conservatively."""
    async with _MIGRATION_LOCKS.setdefault(hass, asyncio.Lock()):
        await _async_resolve_legacy_identity_locked(hass, entry, client)


async def _async_resolve_legacy_identity_locked(
    hass: HomeAssistant, entry: ConfigEntry, client: OCEAApiClient
) -> None:
    """Reconcile a legacy entry while other identity migrations are serialized."""
    if any(
        flow["context"].get("source") == "user"
        for flow in hass.config_entries.flow.async_progress_by_handler(
            DOMAIN, include_uninitialized=True
        )
    ):
        raise ConfigEntryNotReady("An OCEA configuration flow is in progress")

    original_unique_id = entry.unique_id
    original_local_id = entry.data[CONF_LOCAL_ID]
    try:
        await client.validate_credentials()
        resident = await client.get_resident()
        resident_id = resident.require_resident_id()
    except OCEAResidentIdentityError as err:
        raise ConfigEntryError(f"Cannot resolve the OCEA resident identity: {err}") from err
    except OCEAAuthError as err:
        raise ConfigEntryAuthFailed("Authenticate using the original OCEA account") from err
    except OCEAApiError as err:
        if err.status == 401:
            raise ConfigEntryAuthFailed("Authenticate using the original OCEA account") from err
        if err.status is None or err.status == 429 or err.status >= 500:
            raise ConfigEntryNotReady("Unable to resolve the OCEA resident identity") from err
        raise ConfigEntryError("Unable to verify the OCEA resident identity") from err
    except (ClientError, TimeoutError) as err:
        raise ConfigEntryNotReady("Unable to resolve the OCEA resident identity") from err

    local_id = original_local_id

    def validate_collisions() -> None:
        if (
            hass.config_entries.async_get_entry(entry.entry_id) is not entry
            or entry.unique_id != original_unique_id
            or entry.data.get(CONF_LOCAL_ID) != original_local_id
            or CONF_IDENTITY_MIGRATION not in entry.data
        ):
            raise ConfigEntryError("The OCEA migration entry changed and requires manual review")
        if any(
            flow["context"].get("source") == "user"
            for flow in hass.config_entries.flow.async_progress_by_handler(
                DOMAIN, include_uninitialized=True
            )
        ):
            raise ConfigEntryNotReady("An OCEA configuration flow is in progress")
        existing = hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, resident_id)
        if existing is not None and existing.entry_id != entry.entry_id:
            raise ConfigEntryError("The OCEA resident is already associated with another entry")
        if any(
            other.entry_id != entry.entry_id
            and (
                other.data.get(CONF_LOCAL_ID) == local_id
                or _find_dwelling_subentry(other, local_id)
            )
            for other in hass.config_entries.async_entries(DOMAIN)
        ):
            raise ConfigEntryError("The OCEA dwelling is already associated with another entry")

    validate_collisions()
    store: Store[dict[str, object]] = Store(
        hass, 1, f"{DOMAIN}_migration.{entry.entry_id}", private=True, atomic_writes=True
    )
    journal_path = Path(store.path)
    journal_existed = await hass.async_add_executor_job(journal_path.exists)
    journal = await store.async_load()
    registry = er.async_get(hass)
    devices = dr.async_get(hass)
    if journal is None:
        # HA renames corrupt stores and returns None; retain the block on later starts.
        has_corrupt_journal = await hass.async_add_executor_job(
            lambda: next(journal_path.parent.glob(f"{journal_path.name}.corrupt.*"), None)
            is not None
        )
        if journal_existed or has_corrupt_journal:
            raise ConfigEntryError("The OCEA migration journal is corrupt or empty")
        if entry.data[CONF_IDENTITY_MIGRATION] != MIGRATION_PENDING or entry.subentries:
            raise ConfigEntryError("The OCEA migration journal is missing")

        def validate_unmigrated_associations() -> None:
            if any(
                entity.config_subentry_id is not None
                for entity in registry.entities.get_entries_for_config_entry_id(entry.entry_id)
            ) or any(
                device.config_entries_subentries[entry.entry_id] != {None}
                for device in dr.async_entries_for_config_entry(devices, entry.entry_id)
            ):
                raise ConfigEntryError("The OCEA migration journal is missing")

        validate_unmigrated_associations()
        subentry = ConfigSubentry(
            data=MappingProxyType({CONF_LOCAL_ID: local_id}),
            subentry_type=SUBENTRY_TYPE_DWELLING,
            title=await _dwelling_fallback_title(hass),
            unique_id=local_id,
        )
        journal = {
            "entry_id": entry.entry_id,
            "resident_id": resident_id,
            "local_id": local_id,
            "subentry_id": subentry.subentry_id,
            "entity_ids": [
                entity.entity_id
                for entity in registry.entities.get_entries_for_config_entry_id(entry.entry_id)
            ],
            "device_ids": [
                device.id for device in dr.async_entries_for_config_entry(devices, entry.entry_id)
            ],
            "process_id": _MIGRATION_PROCESS_ID,
        }
        await store.async_save(journal)
        validate_collisions()
        if entry.subentries or entry.data.get(CONF_IDENTITY_MIGRATION) != MIGRATION_PENDING:
            raise ConfigEntryError("The OCEA dwelling migration requires manual review")
        validate_unmigrated_associations()
        hass.config_entries.async_add_subentry(entry, subentry)
    else:
        if (
            not isinstance(journal, dict)
            or journal.get("entry_id") != entry.entry_id
            or journal.get("resident_id") != resident_id
            or journal.get("local_id") != local_id
            or not isinstance(journal.get("subentry_id"), str)
            or not isinstance(journal.get("entity_ids"), list)
            or not isinstance(journal.get("device_ids"), list)
        ):
            raise ConfigEntryError("The OCEA migration journal is invalid")
        subentry = entry.subentries.get(journal["subentry_id"])
        if subentry is None or subentry.data.get(CONF_LOCAL_ID) != local_id:
            raise ConfigEntryError("The OCEA dwelling migration requires manual review")

    entity_ids = journal["entity_ids"]
    device_ids = journal["device_ids"]
    if (
        not isinstance(entity_ids, list)
        or not all(isinstance(item, str) for item in entity_ids)
        or not isinstance(device_ids, list)
        or not all(isinstance(item, str) for item in device_ids)
    ):
        raise ConfigEntryError("The OCEA migration journal is invalid")
    def validate_associations() -> None:
        """Check live associations after each asynchronous persistence operation."""
        if entry.subentries.get(subentry.subentry_id) != subentry:
            raise ConfigEntryError("The OCEA dwelling migration requires manual review")
        if any(
            entity.entity_id not in entity_ids
            and entity.config_subentry_id != subentry.subentry_id
            for entity in registry.entities.get_entries_for_config_entry_id(entry.entry_id)
        ):
            raise ConfigEntryError("The OCEA entity migration requires manual review")
        if any(
            device.id not in device_ids
            and device.config_entries_subentries[entry.entry_id] != {subentry.subentry_id}
            for device in dr.async_entries_for_config_entry(devices, entry.entry_id)
        ):
            raise ConfigEntryError("The OCEA device migration requires manual review")
        for entity_id in entity_ids:
            entity = registry.async_get(entity_id)
            if (
                entity is None
                or entity.config_entry_id != entry.entry_id
                or entity.config_subentry_id not in (None, subentry.subentry_id)
            ):
                raise ConfigEntryError("The OCEA entity migration requires manual review")
        for device_id in device_ids:
            device = devices.async_get(device_id)
            if device is None or entry.entry_id not in device.config_entries:
                raise ConfigEntryError("The OCEA device migration requires manual review")

    validate_associations()

    def associations_coherent() -> bool:
        return all(
            registry.async_get(entity_id).config_subentry_id == subentry.subentry_id
            for entity_id in entity_ids
        ) and all(
            subentry.subentry_id
            in devices.async_get(device_id).config_entries_subentries[entry.entry_id]
            and None not in devices.async_get(device_id).config_entries_subentries[entry.entry_id]
            for device_id in device_ids
        )

    coherent = associations_coherent()
    if (
        coherent
        and entry.unique_id == resident_id
        and entry.data[CONF_IDENTITY_MIGRATION] == MIGRATION_AWAITING_RESTART
        and journal.get("process_id") != _MIGRATION_PROCESS_ID
    ):
        await store.async_remove()
        validate_associations()
        validate_collisions()
        if not associations_coherent() or entry.unique_id != resident_id:
            raise ConfigEntryError("The OCEA dwelling migration requires manual review")
        hass.config_entries.async_update_entry(
            entry,
            data={
                key: value
                for key, value in entry.data.items()
                if key not in (CONF_IDENTITY_MIGRATION, CONF_LOCAL_ID)
            },
        )
        return
    if not coherent or entry.unique_id != resident_id:
        journal["process_id"] = _MIGRATION_PROCESS_ID
        await store.async_save(journal)
        validate_associations()
        validate_collisions()
        _transfer_legacy_registry(hass, entry, entry, subentry)
        hass.config_entries.async_update_entry(
            entry,
            unique_id=resident_id,
            data={**entry.data, CONF_IDENTITY_MIGRATION: MIGRATION_AWAITING_RESTART},
        )


async def _async_reconcile_history_caches(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Reconcile the persisted dwelling inventory after subentry removal."""
    if CONF_IDENTITY_MIGRATION in entry.data:
        return False
    known_ids = {
        str(local_id)
        for local_id in entry.data.get(CONF_KNOWN_LOCAL_IDS, [])
        if isinstance(local_id, str)
    } if isinstance(entry.data.get(CONF_KNOWN_LOCAL_IDS), list) else set()
    current_ids = {
        str(subentry.data[CONF_LOCAL_ID])
        for subentry in entry.subentries.values()
        if CONF_LOCAL_ID in subentry.data
        and isinstance(subentry.data[CONF_LOCAL_ID], str)
    }
    removed_ids = known_ids - current_ids
    if removed_ids:
        for local_id in removed_ids:
            await history_store(
                hass, history_storage_key(local_id)
            ).async_remove()
    if CONF_KNOWN_LOCAL_IDS not in entry.data or known_ids != current_ids:
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_KNOWN_LOCAL_IDS: sorted(current_ids)},
        )
        return True
    return False


async def _async_update_listener(hass: HomeAssistant, entry: OCEAConfigEntry) -> None:
    """Clean removed dwelling caches and reload after entry changes."""
    if await _async_reconcile_history_caches(hass, entry):
        return
    await hass.config_entries.async_reload(entry.entry_id)


async def async_setup_entry(hass: HomeAssistant, entry: OCEAConfigEntry) -> bool:
    """Set up the account and all configured dwelling subentries."""
    session = async_create_clientsession(
        hass,
        auto_cleanup=False,
        connector_owner=False,
        cookie_jar=CookieJar(quote_cookie=False),
    )
    client = OCEAApiClient(
        email=entry.data[CONF_EMAIL],
        password=entry.data[CONF_PASSWORD],
        user_agent=UA,
        session=session,
    )
    try:
        if CONF_IDENTITY_MIGRATION in entry.data:
            await _async_resolve_legacy_identity(hass, entry, client)
        else:
            await client.validate_credentials()
    except OCEAAuthError as err:
        session.detach()
        raise ConfigEntryAuthFailed("OCEA account authentication failed") from err
    except OCEAApiError as err:
        session.detach()
        if err.status == 401:
            raise ConfigEntryAuthFailed("OCEA account authentication failed") from err
        if err.status is None or err.status == 429 or err.status >= 500:
            raise ConfigEntryNotReady("OCEA account authentication unavailable") from err
        raise ConfigEntryError("OCEA account authentication could not be verified") from err
    except (ClientError, TimeoutError) as err:
        session.detach()
        raise ConfigEntryNotReady("OCEA account authentication unavailable") from err
    except BaseException:
        session.detach()
        raise
    dwellings: dict[str, OCEADwellingRuntime] = {}
    try:
        await _async_reconcile_history_caches(hass, entry)
    except BaseException:
        session.detach()
        raise
    if _async_update_listener not in entry.update_listeners:
        # Keep this listener on unload to reconcile subentry deletions while unloaded.
        entry.add_update_listener(_async_update_listener)

    async def stop_runtime() -> None:
        errors = await asyncio.gather(
            *(dwelling.history.async_stop() for dwelling in dwellings.values()),
            return_exceptions=True,
        )
        removed = (
            set()
            if CONF_IDENTITY_MIGRATION in entry.data
            else set(dwellings) - set(entry.subentries)
        )
        for subentry_id in removed:
            await history_store(
                hass, history_storage_key(dwellings[subentry_id].local_id)
            ).async_remove()
        session.detach()
        if error := next((item for item in errors if isinstance(item, Exception)), None):
            raise error

    try:
        for subentry_id, subentry in entry.subentries.items():
            local_id = subentry.data[CONF_LOCAL_ID]
            coordinator = OCEADataUpdateCoordinator(hass, client, entry, local_id)
            try:
                await coordinator.async_config_entry_first_refresh()
            except ConfigEntryAuthFailed:
                raise
            except OCEAAuthError as err:
                raise ConfigEntryAuthFailed(
                    f"Authentication failed: {err}"
                ) from err
            except OCEAApiError as err:
                if err.status == 401:
                    raise ConfigEntryAuthFailed(
                        f"Authentication failed: {err}"
                    ) from err
                _LOGGER.warning(
                    "Unable to initialize an OCEA dwelling; it will remain unavailable",
                )
            except (ConfigEntryNotReady, ClientError, TimeoutError):
                _LOGGER.warning(
                    "Unable to initialize an OCEA dwelling; it will remain unavailable",
                )
            history = OCEAHistoryManager(
                hass,
                client,
                coordinator,
                local_id,
                history_storage_key(local_id),
            )
            dwellings[subentry_id] = OCEADwellingRuntime(
                subentry_id, local_id, coordinator, history
            )

        entry.runtime_data = OCEAAccountRuntime(session, client, dwellings)
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        for dwelling in dwellings.values():
            dwelling.history.async_start()
        entry.async_on_unload(stop_runtime)
    except BaseException:
        for dwelling in dwellings.values():
            await dwelling.history.async_stop()
        session.detach()
        raise
    return True


async def async_unload_entry(hass: HomeAssistant, entry: OCEAConfigEntry) -> bool:
    """Unload all dwelling entities."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove private dwelling caches, leaving Recorder statistics intact."""
    known_ids = entry.data.get(CONF_KNOWN_LOCAL_IDS, [])
    local_ids = {
        local_id for local_id in known_ids if isinstance(local_id, str)
    } if isinstance(known_ids, list) else set()
    local_ids.update(
        local_id
        for subentry in entry.subentries.values()
        if isinstance((local_id := subentry.data.get(CONF_LOCAL_ID)), str)
    )
    for local_id in local_ids:
        await history_store(hass, history_storage_key(local_id)).async_remove()
    await history_store(hass, entry.entry_id).async_remove()
