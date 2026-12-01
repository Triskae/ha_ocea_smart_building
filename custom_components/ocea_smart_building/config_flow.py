"""Config flow for OCEA Smart Building integration."""

from __future__ import annotations

import logging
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
    PASSWORD_NOT_CHANGED,
    SUBENTRY_TYPE_DWELLING,
    UA,
    account_unique_id,
)
from .ocea import (
    OCEAAddress,
    OCEAApiClient,
    OCEAApiError,
    OCEAAuthError,
    OCEADwelling,
)

_LOGGER = logging.getLogger(__name__)


def _format_address(address: OCEAAddress | None) -> str | None:
    """Format the available address fields for the dwelling selector."""
    if address is None:
        return None
    parts = (
        address.street_number,
        address.complement,
        address.postal_code,
        address.city,
        address.country,
    )
    return ", ".join(part.strip() for part in parts if part and part.strip()) or None


def _fallback_address_title(hass: HomeAssistant) -> str:
    """Return a local fallback title if translations are unavailable."""
    return "Adresse indisponible" if hass.config.language.lower().startswith("fr") else "Address unavailable"


def _fallback_status_title(hass: HomeAssistant, status: str) -> str:
    """Return a local fallback status label if translations are unavailable."""
    if hass.config.language.lower().startswith("fr"):
        return {
            "current": "Occupation en cours",
            "future": "Occupation à venir",
            "ended": "Occupation terminée",
            "unknown": "Statut inconnu",
        }.get(status, "Statut inconnu")
    return {
        "current": "Current occupation",
        "future": "Upcoming occupation",
        "ended": "Ended occupation",
        "unknown": "Unknown status",
    }.get(status, "Unknown status")


async def _accessible_dwellings(
    client: OCEAApiClient, dwellings: tuple[OCEADwelling, ...]
) -> list[OCEADwelling]:
    """Check each distinct dwelling without masking other API failures."""
    accessible = []
    for dwelling in dwellings:
        try:
            await client.check_dwelling_access(dwelling.local_id)
        except OCEAApiError as err:
            if err.status != 403:
                raise
        else:
            accessible.append(dwelling)
    return accessible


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


