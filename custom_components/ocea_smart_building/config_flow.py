"""Config flow for OCEA Smart Building integration."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone

import voluptuous as vol
from aiohttp import ClientError, CookieJar
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigSubentryFlow,
    SubentryFlowResult,
)
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import AbortFlow, FlowResult
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.translation import async_get_translations

from .const import (
    CONF_LOCAL_ID,
    DOMAIN,
    LEGACY_TRANSITION_KEY,
    PASSWORD_NOT_CHANGED,
    SUBENTRY_TYPE_DWELLING,
    UA,
)
from .ocea import (
    OCEAApiClient,
    OCEAApiError,
    OCEAAuthError,
    OCEADataError,
    OCEADwelling,
    OCEADwellingReference,
    OCEAResident,
    OCEAResidentIdentityError,
)

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _DwellingChoice:
    """A dwelling and its user-facing presentation."""

    local_id: str
    title: str
    label: str


async def _accessible_dwellings(
    client: OCEAApiClient, dwellings: tuple[OCEADwellingReference, ...]
) -> list[OCEADwellingReference]:
    """Check each distinct dwelling without masking other API failures."""
    accessible = []
    for dwelling in dwellings:
        try:
            await client.check_dwelling_access(dwelling.id)
        except OCEADataError:
            _LOGGER.warning("Ignoring an OCEA dwelling with invalid access data")
        except OCEAApiError as err:
            if (
                err.status is None
                or err.status in (401, 408, 429)
                or err.status >= 500
            ):
                raise
            _LOGGER.warning("An OCEA dwelling is inaccessible (HTTP %s)", err.status)
        else:
            accessible.append(dwelling)
    return accessible


async def _known_dwellings(
    client: OCEAApiClient, dwellings: list[OCEADwellingReference]
) -> dict[str, OCEADwelling]:
    """Build the complete dwellings accessible to the resident, keyed by local ID."""
    known: dict[str, OCEADwelling] = {}
    for reference in dwellings:
        try:
            details = await client.get_dwelling_details(reference.id)
            known[reference.id] = OCEADwelling.from_sources(reference, details)
        except OCEADataError:
            _LOGGER.warning("Ignoring an invalid OCEA dwelling")
        except OCEAApiError as err:
            if (
                err.status is None
                or err.status in (401, 408, 429)
                or err.status >= 500
            ):
                raise
            _LOGGER.warning("An OCEA dwelling is inaccessible (HTTP %s)", err.status)
    return known


async def _dwelling_choices(
    hass: HomeAssistant, known: dict[str, OCEADwelling]
) -> dict[str, _DwellingChoice]:
    """Present each known dwelling once, keyed by local ID."""
    if not known:
        return {}
    prefix = f"component.{DOMAIN}.selector.dwelling.options"
    translations = await async_get_translations(
        hass, hass.config.language, "selector", {DOMAIN}
    )
    no_address = translations.get(f"{prefix}.no_address")
    if not no_address:
        entry_translations = await async_get_translations(
            hass, hass.config.language, "config_subentries", {DOMAIN}
        )
        no_address = entry_translations.get(
            f"component.{DOMAIN}.config_subentries.{SUBENTRY_TYPE_DWELLING}.entry_type"
        ) or "Dwelling"
    now = datetime.now(timezone.utc)
    choices = {}
    for index, dwelling in enumerate(known.values(), 1):
        status = dwelling.status(now).value
        status_label = translations.get(f"{prefix}.{status}")
        title = dwelling.format_display_name(
            building_label=translations.get(f"{prefix}.building", "Building"),
            floor_label=translations.get(f"{prefix}.floor", "Floor"),
            door_label=translations.get(f"{prefix}.door", "Door"),
            no_address=no_address,
        )
        label = f"{index}. {title}"
        if status_label:
            label = f"{label} — {status_label}"
        choices[dwelling.id] = _DwellingChoice(dwelling.id, title, label)
    return choices


def _choice_selector(choices: dict[str, _DwellingChoice]) -> SelectSelector:
    """Construct a selector from the same choices used for entry titles."""
    return SelectSelector(
        SelectSelectorConfig(
            options=[
                SelectOptionDict(value=choice.local_id, label=choice.label)
                for choice in choices.values()
            ]
        )
    )


def _configured_local_ids(hass: HomeAssistant) -> set[str]:
    """Return dwelling IDs stored by this integration, including legacy entries."""
    local_ids = set()
    for entry in hass.config_entries.async_entries(DOMAIN):
        if local_id := entry.data.get(CONF_LOCAL_ID):
            local_ids.add(local_id)
        local_ids.update(
            subentry.data[CONF_LOCAL_ID]
            for subentry in entry.subentries.values()
            if CONF_LOCAL_ID in subentry.data
        )
    return local_ids


def _has_incompatible_entries(hass: HomeAssistant) -> bool:
    """Prevent duplicate accounts until incompatible entries are removed."""
    return any(
        entry.version < 3 or LEGACY_TRANSITION_KEY in entry.data
        for entry in hass.config_entries.async_entries(DOMAIN)
    )


def _has_pending_identity(hass: HomeAssistant) -> bool:
    """Prevent creating a duplicate while an account identity is unresolved."""
    return any(
        entry.version == 3 and entry.unique_id is None
        for entry in hass.config_entries.async_entries(DOMAIN)
    )


def _subentry_data(local_id: str, title: str) -> dict[str, object]:
    """Build the public config-flow shape for one dwelling subentry."""
    return {
        "data": {CONF_LOCAL_ID: local_id},
        "subentry_type": SUBENTRY_TYPE_DWELLING,
        "title": title,
        "unique_id": local_id,
    }


class OCEASmartBuildingConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle account configuration and credentials."""

    VERSION = 3

    _pending_data: dict[str, str]
    _pending_name: str
    _pending_resident_id: str
    _dwelling_choices: dict[str, _DwellingChoice]

    def _resident_matches_entry(
        self, entry: ConfigEntry, resident_id: str, resident: OCEAResident, email: str
    ) -> bool:
        """Validate an established identity or recover an uninitialized legacy one."""
        if entry.unique_id is not None:
            return entry.unique_id == resident_id
        if email.strip().casefold() != entry.data[CONF_EMAIL].strip().casefold():
            return False
        existing = self.hass.config_entries.async_entry_for_domain_unique_id(
            DOMAIN, resident_id
        )
        if existing is not None and existing.entry_id != entry.entry_id:
            return False
        local_ids = {
            subentry.data[CONF_LOCAL_ID] for subentry in entry.subentries.values()
        }
        if not local_ids.intersection(dwelling.id for dwelling in resident.dwellings):
            return False
        self.hass.config_entries.async_update_entry(entry, unique_id=resident_id)
        return True

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Return the configuration flow available for each dwelling."""
        return {SUBENTRY_TYPE_DWELLING: OCEADwellingSubentryFlow}

    def _async_update_account_and_abort(
        self,
        entry: ConfigEntry,
        *,
        title: str,
        data_updates: dict[str, str],
        reload_even_if_unchanged: bool,
    ) -> FlowResult:
        """Update account data and reload via the registered listener when loaded."""
        if entry.update_listeners:
            if (
                reload_even_if_unchanged
                and title == entry.title
                and all(entry.data.get(key) == value for key, value in data_updates.items())
            ):
                self.hass.config_entries.async_schedule_reload(entry.entry_id)
            return self.async_update_and_abort(
                entry,
                title=title,
                data_updates=data_updates,
            )
        return self.async_update_reload_and_abort(
            entry,
            title=title,
            data_updates=data_updates,
            reload_even_if_entry_is_unchanged=reload_even_if_unchanged,
        )

    async def _create_account_entry(self, local_id: str, title: str) -> FlowResult:
        """Create an account entry and its first validated dwelling subentry."""
        if _has_incompatible_entries(self.hass):
            return self.async_abort(reason="legacy_entry")
        if _has_pending_identity(self.hass):
            return self.async_abort(reason="migration_pending")
        await self.async_set_unique_id(self._pending_resident_id)
        self._abort_if_unique_id_configured(error="account_already_configured")
        if local_id in _configured_local_ids(self.hass):
            return self.async_abort(reason="already_configured")
        data = self._pending_data
        name = self._pending_name
        self._pending_data = {}
        self._pending_name = ""
        self._dwelling_choices = {}
        return self.async_create_entry(
            title=f"OCEA - {name}" if name else "OCEA Smart Building",
            data=data,
            subentries=[_subentry_data(local_id, title)],
        )

    async def async_step_user(
        self, user_input: dict[str, str] | None = None
    ) -> FlowResult:
        """Validate credentials and discover the account's accessible dwellings."""
        if _has_incompatible_entries(self.hass):
            return self.async_abort(reason="legacy_entry")
        if _has_pending_identity(self.hass):
            return self.async_abort(reason="migration_pending")
        errors: dict[str, str] = {}
        self._dwelling_choices = {}
        if user_input is not None:
            session = async_create_clientsession(
                self.hass,
                auto_cleanup=False,
                connector_owner=False,
                cookie_jar=CookieJar(quote_cookie=False),
            )
            client = OCEAApiClient(
                email=user_input[CONF_EMAIL],
                password=user_input[CONF_PASSWORD],
                user_agent=UA,
                session=session,
            )

            try:
                await client.validate_credentials()
                resident = await client.get_resident()
                resident_id = resident.id
                await self.async_set_unique_id(resident_id)
                self._abort_if_unique_id_configured(error="account_already_configured")
                if not resident.dwellings:
                    errors["base"] = "no_occupation"
                else:
                    accessible = await _accessible_dwellings(client, resident.dwellings)
                    if not accessible:
                        errors["base"] = "no_dwelling_access"
                    else:
                        configured = _configured_local_ids(self.hass)
                        available = [
                            dwelling for dwelling in accessible
                            if dwelling.id not in configured
                        ]
                        if not available:
                            return self.async_abort(reason="already_configured")
                        self._dwelling_choices = await _dwelling_choices(
                            self.hass, await _known_dwellings(client, available)
                        )
                        if not self._dwelling_choices:
                            errors["base"] = "no_dwelling_access"
            except OCEAResidentIdentityError:
                errors["base"] = "invalid_resident_id"
            except OCEAAuthError:
                errors["base"] = "invalid_auth"
            except OCEAApiError as err:
                errors["base"] = "invalid_auth" if err.status == 401 else "cannot_connect"
            except (ClientError, TimeoutError):
                errors["base"] = "cannot_connect"
            except AbortFlow:
                raise
            except Exception:  # noqa: BLE001
                _LOGGER.error("Unexpected error during config flow")
                errors["base"] = "unknown"
            finally:
                session.detach()

            if not errors:
                self._pending_data = {
                    CONF_EMAIL: user_input[CONF_EMAIL],
                    CONF_PASSWORD: user_input[CONF_PASSWORD],
                }
                self._pending_name = resident.name
                self._pending_resident_id = resident_id
                if len(self._dwelling_choices) == 1:
                    choice = next(iter(self._dwelling_choices.values()))
                    return await self._create_account_entry(choice.local_id, choice.title)
                return await self.async_step_dwelling()

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_EMAIL): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.EMAIL, autocomplete="email")
                    ),
                    vol.Required(CONF_PASSWORD): TextSelector(
                        TextSelectorConfig(
                            type=TextSelectorType.PASSWORD, autocomplete="current-password"
                        )
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_dwelling(
        self, user_input: dict[str, str] | None = None
    ) -> FlowResult:
        """Choose explicitly among the accessible dwellings."""
        if user_input is not None:
            choice = self._dwelling_choices.get(user_input[CONF_LOCAL_ID])
            if choice is None:
                return self.async_abort(reason="already_configured")
            return await self._create_account_entry(choice.local_id, choice.title)
        return self.async_show_form(
            step_id="dwelling",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_LOCAL_ID): _choice_selector(self._dwelling_choices)
                }
            ),
        )

    async def async_step_reauth(self, entry_data: dict[str, object]) -> FlowResult:
        """Handle account reauthentication."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, str] | None = None
    ) -> FlowResult:
        """Validate credentials and restore access to all configured dwellings."""
        entry = self._get_reauth_entry()
        if entry.version < 3 or LEGACY_TRANSITION_KEY in entry.data:
            return self.async_abort(reason="legacy_entry")
        errors: dict[str, str] = {}

        if user_input is not None:
            session = async_create_clientsession(
                self.hass,
                auto_cleanup=False,
                connector_owner=False,
                cookie_jar=CookieJar(quote_cookie=False),
            )
            client = OCEAApiClient(
                email=user_input[CONF_EMAIL],
                password=user_input[CONF_PASSWORD],
                user_agent=UA,
                session=session,
            )
            try:
                await client.validate_credentials()
                resident = await client.get_resident()
                resident_id = resident.id
                if not self._resident_matches_entry(
                    entry, resident_id, resident, user_input[CONF_EMAIL]
                ):
                    errors["base"] = "account_mismatch"
            except OCEAResidentIdentityError:
                errors["base"] = "invalid_resident_id"
            except OCEAAuthError:
                errors["base"] = "invalid_auth"
            except OCEAApiError as err:
                errors["base"] = "invalid_auth" if err.status == 401 else "cannot_connect"
            except (ClientError, TimeoutError):
                errors["base"] = "cannot_connect"
            except AbortFlow:
                raise
            except Exception:  # noqa: BLE001
                _LOGGER.error("Unexpected error during reauthentication")
                errors["base"] = "unknown"
            finally:
                session.detach()

            if not errors:
                return self._async_update_account_and_abort(
                    entry,
                    title=f"OCEA - {resident.name}" if resident.name else entry.title,
                    data_updates={
                        CONF_EMAIL: user_input[CONF_EMAIL],
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                    },
                    reload_even_if_unchanged=True,
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_EMAIL): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.EMAIL, autocomplete="email")
                    ),
                    vol.Required(CONF_PASSWORD): TextSelector(
                        TextSelectorConfig(
                            type=TextSelectorType.PASSWORD, autocomplete="current-password"
                        )
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, str] | None = None
    ) -> FlowResult:
        """Handle account credential reconfiguration."""
        entry = self._get_reconfigure_entry()
        if entry.version < 3 or LEGACY_TRANSITION_KEY in entry.data:
            return self.async_abort(reason="legacy_entry")
        errors: dict[str, str] = {}

        if user_input is not None:
            email = user_input[CONF_EMAIL]
            password = user_input[CONF_PASSWORD]
            if password == PASSWORD_NOT_CHANGED:
                password = entry.data[CONF_PASSWORD]

        if user_input is not None:
            session = async_create_clientsession(
                self.hass,
                auto_cleanup=False,
                connector_owner=False,
                cookie_jar=CookieJar(quote_cookie=False),
            )
            client = OCEAApiClient(
                email=email,
                password=password,
                user_agent=UA,
                session=session,
            )
            try:
                await client.validate_credentials()
                resident = await client.get_resident()
                resident_id = resident.id
                if not self._resident_matches_entry(entry, resident_id, resident, email):
                    errors["base"] = "account_mismatch"
            except OCEAResidentIdentityError:
                errors["base"] = "invalid_resident_id"
            except OCEAAuthError:
                errors["base"] = "invalid_auth"
            except OCEAApiError as err:
                errors["base"] = "invalid_auth" if err.status == 401 else "cannot_connect"
            except (ClientError, TimeoutError):
                errors["base"] = "cannot_connect"
            except Exception:  # noqa: BLE001
                _LOGGER.error("Unexpected error during reconfiguration")
                errors["base"] = "unknown"
            else:
                if not errors:
                    return self._async_update_account_and_abort(
                        entry,
                        title=f"OCEA - {resident.name}" if resident.name else entry.title,
                        data_updates={CONF_EMAIL: email, CONF_PASSWORD: password},
                        reload_even_if_unchanged=False,
                    )
            finally:
                session.detach()

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_EMAIL,
                        default=entry.data[CONF_EMAIL],
                    ): TextSelector(
                        TextSelectorConfig(
                            type=TextSelectorType.EMAIL,
                            autocomplete="email",
                        )
                    ),
                    vol.Required(
                        CONF_PASSWORD,
                        default=PASSWORD_NOT_CHANGED,
                    ): TextSelector(
                        TextSelectorConfig(
                            type=TextSelectorType.PASSWORD,
                            autocomplete="current-password",
                        )
                    ),
                }
            ),
            errors=errors,
        )


class OCEADwellingSubentryFlow(ConfigSubentryFlow):
    """Add an accessible dwelling to an existing OCEA account."""

    _dwelling_choices: dict[str, _DwellingChoice]

    def _create_dwelling(self, choice: _DwellingChoice) -> SubentryFlowResult:
        if self._get_entry().version < 3 or LEGACY_TRANSITION_KEY in self._get_entry().data:
            return self.async_abort(reason="legacy_entry")
        local_id = choice.local_id
        if local_id in _configured_local_ids(self.hass):
            return self.async_abort(reason="already_configured")
        return self.async_create_entry(
            title=choice.title,
            data={CONF_LOCAL_ID: local_id},
            unique_id=local_id,
        )

    async def async_step_user(
        self, user_input: dict[str, str] | None = None
    ) -> SubentryFlowResult:
        """Select and validate a dwelling using the parent account."""
        entry = self._get_entry()
        if entry.version < 3 or LEGACY_TRANSITION_KEY in entry.data:
            return self.async_abort(reason="legacy_entry")
        if user_input is not None:
            local_id = user_input[CONF_LOCAL_ID]
            choice = self._dwelling_choices.get(local_id)
            if choice is None:
                return self.async_abort(reason="already_configured")
            return self._create_dwelling(choice)

        errors: dict[str, str] = {}
        self._dwelling_choices = {}

        session = async_create_clientsession(
            self.hass,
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
            if resident.id != entry.unique_id:
                return self.async_abort(reason="account_mismatch")
            if not resident.dwellings:
                return self.async_abort(reason="no_occupation")
            accessible = await _accessible_dwellings(client, resident.dwellings)
            configured_ids = _configured_local_ids(self.hass)
            available = [
                dwelling
                for dwelling in accessible
                if dwelling.id not in configured_ids
            ]
            if not available and accessible:
                return self.async_abort(reason="already_configured")
            elif not available:
                errors["base"] = "no_dwelling_access"
            else:
                self._dwelling_choices = await _dwelling_choices(
                    self.hass, await _known_dwellings(client, available)
                )
                if not self._dwelling_choices:
                    errors["base"] = "no_dwelling_access"
                elif len(self._dwelling_choices) == 1:
                    return self._create_dwelling(next(iter(self._dwelling_choices.values())))
        except OCEAResidentIdentityError:
            errors["base"] = "invalid_resident_id"
        except OCEAAuthError:
            errors["base"] = "invalid_auth"
        except OCEAApiError as err:
            errors["base"] = "invalid_auth" if err.status == 401 else "cannot_connect"
        except (ClientError, TimeoutError):
            errors["base"] = "cannot_connect"
        except Exception:  # noqa: BLE001
            _LOGGER.error("Unexpected error while discovering OCEA dwellings")
            errors["base"] = "unknown"
        finally:
            session.detach()

        if errors:
            return self.async_abort(reason=errors["base"])
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {vol.Required(CONF_LOCAL_ID): _choice_selector(self._dwelling_choices)}
            ),
        )
