"""The OCEA Smart Building integration."""

from __future__ import annotations

import asyncio
import logging
from types import MappingProxyType

from aiohttp import ClientError, CookieJar
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.translation import async_get_translations

from .const import (
    CONF_KNOWN_LOCAL_IDS,
    CONF_LOCAL_ID,
    DOMAIN,
    SUBENTRY_TYPE_DWELLING,
    UA,
    account_unique_id,
)
from .coordinator import (
    OCEAAccountRuntime,
    OCEAConfigEntry,
    OCEADataUpdateCoordinator,
    OCEADwellingRuntime,
)
from .history import OCEAHistoryManager, history_storage_key, history_store
from .ocea import OCEAApiClient, OCEAApiError, OCEAAuthError

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BINARY_SENSOR]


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


async def _migrate_history_store(
    hass: HomeAssistant, legacy_entry_id: str, local_id: str
) -> bool:
    """Copy the entry-keyed history cache to its stable dwelling key."""
    legacy_store = history_store(hass, legacy_entry_id)
    data = await legacy_store.async_load()
    if data is None:
        return True
    dwelling_store = history_store(hass, history_storage_key(local_id))
    destination = await dwelling_store.async_load()
    if destination is None:
        await dwelling_store.async_save(data)
        destination = await dwelling_store.async_load()
    if destination != data:
        _LOGGER.error("Cannot migrate OCEA history: destination cache differs")
        return False
    await legacy_store.async_remove()
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate legacy dwelling entries to account entries and dwelling subentries."""
    if entry.version >= 3:
        return True

    local_id = entry.data.get(CONF_LOCAL_ID)
    email = entry.data.get(CONF_EMAIL)
    if not isinstance(local_id, str) or not local_id.strip():
        _LOGGER.error("Cannot migrate OCEA entry: dwelling identifier is missing")
        return False
    if not isinstance(email, str) or not email.strip():
        _LOGGER.error("Cannot migrate OCEA entry: account email is missing")
        return False

    parent_id = account_unique_id(email)
    for existing in hass.config_entries.async_entries(DOMAIN):
        if existing.entry_id == entry.entry_id:
            continue
        existing_email = existing.data.get(CONF_EMAIL)
        if isinstance(existing_email, str) and account_unique_id(existing_email) == parent_id:
            continue
        if existing.data.get(CONF_LOCAL_ID) == local_id or _find_dwelling_subentry(
            existing, local_id
        ):
            _LOGGER.error("Cannot migrate OCEA dwelling already configured by another account")
            return False
    if not await _migrate_history_store(hass, entry.entry_id, local_id):
        return False
    parent = hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, parent_id)
    if parent is not None and parent.entry_id != entry.entry_id:
        subentry = _find_dwelling_subentry(parent, local_id)
        if subentry is None:
            subentry = ConfigSubentry(
                data=MappingProxyType({CONF_LOCAL_ID: local_id}),
                subentry_type=SUBENTRY_TYPE_DWELLING,
                title=await _dwelling_fallback_title(hass),
                unique_id=local_id,
            )
            hass.config_entries.async_add_subentry(parent, subentry)
        _transfer_legacy_registry(hass, entry, parent, subentry)
        _LOGGER.warning(
            "A legacy OCEA dwelling was transferred to its account entry. "
            "Review the account entry, then remove the failed legacy entry."
        )
        return False

    subentry = _find_dwelling_subentry(entry, local_id)
    if subentry is None:
        subentry = ConfigSubentry(
            data=MappingProxyType({CONF_LOCAL_ID: local_id}),
            subentry_type=SUBENTRY_TYPE_DWELLING,
            title=await _dwelling_fallback_title(hass),
            unique_id=local_id,
        )
        hass.config_entries.async_add_subentry(entry, subentry)
    _transfer_legacy_registry(hass, entry, entry, subentry)
    hass.config_entries.async_update_entry(
        entry,
        data={key: value for key, value in entry.data.items() if key != CONF_LOCAL_ID},
        unique_id=parent_id,
        version=3,
    )
    return True


async def _async_update_listener(hass: HomeAssistant, entry: OCEAConfigEntry) -> None:
    """Clean removed dwelling caches and reload after entry changes."""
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
    if known_ids != current_ids:
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_KNOWN_LOCAL_IDS: sorted(current_ids)},
        )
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
    dwellings: dict[str, OCEADwellingRuntime] = {}
    current_ids = {
        str(subentry.data[CONF_LOCAL_ID])
        for subentry in entry.subentries.values()
        if CONF_LOCAL_ID in subentry.data
        and isinstance(subentry.data[CONF_LOCAL_ID], str)
    }
    if CONF_KNOWN_LOCAL_IDS not in entry.data:
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_KNOWN_LOCAL_IDS: sorted(current_ids)},
        )
    if _async_update_listener not in entry.update_listeners:
        entry.add_update_listener(_async_update_listener)

    async def stop_runtime() -> None:
        errors = await asyncio.gather(
            *(dwelling.history.async_stop() for dwelling in dwellings.values()),
            return_exceptions=True,
        )
        removed = set(dwellings) - set(entry.subentries)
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
                    "Unable to initialize OCEA dwelling %s; it will remain unavailable",
                    local_id,
                )
            except (ConfigEntryNotReady, ClientError, TimeoutError) as err:
                _LOGGER.warning(
                    "Unable to initialize OCEA dwelling %s; it will remain unavailable: %s",
                    local_id,
                    err,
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
    if entry.subentries:
        for subentry in entry.subentries.values():
            if local_id := subentry.data.get(CONF_LOCAL_ID):
                await history_store(hass, history_storage_key(local_id)).async_remove()
    await history_store(hass, entry.entry_id).async_remove()