def _account_is_configured(hass: HomeAssistant, email: str) -> bool:
    """Return whether this account already has an entry, including legacy entries."""
    account_id = account_unique_id(email)
    return any(
        entry.unique_id == account_id
        or (
            isinstance((stored_email := entry.data.get(CONF_EMAIL)), str)
            and account_unique_id(stored_email) == account_id
        )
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
    _dwelling_options: list[SelectOptionDict]
    _dwelling_titles: dict[str, str]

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
        email = self._pending_data[CONF_EMAIL]
        await self.async_set_unique_id(account_unique_id(email))
        self._abort_if_unique_id_configured(error="account_already_configured")
        if _account_is_configured(self.hass, email):
            return self.async_abort(reason="account_already_configured")
        if local_id in _configured_local_ids(self.hass):
            return self.async_abort(reason="already_configured")
        data = self._pending_data
        name = self._pending_name
        self._pending_data = {}
        self._pending_name = ""
        self._dwelling_options = []
        self._dwelling_titles = {}
        return self.async_create_entry(
            title=f"OCEA - {name}" if name else "OCEA Smart Building",
            data=data,
            subentries=[_subentry_data(local_id, title)],
        )

    async def async_step_user(
        self, user_input: dict[str, str] | None = None
    ) -> FlowResult:
        """Validate credentials and discover the account's accessible dwellings."""
        errors: dict[str, str] = {}
        self._dwelling_titles = {}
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
                if not resident.dwellings:
                    errors["base"] = "no_occupation"
                else:
                    dwellings = await _accessible_dwellings(client, resident.dwellings)
                    if not dwellings:
                        errors["base"] = "no_dwelling_access"
                    else:
                        options: list[tuple[OCEADwelling, str | None]] = []
                        for dwelling in dwellings:
                            if len(dwellings) == 1:
                                options.append((dwelling, None))
                                continue
                            try:
                                details = await client.get_dwelling_details(
                                    dwelling.local_id
                                )
                            except OCEAApiError as err:
                                if err.status != 403:
                                    raise
                            else:
                                options.append(
                                    (dwelling, _format_address(details.address))
                                )
                        if not options:
                            errors["base"] = "no_dwelling_access"
                        elif len(options) > 1:
                            prefix = f"component.{DOMAIN}.selector.dwelling.options"
                            now = datetime.now(timezone.utc)
                            try:
                                translations = await async_get_translations(
                                    self.hass, self.hass.config.language, "selector", {DOMAIN}
                                )
                                no_address = translations[f"{prefix}.no_address"]
                                status_labels = {
                                    status: translations[f"{prefix}.{status}"]
                                    for status in (
                                        "current",
                                        "future",
                                        "ended",
                                        "unknown",
                                    )
                                }
                            except Exception:  # noqa: BLE001
                                no_address = _fallback_address_title(self.hass)
                                status_labels = {
                                    status: _fallback_status_title(self.hass, status)
                                    for status in (
                                        "current",
                                        "future",
                                        "ended",
                                        "unknown",
                                    )
                                }
                            self._dwelling_options = [
                                SelectOptionDict(
                                    value=dwelling.local_id,
                                    label=(
                                        f"{index}. "
                                        f"{address or no_address}"
                                        f" — "
                                        f"{status_labels[dwelling.status(now).value]}"
                                    ),
                                )
                                for index, (dwelling, address) in enumerate(options, 1)
                            ]
                            self._dwelling_titles = {
                                dwelling.local_id: address
                                or no_address
                                for dwelling, address in options
                            }
            except OCEAAuthError:
                errors["base"] = "invalid_auth"
            except OCEAApiError as err:
                errors["base"] = "invalid_auth" if err.status == 401 else "cannot_connect"
            except (ClientError, TimeoutError):
                errors["base"] = "cannot_connect"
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
                if len(options) == 1:
                    address = options[0][1]
                    if address is None:
                        try:
                            translations = await async_get_translations(
                                self.hass,
                                self.hass.config.language,
                                "selector",
                                {DOMAIN},
                            )
                            address = translations[
                                f"component.{DOMAIN}.selector.dwelling.options.no_address"
                            ]
                        except Exception:  # noqa: BLE001
                            address = _fallback_address_title(self.hass)
                    self._dwelling_titles[options[0][0].local_id] = address
                    return await self._create_account_entry(
                        options[0][0].local_id, address
                    )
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
            if user_input[CONF_LOCAL_ID] not in {
                option["value"] for option in self._dwelling_options
            }:
                return self.async_abort(reason="already_configured")
            return await self._create_account_entry(
                user_input[CONF_LOCAL_ID],
                self._dwelling_titles[user_input[CONF_LOCAL_ID]],
            )
        return self.async_show_form(
            step_id="dwelling",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_LOCAL_ID): SelectSelector(
                        SelectSelectorConfig(options=self._dwelling_options)
                    )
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
        errors: dict[str, str] = {}

        if user_input is not None and account_unique_id(
            user_input[CONF_EMAIL]
        ) != account_unique_id(entry.data[CONF_EMAIL]):
            errors["base"] = "account_mismatch"

        if user_input is not None and not errors:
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
                if not resident.dwellings:
                    errors["base"] = "no_occupation"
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
                    reload_even_if_unchanged=False,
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
        errors: dict[str, str] = {}

        if user_input is not None:
            email = user_input[CONF_EMAIL]
            password = user_input[CONF_PASSWORD]
            if password == PASSWORD_NOT_CHANGED:
                password = entry.data[CONF_PASSWORD]

            if account_unique_id(email) != account_unique_id(entry.data[CONF_EMAIL]):
                errors["base"] = "account_mismatch"

        if user_input is not None and not errors:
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
                if not resident.dwellings:
                    errors["base"] = "no_occupation"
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

    _dwelling_options: list[SelectOptionDict]
    _dwelling_titles: dict[str, str]

    async def async_step_user(
        self, user_input: dict[str, str] | None = None
    ) -> SubentryFlowResult:
        """Select and validate a dwelling using the parent account."""
        entry = self._get_entry()
        configured_ids = _configured_local_ids(self.hass)
        self._dwelling_titles = getattr(self, "_dwelling_titles", {})
        if user_input is not None:
            local_id = user_input[CONF_LOCAL_ID]
            if local_id not in {option["value"] for option in self._dwelling_options}:
                return self.async_abort(reason="already_configured")
            return self.async_create_entry(
                title=self._dwelling_titles.get(local_id, local_id),
                data={CONF_LOCAL_ID: local_id},
                unique_id=local_id,
            )

        errors: dict[str, str] = {}
        self._dwelling_options = []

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
            if not resident.dwellings:
                return self.async_abort(reason="no_occupation")
            accessible = await _accessible_dwellings(client, resident.dwellings)
            available = [
                dwelling
                for dwelling in accessible
                if dwelling.local_id not in configured_ids
            ]
            options: list[tuple[OCEADwelling, str | None]] = []
            for dwelling in available:
                try:
                    details = await client.get_dwelling_details(dwelling.local_id)
                except OCEAApiError as err:
                    if err.status != 403:
                        raise
                else:
                    options.append((dwelling, _format_address(details.address)))
            if available and not options:
                errors["base"] = "no_dwelling_access"
            elif not available and accessible:
                return self.async_abort(reason="already_configured")
            elif not available:
                errors["base"] = "no_dwelling_access"
            elif len(options) > 1:
                prefix = f"component.{DOMAIN}.selector.dwelling.options"
                now = datetime.now(timezone.utc)
                try:
                    translations = await async_get_translations(
                        self.hass, self.hass.config.language, "selector", {DOMAIN}
                    )
                    no_address = translations[f"{prefix}.no_address"]
                    status_labels = {
                        status: translations[f"{prefix}.{status}"]
                        for status in ("current", "future", "ended", "unknown")
                    }
                except Exception:  # noqa: BLE001
                    no_address = _fallback_address_title(self.hass)
                    status_labels = {
                        status: _fallback_status_title(self.hass, status)
                        for status in ("current", "future", "ended", "unknown")
                    }
                self._dwelling_options = [
                    SelectOptionDict(
                        value=dwelling.local_id,
                        label=(
                            f"{index}. {address or no_address}"
                            f" — {status_labels[dwelling.status(now).value]}"
                        ),
                    )
                    for index, (dwelling, address) in enumerate(options, 1)
                ]
                self._dwelling_titles = {
                    dwelling.local_id: address or no_address
                    for dwelling, address in options
                }
            if not errors and len(options) == 1:
                dwelling = options[0][0]
                address = options[0][1]
                if address is None:
                    try:
                        translations = await async_get_translations(
                            self.hass,
                            self.hass.config.language,
                            "selector",
                            {DOMAIN},
                        )
                        address = translations[
                            f"component.{DOMAIN}.selector.dwelling.options.no_address"
                        ]
                    except Exception:  # noqa: BLE001
                        address = _fallback_address_title(self.hass)
                return self.async_create_entry(
                    title=address,
                    data={CONF_LOCAL_ID: dwelling.local_id},
                    unique_id=dwelling.local_id,
                )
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
        return self.async_abort(reason="no_dwelling_access")
