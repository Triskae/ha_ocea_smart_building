"""The OCEA Smart Building integration."""

from __future__ import annotations

import asyncio
import logging

from aiohttp import ClientError, CookieJar
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
)
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .const import (
    CONF_KNOWN_LOCAL_IDS,
    CONF_LOCAL_ID,
    DOMAIN,
    LEGACY_TRANSITION_KEY,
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


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Reject old schemas rather than guessing the resident identity."""
    _report_incompatible_entry(hass, entry)
    _LOGGER.error("Legacy OCEA configuration must be removed and configured again")
    return False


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
    if LEGACY_TRANSITION_KEY in entry.data:
        _report_incompatible_entry(hass, entry)
        raise ConfigEntryError(
            "Legacy OCEA configuration must be removed and configured again"
        )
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
        if resident.require_resident_id() != entry.unique_id:
            raise ConfigEntryAuthFailed("OCEA resident does not match the configured account")
    except OCEAResidentIdentityError as err:
        session.detach()
        raise ConfigEntryError("OCEA resident identity could not be verified") from err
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
    ir.async_delete_issue(hass, DOMAIN, f"legacy_entry_{entry.entry_id}")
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
