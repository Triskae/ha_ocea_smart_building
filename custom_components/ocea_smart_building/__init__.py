"""The OCEA Smart Building integration."""

from __future__ import annotations

import asyncio
import inspect
import logging
from datetime import datetime, timedelta
from types import MappingProxyType

from aiohttp import ClientError, CookieJar
from homeassistant.config_entries import ConfigEntry, ConfigEntryState, ConfigSubentry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import translation
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.event import async_call_later

from .const import (
    CONF_KNOWN_LOCAL_IDS,
    CONF_LOCAL_ID,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    LEGACY_TRANSITION_KEY,
    SUBENTRY_TYPE_DWELLING,
    UA,
)
from .coordinator import (
    OCEAAccountRuntime,
    OCEAConfigEntry,
    OCEADataUpdateCoordinator,
    OCEADwellingRuntime,
)
from .device.coordinator import DeviceCoordinator
from .entity import register_meter_devices
from .history import OCEAHistoryManager, history_storage_key, history_store
from .ocea import (
    OCEAApiClient,
    OCEAApiError,
    OCEAAuthError,
    OCEADataError,
    OCEADwelling,
    OCEAResidentIdentityError,
    is_temporary_api_error,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BINARY_SENSOR]
_MIGRATED_LOCAL_ID = "migrated_local_id"


def _report_incompatible_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Tell the user to replace an unsupported historical configuration."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"legacy_entry_{entry.entry_id}",
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key="legacy_entry",
    )


def _dwelling_used_by_other_entry(
    hass: HomeAssistant, entry: ConfigEntry, local_id: str
) -> bool:
    """Avoid deleting a shared dwelling cache when another entry still uses it."""
    return any(
        other.entry_id != entry.entry_id
        and (
            other.data.get(CONF_LOCAL_ID) == local_id
            or (
                isinstance(other.data.get(CONF_KNOWN_LOCAL_IDS), list)
                and local_id in other.data[CONF_KNOWN_LOCAL_IDS]
            )
            or any(
                subentry.data.get(CONF_LOCAL_ID) == local_id
                for subentry in other.subentries.values()
            )
        )
        for other in hass.config_entries.async_entries(DOMAIN)
    )


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Convert a single-dwelling entry without requiring network access."""
    if entry.version == 3:
        return True
    if entry.version not in (1, 2):
        return False
    local_id = entry.data.get(CONF_LOCAL_ID)
    if not isinstance(local_id, str) or not local_id.strip():
        _LOGGER.error("Cannot migrate OCEA entry: dwelling identifier is missing")
        return False
    if _dwelling_used_by_other_entry(hass, entry, local_id):
        _LOGGER.error("Cannot migrate OCEA entry: dwelling is already configured")
        return False

    subentry = next(
        (subentry for subentry in entry.subentries.values()
         if subentry.subentry_type == SUBENTRY_TYPE_DWELLING
         and subentry.data.get(CONF_LOCAL_ID) == local_id),
        None,
    )
    if subentry is None:
        subentry = ConfigSubentry(
            data=MappingProxyType({CONF_LOCAL_ID: local_id}),
            subentry_type=SUBENTRY_TYPE_DWELLING,
            title=entry.title,
            unique_id=local_id,
        )
        hass.config_entries.async_add_subentry(entry, subentry)

    _attach_legacy_registry(hass, entry, subentry)

    legacy_store = history_store(hass, entry.entry_id)
    legacy_data = await legacy_store.async_load()
    if legacy_data is not None:
        dwelling_store = history_store(hass, history_storage_key(local_id))
        existing_data = await dwelling_store.async_load()
        if existing_data is None:
            await dwelling_store.async_save(legacy_data)
        if existing_data is None or existing_data == legacy_data:
            await legacy_store.async_remove()
        else:
            _LOGGER.warning("Retaining an older OCEA history cache that differs from the dwelling cache")

    hass.config_entries.async_update_entry(
        entry,
        data={
            **{key: value for key, value in entry.data.items() if key != CONF_LOCAL_ID},
            _MIGRATED_LOCAL_ID: local_id,
        },
        unique_id=None,
        version=3,
    )
    return True


def _attach_legacy_registry(
    hass: HomeAssistant, entry: ConfigEntry, subentry: ConfigSubentry
) -> None:
    """Reconcile registry saves that may have been interrupted independently."""
    entity_registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(entity_registry, entry.entry_id):
        if entity.config_subentry_id is None:
            entity_registry.async_update_entity(
                entity.entity_id, config_subentry_id=subentry.subentry_id
            )
    device_registry = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(device_registry, entry.entry_id):
        if None not in device.config_entries_subentries[entry.entry_id]:
            continue
        device_registry.async_update_device(
            device.id, add_config_entry_id=entry.entry_id,
            add_config_subentry_id=subentry.subentry_id,
        )
        device_registry.async_update_device(
            device.id, remove_config_entry_id=entry.entry_id,
            remove_config_subentry_id=None,
        )

async def _async_reconcile_history_caches(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Reconcile the persisted dwelling inventory after subentry removal."""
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
        runtime = getattr(entry, "runtime_data", None)
        if runtime is not None:
            await asyncio.gather(*(
                coordinator.async_stop()
                for dwelling in runtime.dwellings.values()
                if dwelling.local_id in removed_ids
                for coordinator in (
                    dwelling.device_coordinator,
                    dwelling.coordinator,
                )
                if coordinator is not None
            ))
        for local_id in removed_ids:
            if _dwelling_used_by_other_entry(hass, entry, local_id):
                continue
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
    if LEGACY_TRANSITION_KEY in entry.data:
        _report_incompatible_entry(hass, entry)
        raise ConfigEntryError(
            "Legacy OCEA configuration must be removed and configured again"
        )
    migrated_local_id = entry.data.get(_MIGRATED_LOCAL_ID)
    if isinstance(migrated_local_id, str):
        for subentry in entry.subentries.values():
            if (
                subentry.subentry_type == SUBENTRY_TYPE_DWELLING
                and subentry.data.get(CONF_LOCAL_ID) == migrated_local_id
            ):
                _attach_legacy_registry(hass, entry, subentry)
                break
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
        await client.validate_credentials()
        resident = await client.get_resident()
        resident_id = resident.id
        if entry.unique_id is None:
            existing = hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, resident_id)
            if existing is not None and existing.entry_id != entry.entry_id:
                raise ConfigEntryError(
                    "Another OCEA entry already belongs to this resident"
                )
            hass.config_entries.async_update_entry(entry, unique_id=resident_id)
        elif resident_id != entry.unique_id:
            raise ConfigEntryAuthFailed("OCEA resident does not match the configured account")
    except OCEAResidentIdentityError as err:
        session.detach()
        raise ConfigEntryError("OCEA resident identity could not be verified") from err
    except OCEAAuthError as err:
        session.detach()
        raise ConfigEntryAuthFailed("OCEA account authentication failed") from err
    except OCEADataError as err:
        session.detach()
        raise ConfigEntryError("OCEA account data is invalid") from err
    except OCEAApiError as err:
        session.detach()
        if err.status == 401:
            raise ConfigEntryAuthFailed("OCEA account authentication failed") from err
        if is_temporary_api_error(err):
            raise ConfigEntryNotReady("OCEA account authentication unavailable") from err
        raise ConfigEntryError("OCEA account authentication could not be verified") from err
    except (ClientError, TimeoutError) as err:
        session.detach()
        raise ConfigEntryNotReady("OCEA account authentication unavailable") from err
    except BaseException:
        session.detach()
        raise
    dwellings: dict[str, OCEADwellingRuntime] = {}
    known_dwellings: dict[str, OCEADwelling] = {}
    pending_coordinators: list[DeviceCoordinator | OCEADataUpdateCoordinator] = []
    try:
        valid_subentries = {}
        for subentry_id, subentry in entry.subentries.items():
            local_id = subentry.data.get(CONF_LOCAL_ID)
            if not isinstance(local_id, str) or not local_id.strip():
                _LOGGER.warning("Ignoring a configured OCEA dwelling with an invalid identifier")
                continue
            valid_subentries[subentry_id] = subentry
        for subentry_id, subentry in list(valid_subentries.items()):
            if subentry.unique_id is not None:
                continue
            local_id = subentry.data[CONF_LOCAL_ID]
            if any(
                other.subentry_id != subentry.subentry_id and other.unique_id == local_id
                for other in entry.subentries.values()
            ):
                _LOGGER.warning("Ignoring a duplicate configured OCEA dwelling")
                del valid_subentries[subentry_id]
                continue
            hass.config_entries.async_update_subentry(entry, subentry, unique_id=local_id)
        await _async_reconcile_history_caches(hass, entry)
    except BaseException:
        session.detach()
        raise
    if _async_update_listener not in entry.update_listeners:
        # Keep this listener on unload to reconcile subentry deletions while unloaded.
        entry.add_update_listener(_async_update_listener)

    async def stop_runtime() -> None:
        await asyncio.gather(
            *(
                coordinator.async_stop()
                for dwelling in dwellings.values()
                for coordinator in (
                    dwelling.device_coordinator,
                    dwelling.coordinator,
                )
                if coordinator is not None
            )
        )
        errors = await asyncio.gather(
            *(dwelling.history.async_stop() for dwelling in dwellings.values()),
            return_exceptions=True,
        )
        removed = set(dwellings) - set(entry.subentries)
        for subentry_id in removed:
            if _dwelling_used_by_other_entry(hass, entry, dwellings[subentry_id].local_id):
                continue
            await history_store(
                hass, history_storage_key(dwellings[subentry_id].local_id)
            ).async_remove()
        session.detach()
        if error := next((item for item in errors if isinstance(item, Exception)), None):
            raise error

    try:
        retry_discovery = False
        temporary_failure = False
        missing_first_pds_inventory = False
        configured_ids = {
            subentry.data[CONF_LOCAL_ID] for subentry in valid_subentries.values()
        }
        for reference in resident.dwellings:
            try:
                details = await client.get_dwelling_details(reference.id)
                known_dwellings[reference.id] = OCEADwelling.from_sources(
                    reference, details
                )
            except OCEAAuthError as err:
                raise ConfigEntryAuthFailed("OCEA account authentication failed") from err
            except OCEADataError:
                _LOGGER.warning("Ignoring an OCEA dwelling with invalid data")
            except OCEAApiError as err:
                if err.status == 401:
                    raise ConfigEntryAuthFailed("OCEA account authentication failed") from err
                if is_temporary_api_error(err):
                    retry_discovery = True
                    temporary_failure |= reference.id in configured_ids
                    _LOGGER.warning("Unable to load an OCEA dwelling; discovery will be retried")
                else:
                    _LOGGER.warning("An OCEA dwelling is inaccessible (HTTP %s)", err.status)
            except (ClientError, TimeoutError):
                retry_discovery = True
                temporary_failure |= reference.id in configured_ids
                _LOGGER.warning("Unable to load an OCEA dwelling; discovery will be retried")

        initialized = 0
        for subentry_id, subentry in valid_subentries.items():
            local_id = subentry.data[CONF_LOCAL_ID]
            model = known_dwellings.get(local_id)
            if model is None:
                _LOGGER.warning(
                    "Unable to initialize OCEA dwelling %s; it will remain unavailable",
                    subentry_id,
                )
                continue
            device_coordinator = DeviceCoordinator(hass, client, entry, model)
            pending_coordinators.append(device_coordinator)
            try:
                await device_coordinator.async_config_entry_first_refresh()
            except ConfigEntryAuthFailed:
                raise
            except ConfigEntryNotReady:
                temporary_failure = True
                _LOGGER.warning(
                    "Unable to initialize OCEA dwelling devices %s; it will remain unavailable",
                    subentry_id,
                )
                await device_coordinator.async_stop()
                if device_coordinator in pending_coordinators:
                    pending_coordinators.remove(device_coordinator)
                if not device_coordinator.pds_inventory_initialized:
                    missing_first_pds_inventory = True
                    continue
            except ConfigEntryError:
                temporary_failure = True
                _LOGGER.warning(
                    "Unable to initialize OCEA dwelling devices %s; it will remain unavailable",
                    subentry_id,
                )
                await device_coordinator.async_stop()
                if device_coordinator in pending_coordinators:
                    pending_coordinators.remove(device_coordinator)
            coordinator = OCEADataUpdateCoordinator(
                hass,
                client,
                entry,
                model,
                device_coordinator,
            )
            pending_coordinators.append(coordinator)
            try:
                await coordinator.async_config_entry_first_refresh()
            except ConfigEntryAuthFailed:
                raise
            except ConfigEntryNotReady:
                temporary_failure = True
                _LOGGER.warning(
                    "Unable to initialize OCEA dwelling %s; it will remain unavailable",
                    subentry_id,
                )
                await asyncio.gather(
                    device_coordinator.async_stop(),
                    coordinator.async_stop(),
                )
                if device_coordinator in pending_coordinators:
                    pending_coordinators.remove(device_coordinator)
                if coordinator in pending_coordinators:
                    pending_coordinators.remove(coordinator)
                continue
            except ConfigEntryError:
                _LOGGER.warning(
                    "Invalid data for OCEA dwelling %s; it will remain unavailable",
                    subentry_id,
                )
                await asyncio.gather(
                    device_coordinator.async_stop(),
                    coordinator.async_stop(),
                )
                if device_coordinator in pending_coordinators:
                    pending_coordinators.remove(device_coordinator)
                if coordinator in pending_coordinators:
                    pending_coordinators.remove(coordinator)
                continue
            else:
                initialized += 1
            if device_coordinator in pending_coordinators:
                pending_coordinators.remove(device_coordinator)
            if coordinator in pending_coordinators:
                pending_coordinators.remove(coordinator)
            history = OCEAHistoryManager(
                hass,
                client,
                coordinator,
                local_id,
                history_storage_key(local_id),
            )
            dwellings[subentry_id] = OCEADwellingRuntime(
                subentry_id,
                model,
                coordinator,
                history,
                device_coordinator,
            )

        if entry.subentries and (
            missing_first_pds_inventory
            or not initialized and temporary_failure
        ):
            raise ConfigEntryNotReady("No OCEA dwelling could be initialized")
        entry.runtime_data = OCEAAccountRuntime(session, client, dwellings, known_dwellings)
        if dwellings:
            await translation.async_get_translations(hass, hass.config.language, "device", {DOMAIN})
        for dwelling in dwellings.values():
            coordinator = dwelling.coordinator

            @callback
            def sync_devices(
                dwelling: OCEADwellingRuntime = dwelling,
            ) -> None:
                device_coordinator = dwelling.device_coordinator
                if device_coordinator is None:
                    return
                data = device_coordinator.data
                if entry.state is ConfigEntryState.UNLOAD_IN_PROGRESS or data is None:
                    return
                register_meter_devices(
                    hass, entry.entry_id, dwelling.subentry_id, dwelling.local_id,
                    data.meters,
                    preserve_existing_parent=not device_coordinator.device_data_available,
                    uncertain_pds_ids=set(data.uncertain_pds_ids),
                    physical_devices=data.physical_devices,
                    independent_device_inventory=(
                        not data.pds_inventory_complete
                        and data.physical_device_inventory_complete
                    ),
                )
                if entry.state is ConfigEntryState.LOADED:
                    hass.async_create_task(
                        device_coordinator.async_cleanup_missing_pds(dwelling.subentry_id)
                    )
                    hass.async_create_task(
                        device_coordinator.async_cleanup_missing_devices(dwelling.subentry_id)
                    )

            sync_devices()
            device_coordinator = (
                dwelling.device_coordinator
            )
            if device_coordinator is None:
                continue
            entry.async_on_unload(
                device_coordinator.async_add_listener(sync_devices)
            )
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        for dwelling in dwellings.values():
            await dwelling.device_coordinator.async_cleanup_missing_pds(
                dwelling.subentry_id, during_setup=True
            )
            await dwelling.device_coordinator.async_cleanup_missing_devices(
                dwelling.subentry_id, during_setup=True
            )
        for dwelling in dwellings.values():
            dwelling.history.async_start()
        entry.async_on_unload(stop_runtime)
        if retry_discovery:
            @callback
            def retry_dwelling_discovery(_now: datetime) -> None:
                hass.config_entries.async_schedule_reload(entry.entry_id)

            entry.async_on_unload(
                async_call_later(
                    hass, timedelta(seconds=DEFAULT_SCAN_INTERVAL), retry_dwelling_discovery
                )
            )
    except BaseException:
        coordinators = [
            coordinator
            for dwelling in dwellings.values()
            for coordinator in (dwelling.device_coordinator, dwelling.coordinator)
            if coordinator is not None
        ]
        coordinators.extend(pending_coordinators)

        async def stop_coordinator(coordinator: DeviceCoordinator | OCEADataUpdateCoordinator) -> None:
            result = coordinator.async_stop()
            if inspect.isawaitable(result):
                await result

        await asyncio.gather(*(
            stop_coordinator(coordinator)
            for index, coordinator in enumerate(coordinators)
            if not any(
                coordinator is previous
                for previous in coordinators[:index]
            )
        ))
        for dwelling in dwellings.values():
            await dwelling.history.async_stop()
        session.detach()
        raise
    return True


async def async_unload_entry(hass: HomeAssistant, entry: OCEAConfigEntry) -> bool:
    """Unload all dwelling entities."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: OCEAConfigEntry, device: dr.DeviceEntry
) -> bool:
    """Allow explicit removal only for an absent PDS or obsolete physical meter."""
    if entry.state is not ConfigEntryState.LOADED:
        return False
    subentries = device.config_entries_subentries.get(entry.entry_id, set())
    if len(subentries) != 1:
        return False
    dwelling = entry.runtime_data.dwellings.get(next(iter(subentries)))
    if dwelling is None:
        return False
    identifiers = [identifier for domain, identifier in device.identifiers if domain == DOMAIN]
    if len(identifiers) != 1:
        return False
    registry = dr.async_get(hass)

    @callback
    def can_remove() -> bool:
        current = registry.async_get(device.id)
        return (
            current is not None
            and current.config_entries_subentries.get(entry.entry_id) == subentries
            and not any(
                other.via_device_id == device.id for other in registry.devices.values()
            )
        )

    identifier = identifiers[0]
    if identifier.startswith("pds_"):
        return await dwelling.device_coordinator.async_remove_missing_pds(
            identifier.removeprefix("pds_"), can_remove
        )
    if identifier.startswith("device_"):
        device_id = identifier.removeprefix("device_")
        if not await dwelling.device_coordinator.async_is_obsolete_device(device_id):
            return False
        return can_remove() and all(
            meter.meter.device is None or meter.meter.device.id != device_id
            for runtime in entry.runtime_data.dwellings.values()
            if runtime.coordinator.data is not None
            for meter in runtime.coordinator.data.meters.values()
        )
    return False


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove private dwelling caches, leaving Recorder statistics intact."""
    ir.async_delete_issue(hass, DOMAIN, f"legacy_entry_{entry.entry_id}")
    await history_store(hass, entry.entry_id).async_remove()
    known_ids = entry.data.get(CONF_KNOWN_LOCAL_IDS, [])
    local_ids = {
        local_id for local_id in known_ids if isinstance(local_id, str)
    } if isinstance(known_ids, list) else set()
    if isinstance((legacy_local_id := entry.data.get(CONF_LOCAL_ID)), str):
        # An interrupted migration may have copied the cache before saving the entry.
        local_ids.add(legacy_local_id)
    local_ids.update(
        local_id
        for subentry in entry.subentries.values()
        if isinstance((local_id := subentry.data.get(CONF_LOCAL_ID)), str)
    )
    for local_id in local_ids:
        if not _dwelling_used_by_other_entry(hass, entry, local_id):
            await history_store(hass, history_storage_key(local_id)).async_remove()
