"""Tests for the OCEA Smart Building config flow."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from string import Formatter
from typing import Any
from unittest.mock import ANY, AsyncMock, call, patch

import pytest
import voluptuous as vol
from aiohttp import ClientError
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_RECONFIGURE, SOURCE_USER
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult, FlowResultType
from homeassistant.helpers.selector import SelectSelector, TextSelector
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ocea_smart_building import config_flow
from custom_components.ocea_smart_building.config_flow import (
    _dwelling_choices,
    _known_dwellings,
)
from custom_components.ocea_smart_building.const import (
    CONF_LOCAL_ID,
    DOMAIN,
    LEGACY_TRANSITION_KEY,
    PASSWORD_NOT_CHANGED,
    SUBENTRY_TYPE_DWELLING,
    UA,
)
from custom_components.ocea_smart_building.ocea import (
    OCEAAddress,
    OCEAApiError,
    OCEAAuthError,
    OCEADataError,
    OCEADwellingDetails,
    OCEADwellingReference,
    OCEAResident,
    OCEAResidentIdentityError,
)

pytestmark = pytest.mark.usefixtures("real_recorder")

OLD_EMAIL = "resident@example.com"
OLD_PASSWORD = "stored-secret"
OLD_LOCAL_ID = "local-123"
OLD_TITLE = "OCEA - Alice"
RESIDENT_ID = "7bb10000-0000-4000-8000-000000000001"

RESIDENT_DATA = {
    "resident": {"id": RESIDENT_ID, "prenom": "Alice"},
    "occupations": [{"logementId": OLD_LOCAL_ID}],
}
RESIDENT = OCEAResident.from_api(RESIDENT_DATA)


def _requested(*items: OCEADwellingDetails | Exception):
    """Answer each request in order, returning details for the requested dwelling."""
    queue = list(items)

    def respond(local_id: str) -> OCEADwellingDetails:
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, Exception):
            raise item
        return replace(item, id=local_id)

    return respond


@pytest.fixture
def config_entry(hass: HomeAssistant) -> MockConfigEntry:
    """Create an account entry with one dwelling subentry."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        title=OLD_TITLE,
        unique_id=RESIDENT_ID,
        data={
            CONF_EMAIL: OLD_EMAIL,
            CONF_PASSWORD: OLD_PASSWORD,
            "access_token": "hidden-token",
        },
        subentries_data=[
            {
                "data": {CONF_LOCAL_ID: OLD_LOCAL_ID},
                "subentry_type": SUBENTRY_TYPE_DWELLING,
                "title": "Logement 1",
                "unique_id": OLD_LOCAL_ID,
            }
        ],
    )
    entry.add_to_hass(hass)
    return entry


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_user_flow_recovers_from_auth_error(hass: HomeAssistant) -> None:
    """A user can retry credentials and each attempt releases its own session."""
    with (
        patch(
            "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
        ) as client_class,
        patch("custom_components.ocea_smart_building.async_setup_entry", return_value=True),
    ):
        client_class.return_value.validate_credentials.side_effect = [
            OCEAAuthError("invalid credentials"),
            None,
        ]
        client_class.return_value.get_resident.return_value = RESIDENT
        client_class.return_value.get_dwelling_details.side_effect = _requested(OCEADwellingDetails(id="synthetic-local", address=OCEAAddress()))
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        inputs = {CONF_EMAIL: OLD_EMAIL, CONF_PASSWORD: OLD_PASSWORD}
        result = await hass.config_entries.flow.async_configure(result["flow_id"], inputs)
        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"base": "invalid_auth"}
        result = await hass.config_entries.flow.async_configure(result["flow_id"], inputs)
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["result"].unique_id == RESIDENT_ID
        assert len(result["result"].subentries) == 1
        subentry = next(iter(result["result"].subentries.values()))
        assert subentry.data[CONF_LOCAL_ID] == OLD_LOCAL_ID
        assert CONF_LOCAL_ID not in result["result"].data
        client_class.return_value.get_resident.assert_awaited_once_with()
        await hass.async_block_till_done()

    sessions = [call.kwargs["session"] for call in client_class.call_args_list]
    assert len(sessions) == 2 and sessions[0] is not sessions[1]
    assert all(session.closed for session in sessions)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_user_flow_waits_for_migrated_account_identity(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """Do not create a duplicate account while its migrated identity is unknown."""
    hass.config_entries.async_update_entry(config_entry, unique_id=None)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "migration_pending"


@pytest.mark.parametrize("resident_id", [None, "", " "])
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_user_flow_rejects_invalid_resident_identity(
    hass: HomeAssistant, resident_id: str | None
) -> None:
    """Do not create an account when its resident identity is unavailable."""
    with patch(
        "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
    ) as client_class:
        with pytest.raises(OCEAResidentIdentityError) as error:
            OCEAResident.from_api({"resident": {"id": resident_id}})
        client_class.return_value.get_resident.side_effect = error.value
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_EMAIL: OLD_EMAIL, CONF_PASSWORD: OLD_PASSWORD}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_resident_id"}
    assert not hass.config_entries.async_entries(DOMAIN)


@pytest.mark.parametrize(
    ("resident_id", "reported_id"),
    [
        (RESIDENT_ID, RESIDENT_ID),
        ("opaque-resident", "opaque-resident"),
        ("AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA", "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA"),
    ],
)
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_user_flow_deduplicates_resident_not_email(
    hass: HomeAssistant, resident_id: str, reported_id: str
) -> None:
    """A changed email cannot create a second entry for the same resident."""
    existing = MockConfigEntry(
        domain=DOMAIN, version=3, unique_id=resident_id,
        data={CONF_EMAIL: OLD_EMAIL, CONF_PASSWORD: OLD_PASSWORD},
    )
    existing.add_to_hass(hass)
    with patch(
        "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
    ) as client_class:
        client_class.return_value.get_resident.return_value = replace(RESIDENT, id=reported_id)
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_EMAIL: "other@example.com", CONF_PASSWORD: OLD_PASSWORD}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "account_already_configured"
    assert hass.config_entries.async_entries(DOMAIN) == [existing]


@pytest.mark.parametrize(
    "resident_id",
    [RESIDENT_ID, "opaque-resident", "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA"],
)
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_user_flow_allows_different_resident(hass: HomeAssistant, resident_id: str) -> None:
    """A different resident is not identified by an existing account's email."""
    existing = MockConfigEntry(
        domain=DOMAIN, version=3, unique_id="7bb10000-0000-4000-8000-000000000002",
        data={CONF_EMAIL: OLD_EMAIL, CONF_PASSWORD: OLD_PASSWORD},
    )
    existing.add_to_hass(hass)
    with (
        patch(
            "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
        ) as client_class,
        patch("custom_components.ocea_smart_building.async_setup_entry", return_value=True),
    ):
        client_class.return_value.get_resident.return_value = replace(RESIDENT, id=resident_id)
        client_class.return_value.get_dwelling_details.side_effect = _requested(OCEADwellingDetails(id="synthetic-local", address=OCEAAddress()))
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_EMAIL: OLD_EMAIL, CONF_PASSWORD: OLD_PASSWORD}
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == resident_id
    assert existing in hass.config_entries.async_entries(DOMAIN)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_user_flow_does_not_log_exception_details(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Unexpected errors may contain sensitive URLs or credentials."""
    with patch(
        "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
    ) as client_class:
        client_class.return_value.validate_credentials.side_effect = RuntimeError(
            "sensitive-placeholder"
        )
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_EMAIL: OLD_EMAIL, CONF_PASSWORD: OLD_PASSWORD}
        )
    assert result["errors"] == {"base": "unknown"}
    assert "sensitive-placeholder" not in caplog.text
    assert client_class.call_args.kwargs["session"].closed


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_reauth_recovers_from_auth_error(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """Reauthentication retries safely and keeps unrelated entry data."""
    with (
        patch(
            "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
        ) as client_class,
        patch.object(hass.config_entries, "async_schedule_reload"),
    ):
        client_class.return_value.validate_credentials.side_effect = [
            OCEAAuthError("invalid credentials"),
            None,
        ]
        client_class.return_value.get_resident.return_value = RESIDENT
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_REAUTH, "entry_id": config_entry.entry_id},
            data=dict(config_entry.data),
        )
        inputs = {CONF_EMAIL: OLD_EMAIL, CONF_PASSWORD: "replacement"}
        result = await hass.config_entries.flow.async_configure(result["flow_id"], inputs)
        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"base": "invalid_auth"}
        result = await hass.config_entries.flow.async_configure(result["flow_id"], inputs)
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "reauth_successful"
    assert config_entry.data[CONF_PASSWORD] == "replacement"
    assert config_entry.data["access_token"] == "hidden-token"
    assert all(call.kwargs["session"].closed for call in client_class.call_args_list)


@pytest.mark.parametrize("with_listener", [False, True])
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_reauth_reloads_even_when_credentials_are_unchanged(
    hass: HomeAssistant, config_entry: MockConfigEntry, with_listener: bool
) -> None:
    """Successful reauthentication resumes setup even if no entry data changed."""
    if with_listener:
        async def listener(hass: HomeAssistant, entry: MockConfigEntry) -> None:
            pass

        config_entry.add_update_listener(listener)
    with (
        patch(
            "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
        ) as client_class,
        patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload,
    ):
        client_class.return_value.get_resident.return_value = RESIDENT
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_REAUTH, "entry_id": config_entry.entry_id},
            data=dict(config_entry.data),
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_EMAIL: OLD_EMAIL, CONF_PASSWORD: OLD_PASSWORD}
        )
    assert result["reason"] == "reauth_successful"
    schedule_reload.assert_called_once_with(config_entry.entry_id)


async def _async_init_reconfigure(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> FlowResult:
    """Start a reconfigure flow for an existing entry."""
    return await hass.config_entries.flow.async_init(
        DOMAIN,
        context={
            "source": SOURCE_RECONFIGURE,
            "entry_id": config_entry.entry_id,
        },
    )


async def _async_init_reauth(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> FlowResult:
    """Start a reauthentication flow for an existing config entry."""
    return await hass.config_entries.flow.async_init(
        DOMAIN,
        context={
            "source": SOURCE_REAUTH,
            "entry_id": config_entry.entry_id,
        },
    )


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_successful_reauthentication_preserves_entry_data(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """Test reauth updates credentials without replacing hidden entry data."""
    normalized_email = f" {OLD_EMAIL.upper()} "
    with (
        patch(
            "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
        ) as client_class,
        patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload,
    ):
        client_class.return_value.get_resident.return_value = RESIDENT
        result = await _async_init_reauth(hass, config_entry)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_EMAIL: normalized_email,
                CONF_PASSWORD: "new-secret",
            },
        )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert config_entry.data[CONF_PASSWORD] == "new-secret"
    assert config_entry.data[CONF_EMAIL] == normalized_email
    assert config_entry.data["access_token"] == "hidden-token"
    assert config_entry.unique_id == RESIDENT_ID
    schedule_reload.assert_called_once_with(config_entry.entry_id)


@pytest.mark.parametrize(
    ("matching_dwelling", "email", "accepted"),
    [(True, OLD_EMAIL, True), (False, OLD_EMAIL, False), (True, "other@example.com", False)],
)
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_reauthentication_initializes_migrated_identity(
    hass: HomeAssistant, config_entry: MockConfigEntry, matching_dwelling: bool,
    email: str, accepted: bool,
) -> None:
    """Only attach new credentials to a migrated entry with a matching dwelling."""
    hass.config_entries.async_update_entry(config_entry, unique_id=None)
    resident = RESIDENT if matching_dwelling else replace(RESIDENT, dwellings=())
    with (
        patch("custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True)
        as client,
        patch.object(hass.config_entries, "async_schedule_reload"),
    ):
        client.return_value.get_resident.return_value = resident
        result = await _async_init_reauth(hass, config_entry)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_EMAIL: email, CONF_PASSWORD: "new-secret"}
        )
    if accepted:
        assert result["reason"] == "reauth_successful"
        assert config_entry.unique_id == RESIDENT_ID
    else:
        assert result["errors"] == {"base": "account_mismatch"}
        assert config_entry.unique_id is None
        assert config_entry.data[CONF_PASSWORD] == OLD_PASSWORD


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_reauthentication_rejects_another_account_with_dwelling_access(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """Access to the same dwelling does not establish the configured identity."""
    with (
        patch(
            "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
        ) as client_class,
        patch.object(hass.config_entries, "async_schedule_reload"),
    ):
        client_class.return_value.get_resident.return_value = replace(
            RESIDENT, id="7bb10000-0000-4000-8000-000000000002"
        )
        result = await _async_init_reauth(hass, config_entry)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_EMAIL: "other@example.com",
                CONF_PASSWORD: "new-secret",
            },
        )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "account_mismatch"}
    assert config_entry.data[CONF_EMAIL] == OLD_EMAIL
    assert config_entry.data[CONF_PASSWORD] == OLD_PASSWORD
    assert config_entry.unique_id == RESIDENT_ID
    client_class.return_value.get_resident.assert_awaited_once()


@pytest.mark.parametrize(
    ("exception", "expected_error"),
    [
        (OCEAApiError("server unavailable"), "cannot_connect"),
        (ClientError("network unavailable"), "cannot_connect"),
        (TimeoutError("timeout"), "cannot_connect"),
    ],
)
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_reauthentication_connection_errors(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    exception: Exception,
    expected_error: str,
) -> None:
    """Test reauth maps API and network failures to connection errors."""
    with patch(
        "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
    ) as client_class:
        client_class.return_value.validate_credentials.side_effect = exception
        result = await _async_init_reauth(hass, config_entry)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_EMAIL: OLD_EMAIL,
                CONF_PASSWORD: "new-secret",
            },
        )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": expected_error}


@pytest.mark.parametrize("source", [SOURCE_USER, SOURCE_REAUTH, SOURCE_RECONFIGURE])
@pytest.mark.parametrize(
    ("failure", "error"),
    [
        (OCEAAuthError("invalid"), "invalid_auth"),
        (OCEAApiError("unavailable"), "cannot_connect"),
        (ClientError("unavailable"), "cannot_connect"),
        (TimeoutError(), "cannot_connect"),
        (RuntimeError("unexpected"), "unknown"),
        ({}, "no_occupation"),
    ],
)
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_flows_recover_from_errors(
    hass: HomeAssistant, source: str, failure: Exception | dict, error: str
) -> None:
    """Every form error allows the same flow to complete after a retry."""
    entry = None
    context = {"source": source}
    if source != SOURCE_USER:
        entry = MockConfigEntry(
            domain=DOMAIN,
            version=3,
            unique_id=RESIDENT_ID,
            title=OLD_TITLE,
            data={
                CONF_EMAIL: OLD_EMAIL,
                CONF_PASSWORD: OLD_PASSWORD,
                "access_token": "hidden-token",
            },
            subentries_data=[
                {
                    "data": {CONF_LOCAL_ID: OLD_LOCAL_ID},
                    "subentry_type": SUBENTRY_TYPE_DWELLING,
                    "title": "Logement 1",
                    "unique_id": OLD_LOCAL_ID,
                }
            ],
        )
        entry.add_to_hass(hass)
        context["entry_id"] = entry.entry_id
    with (
        patch(
            "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
        ) as client_class,
        patch("custom_components.ocea_smart_building.async_setup_entry", return_value=True),
        patch.object(hass.config_entries, "async_schedule_reload"),
    ):
        client_class.return_value.get_dwelling_details.side_effect = _requested(OCEADwellingDetails(id="synthetic-local", address=OCEAAddress()))
        client_class.return_value.get_resident.side_effect = [
            OCEAResident.from_api({"resident": {"id": RESIDENT_ID}, **failure})
            if isinstance(failure, dict)
            else failure,
            RESIDENT,
        ]
        result = await hass.config_entries.flow.async_init(DOMAIN, context=context)
        inputs = {CONF_EMAIL: OLD_EMAIL, CONF_PASSWORD: "replacement"}
        result = await hass.config_entries.flow.async_configure(result["flow_id"], inputs)
        if isinstance(failure, dict) and source != SOURCE_USER:
            assert result["type"] is FlowResultType.ABORT
            assert result["reason"] == f"{source}_successful"
            return
        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"base": error}
        result = await hass.config_entries.flow.async_configure(result["flow_id"], inputs)
        if source == SOURCE_USER:
            assert result["type"] is FlowResultType.CREATE_ENTRY
            assert result["result"].unique_id == RESIDENT_ID
        else:
            assert result["type"] is FlowResultType.ABORT
            assert result["reason"] == f"{source}_successful"
            assert entry.data["access_token"] == "hidden-token"
        await hass.async_block_till_done()
        assert all(call.kwargs["session"].closed for call in client_class.call_args_list)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_user_flow_rejects_duplicate_dwelling(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """A dwelling cannot be added twice, even with another account."""
    with patch(
        "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
    ) as client_class:
        client_class.return_value.get_resident.return_value = replace(
            RESIDENT, id="7bb10000-0000-4000-8000-000000000002"
        )
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_EMAIL: "other@example.com", CONF_PASSWORD: "replacement"},
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_user_replaces_incompatible_entry(
    hass: HomeAssistant,
) -> None:
    """An incompatible entry must be removed before a new account is created."""
    entry = MockConfigEntry(
        domain=DOMAIN, version=1, unique_id=OLD_EMAIL,
        data={CONF_EMAIL: OLD_EMAIL, CONF_LOCAL_ID: OLD_LOCAL_ID},
    )
    entry.add_to_hass(hass)
    with (
        patch(
            "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
        ) as client_class,
        patch("custom_components.ocea_smart_building.async_setup_entry", return_value=True),
    ):
        client_class.return_value.get_resident.return_value = RESIDENT
        client_class.return_value.get_dwelling_details.side_effect = _requested(OCEADwellingDetails(id="synthetic-local", address=OCEAAddress()))
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "legacy_entry"
        client_class.assert_not_called()
        assert await hass.config_entries.async_remove(entry.entry_id)
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_EMAIL: OLD_EMAIL, CONF_PASSWORD: OLD_PASSWORD}
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["result"].unique_id == RESIDENT_ID
        assert next(iter(result["result"].subentries.values())).unique_id == OLD_LOCAL_ID
        await hass.async_block_till_done()


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (OCEAAuthError("invalid credentials"), "invalid_auth"),
        (OCEAApiError("server unavailable", status=500), "cannot_connect"),
        (TimeoutError(), "cannot_connect"),
    ],
)
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_dwelling_subentry_api_errors_abort(
    hass: HomeAssistant, failure: Exception, reason: str
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        unique_id=RESIDENT_ID,
        data={CONF_EMAIL: OLD_EMAIL, CONF_PASSWORD: OLD_PASSWORD},
        subentries_data=[
            {
                "data": {CONF_LOCAL_ID: OLD_LOCAL_ID},
                "subentry_type": SUBENTRY_TYPE_DWELLING,
                "title": "Dwelling",
                "unique_id": OLD_LOCAL_ID,
            }
        ],
    )
    entry.add_to_hass(hass)
    with patch(
        "custom_components.ocea_smart_building.config_flow.OCEAApiClient",
        autospec=True,
    ) as client_class:
        client = client_class.return_value
        client.validate_credentials.side_effect = (
            failure if isinstance(failure, OCEAAuthError) else None
        )
        if isinstance(failure, OCEAApiError):
            client.validate_credentials.side_effect = failure
        if isinstance(failure, TimeoutError):
            client.validate_credentials.side_effect = failure
        result = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_TYPE_DWELLING),
            context={"source": SOURCE_USER},
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == reason


@pytest.mark.parametrize(
    ("failure", "reason"),
    [(OCEAApiError("server unavailable", status=500), "cannot_connect"), (TimeoutError(), "cannot_connect")],
)
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_subentry_resident_lookup_errors_abort(
    hass: HomeAssistant, config_entry: MockConfigEntry, failure: Exception, reason: str
) -> None:
    """A failed dwelling listing never presents an empty selector."""
    with patch(
        "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
    ) as client_class:
        client_class.return_value.get_resident.side_effect = failure
        result = await hass.config_entries.subentries.async_init(
            (config_entry.entry_id, SUBENTRY_TYPE_DWELLING), context={"source": SOURCE_USER}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == reason


@pytest.mark.parametrize(
    ("dwellings", "denied", "reason"),
    [((), False, "no_occupation"), (RESIDENT.dwellings, True, "no_dwelling_access")],
)
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_subentry_without_available_dwellings_aborts(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    dwellings,
    denied: bool,
    reason: str,
) -> None:
    with patch(
        "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
    ) as client_class:
        client = client_class.return_value
        client.get_resident.return_value = OCEAResident(
            name="Synthetic", dwellings=dwellings, id=RESIDENT_ID
        )
        if denied:
            client.check_dwelling_access.side_effect = OCEAApiError("forbidden", status=403)
        result = await hass.config_entries.subentries.async_init(
            (config_entry.entry_id, SUBENTRY_TYPE_DWELLING), context={"source": SOURCE_USER}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == reason


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_same_account_can_add_another_dwelling(hass: HomeAssistant) -> None:
    """The same account can add a second dwelling without entering credentials."""
    existing = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        unique_id=RESIDENT_ID,
        data={CONF_EMAIL: OLD_EMAIL, CONF_PASSWORD: OLD_PASSWORD},
        subentries_data=[
            {
                "data": {CONF_LOCAL_ID: "first"},
                "subentry_type": SUBENTRY_TYPE_DWELLING,
                "title": "Logement 1",
                "unique_id": "first",
            }
        ],
    )
    existing.add_to_hass(hass)
    with patch(
        "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
    ) as client_class:
        client_class.return_value.get_resident.return_value = OCEAResident.from_api({
            "resident": {"id": RESIDENT_ID},
            "occupations": [{"logementId": "first"}, {"logementId": OLD_LOCAL_ID}]
        })
        client_class.return_value.get_dwelling_details.side_effect = _requested(
            OCEADwellingDetails(id="synthetic-local", address=OCEAAddress()),
            OCEADwellingDetails(id="synthetic-local", address=OCEAAddress()),
        )
        result = await hass.config_entries.subentries.async_init(
            (existing.entry_id, SUBENTRY_TYPE_DWELLING),
            context={"source": SOURCE_USER},
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["unique_id"] == OLD_LOCAL_ID
    assert len(existing.subentries) == 2
    assert {
        subentry.data[CONF_LOCAL_ID] for subentry in existing.subentries.values()
    } == {"first", OLD_LOCAL_ID}
    assert all(CONF_PASSWORD not in subentry.data for subentry in existing.subentries.values())
    assert client_class.call_args.kwargs["email"] == OLD_EMAIL


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_subentry_addition_blocked_for_incompatible_entry(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """Block both new and already-open flows for an incompatible entry."""
    with patch(
        "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
    ) as client_class:
        client = client_class.return_value
        client.get_resident.return_value = OCEAResident.from_api({
            "resident": {"id": RESIDENT_ID},
            "occupations": [
                {"logementId": OLD_LOCAL_ID},
                {"logementId": "first"},
                {"logementId": "second"},
            ],
        })
        client.get_dwelling_details.side_effect = _requested(OCEADwellingDetails(id="synthetic-local", address=OCEAAddress()))
        result = await hass.config_entries.subentries.async_init(
            (config_entry.entry_id, SUBENTRY_TYPE_DWELLING),
            context={"source": SOURCE_USER},
        )
        assert result["type"] is FlowResultType.FORM
        hass.config_entries.async_update_entry(
            config_entry,
            data={**config_entry.data, LEGACY_TRANSITION_KEY: "awaiting_restart"},
        )
        for outcome in (
            await hass.config_entries.subentries.async_configure(
                result["flow_id"], {CONF_LOCAL_ID: "first"}
            ),
            await hass.config_entries.subentries.async_init(
                (config_entry.entry_id, SUBENTRY_TYPE_DWELLING),
                context={"source": SOURCE_USER},
            ),
        ):
            assert outcome["type"] is FlowResultType.ABORT
            assert outcome["reason"] == "legacy_entry"
    assert len(config_entry.subentries) == 1


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_subentry_selects_one_of_multiple_available_dwellings(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """Offer only unconfigured dwellings and use the selected address as its title."""
    with patch(
        "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
    ) as client_class:
        client = client_class.return_value
        client.get_resident.return_value = OCEAResident.from_api({
            "resident": {"id": RESIDENT_ID},
            "occupations": [
                {"logementId": OLD_LOCAL_ID},
                {"logementId": "first"},
                {"logementId": "second"},
            ],
        })
        client.get_dwelling_details.side_effect = _requested(
            OCEADwellingDetails(id="synthetic-local", address=OCEAAddress(city="First city")),
            OCEADwellingDetails(id="synthetic-local", address=OCEAAddress(city="Second city")),
        )
        result = await hass.config_entries.subentries.async_init(
            (config_entry.entry_id, SUBENTRY_TYPE_DWELLING),
            context={"source": SOURCE_USER},
        )
        assert result["type"] is FlowResultType.FORM
        selector = next(iter(result["data_schema"].schema.values()))
        assert [option["value"] for option in selector.config["options"]] == ["first", "second"]
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], {CONF_LOCAL_ID: "second"}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Second city"
    assert result["unique_id"] == "second"
    assert len(config_entry.subentries) == 2


@pytest.mark.parametrize(
    "language",
    ["en", "fr"],
)
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_subentry_titles_show_location_values_without_labels(
    hass: HomeAssistant, config_entry: MockConfigEntry,
    language: str,
) -> None:
    """Keep same-address titles independent of the configured language."""
    hass.config.language = language
    with patch(
        "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
    ) as client_class:
        client = client_class.return_value
        client.get_resident.return_value = OCEAResident.from_api({
            "resident": {"id": RESIDENT_ID},
            "occupations": [{"logementId": "first"}, {"logementId": "second"}],
        })
        client.get_dwelling_details.side_effect = _requested(
            OCEADwellingDetails(
                "first", OCEAAddress(city="Paris"), building="B", floor="2", door_number="A1"
            ),
            OCEADwellingDetails(
                "second", OCEAAddress(city="Paris"), building="B", floor="2", door_number="A2"
            ),
        )
        result = await hass.config_entries.subentries.async_init(
            (config_entry.entry_id, SUBENTRY_TYPE_DWELLING), context={"source": SOURCE_USER}
        )
        assert result["type"] is FlowResultType.FORM
        selector = next(iter(result["data_schema"].schema.values()))
        options = selector.config["options"]
        assert options[0]["value"] == "first"
        assert "Paris — B / 2 / A1" in options[0]["label"]
        assert options[1]["value"] == "second"
        assert "Paris — B / 2 / A2" in options[1]["label"]
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], {CONF_LOCAL_ID: "second"}
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["title"] == "Paris — B / 2 / A2"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_subentry_all_dwellings_configured_does_not_show_empty_form(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    with patch(
        "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
    ) as client_class:
        client_class.return_value.get_resident.return_value = RESIDENT
        result = await hass.config_entries.subentries.async_init(
            (config_entry.entry_id, SUBENTRY_TYPE_DWELLING),
            context={"source": SOURCE_USER},
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    client_class.return_value.get_dwelling_details.assert_not_awaited()


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_single_initial_dwelling_uses_available_address(hass: HomeAssistant) -> None:
    with (
        patch(
            "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
        ) as client_class,
        patch("custom_components.ocea_smart_building.async_setup_entry", return_value=True),
    ):
        client_class.return_value.get_resident.return_value = RESIDENT
        client_class.return_value.get_dwelling_details.side_effect = _requested(
            OCEADwellingDetails(
                id="synthetic-local", address=OCEAAddress(city="Synthetic city")
            )
        )
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_EMAIL: OLD_EMAIL, CONF_PASSWORD: OLD_PASSWORD}
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert next(iter(result["result"].subentries.values())).title == "Synthetic city"
        await hass.async_block_till_done()


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_reconfigure_rejects_another_account_with_dwelling_access(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """A different email cannot replace the configured account identity."""
    with (
        patch(
            "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
        ) as client_class,
        patch.object(hass.config_entries, "async_schedule_reload"),
    ):
        client_class.return_value.get_resident.return_value = replace(
            RESIDENT, id="7bb10000-0000-4000-8000-000000000002"
        )
        result = await _async_init_reconfigure(hass, config_entry)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_EMAIL: "other@example.com", CONF_PASSWORD: "replacement"},
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "account_mismatch"}
    assert config_entry.data[CONF_EMAIL] == OLD_EMAIL
    assert config_entry.data[CONF_PASSWORD] == OLD_PASSWORD
    client_class.return_value.get_resident.assert_awaited_once()


@pytest.mark.parametrize("source", [SOURCE_USER, SOURCE_REAUTH, SOURCE_RECONFIGURE])
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_flows_use_validated_dwelling_when_name_missing(
    hass: HomeAssistant, source: str
) -> None:
    """The validated dwelling and fallback title stay synchronized in all flows."""
    entry = None
    context = {"source": source}
    if source != SOURCE_USER:
        entry = MockConfigEntry(
            domain=DOMAIN,
            version=3,
            unique_id=RESIDENT_ID,
            title=OLD_TITLE,
            data={
                CONF_EMAIL: OLD_EMAIL,
                CONF_PASSWORD: OLD_PASSWORD,
            },
            subentries_data=[
                {
                    "data": {CONF_LOCAL_ID: OLD_LOCAL_ID},
                    "subentry_type": SUBENTRY_TYPE_DWELLING,
                    "title": "Logement 1",
                    "unique_id": OLD_LOCAL_ID,
                }
            ],
        )
        entry.add_to_hass(hass)
        context["entry_id"] = entry.entry_id
    with (
        patch(
            "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
        ) as client_class,
        patch("custom_components.ocea_smart_building.async_setup_entry", return_value=True),
        patch.object(hass.config_entries, "async_schedule_reload"),
    ):
        client_class.return_value.get_dwelling_details.side_effect = _requested(OCEADwellingDetails(id="synthetic-local", address=OCEAAddress()))
        client_class.return_value.get_resident.return_value = OCEAResident.from_api({
            "resident": {"id": RESIDENT_ID},
            "occupations": [{"logementId": OLD_LOCAL_ID}]
        })
        result = await hass.config_entries.flow.async_init(DOMAIN, context=context)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_EMAIL: OLD_EMAIL, CONF_PASSWORD: "replacement"},
        )
        if source == SOURCE_USER:
            assert result["type"] is FlowResultType.CREATE_ENTRY
            entry = result["result"]
        else:
            assert result["type"] is FlowResultType.ABORT
            assert result["reason"] == f"{source}_successful"
        if source == SOURCE_USER:
            subentry = next(iter(entry.subentries.values()))
            assert subentry.data[CONF_LOCAL_ID] == OLD_LOCAL_ID
            assert entry.title == "OCEA Smart Building"
        else:
            assert next(iter(entry.subentries.values())).data[CONF_LOCAL_ID] == OLD_LOCAL_ID
        await hass.async_block_till_done()


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_reauth_preserves_dwelling_and_updates_title(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """Reauthentication uses the newly validated resident data."""
    with (
        patch(
            "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
        ) as client_class,
        patch.object(hass.config_entries, "async_schedule_reload"),
    ):
        client_class.return_value.get_resident.return_value = OCEAResident.from_api({
            "resident": {"id": RESIDENT_ID, "prenom": "Bob"},
            "occupations": [{"logementId": "new-dwelling"}, {"logementId": OLD_LOCAL_ID}],
        })
        result = await _async_init_reauth(hass, config_entry)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_EMAIL: OLD_EMAIL, CONF_PASSWORD: "replacement"}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert next(iter(config_entry.subentries.values())).data[CONF_LOCAL_ID] == OLD_LOCAL_ID
    assert config_entry.data["access_token"] == "hidden-token"
    assert config_entry.title == "OCEA - Bob"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_reconfigure_form_shows_existing_values_without_password(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """Test existing values are suggested without exposing the password."""
    result = await _async_init_reconfigure(hass, config_entry)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {}
    assert result["data_schema"] is not None
    defaults = result["data_schema"]({})
    assert defaults == {
        CONF_EMAIL: OLD_EMAIL,
        CONF_PASSWORD: PASSWORD_NOT_CHANGED,
    }
    assert OLD_PASSWORD not in repr(result["data_schema"])


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_successful_reconfiguration(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """Test a normalized email match updates credentials and derived title."""
    new_email = " RESIDENT@EXAMPLE.COM "
    new_password = "new-secret"
    resident_data = {
        "resident": {"id": RESIDENT_ID, "prenom": "Bob"},
        "occupations": [{"logementId": "local-456"}, {"logementId": OLD_LOCAL_ID}],
    }

    with (
        patch(
            "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
        ) as client_class,
        patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload,
    ):
        client_class.return_value.get_resident.return_value = OCEAResident.from_api(resident_data)
        result = await _async_init_reconfigure(hass, config_entry)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_EMAIL: new_email,
                CONF_PASSWORD: new_password,
            },
        )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert config_entry.data == {
        CONF_EMAIL: new_email,
        CONF_PASSWORD: new_password,
        "access_token": "hidden-token",
    }
    assert config_entry.unique_id == RESIDENT_ID
    assert config_entry.title == "OCEA - Bob"
    schedule_reload.assert_called_once_with(config_entry.entry_id)
    assert client_class.call_args.kwargs["session"].closed


@pytest.mark.parametrize(
    ("exception", "expected_error"),
    [
        (OCEAAuthError("invalid credentials"), "invalid_auth"),
        (OCEAApiError("server unavailable"), "cannot_connect"),
        (RuntimeError("unexpected"), "unknown"),
    ],
)
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_reconfigure_validation_error(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    exception: Exception,
    expected_error: str,
) -> None:
    """Test validation errors are mapped to translated error keys."""
    with patch(
        "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
    ) as client_class:
        client_class.return_value.validate_credentials.side_effect = exception
        result = await _async_init_reconfigure(hass, config_entry)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_EMAIL: OLD_EMAIL,
                CONF_PASSWORD: PASSWORD_NOT_CHANGED,
            },
        )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {"base": expected_error}
    assert config_entry.data[CONF_PASSWORD] == OLD_PASSWORD
    assert client_class.call_args.kwargs["session"].closed


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_reconfigure_preserves_secrets(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """Test an unchanged password and unshown tokens remain stored."""
    new_email = " RESIDENT@EXAMPLE.COM "

    with (
        patch(
            "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
        ) as client_class,
        patch.object(hass.config_entries, "async_schedule_reload"),
    ):
        client_class.return_value.get_resident.return_value = RESIDENT
        result = await _async_init_reconfigure(hass, config_entry)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_EMAIL: new_email,
                CONF_PASSWORD: PASSWORD_NOT_CHANGED,
            },
        )

    assert result["type"] is FlowResultType.ABORT
    assert config_entry.data[CONF_PASSWORD] == OLD_PASSWORD
    assert config_entry.data[CONF_EMAIL] == new_email
    assert config_entry.data["access_token"] == "hidden-token"
    client_class.assert_called_once_with(
        email=new_email,
        user_agent=UA,
        session=ANY,
        password=OLD_PASSWORD,
    )


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_reconfigure_without_changes_does_not_reload(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """Test an unchanged configuration is validated but not reloaded."""
    with (
        patch(
            "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
        ) as client_class,
        patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload,
    ):
        client_class.return_value.get_resident.return_value = RESIDENT
        result = await _async_init_reconfigure(hass, config_entry)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_EMAIL: OLD_EMAIL,
                CONF_PASSWORD: PASSWORD_NOT_CHANGED,
            },
        )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    schedule_reload.assert_not_called()
    client_class.return_value.validate_credentials.assert_called_once_with()


def _translation_data(language: str) -> dict[str, Any]:
    """Load a translation file."""
    path = (
        Path(__file__).parents[1]
        / "custom_components"
        / DOMAIN
        / "translations"
        / f"{language}.json"
    )
    with path.open(encoding="utf-8") as translation_file:
        return json.load(translation_file)


def test_device_translation_keys_and_placeholders_are_consistent() -> None:
    """Keep translated device names and their placeholders aligned."""
    path = Path(__file__).parents[1] / "custom_components" / DOMAIN
    filenames = ("strings.json", "translations/fr.json", "translations/en.json")
    translations = [
        json.loads((path / filename).read_text(encoding="utf-8"))["device"]
        for filename in filenames
    ]
    assert all(set(device) == set(translations[0]) for device in translations)
    placeholders = {
        "physical": "device_identity",
        "physical_cold_water": "device_identity",
        "physical_hot_water": "device_identity",
        "physical_heat": "device_identity",
        "pds": "pds_id",
    }
    for device in translations:
        for key, placeholder in placeholders.items():
            fields = {
                field for _, field, _, _ in Formatter().parse(device[key]["name"])
                if field is not None
            }
            assert fields == {placeholder}


def test_reconfigure_source_strings_are_complete() -> None:
    """Test source strings contain the complete reconfigure structure."""
    path = (
        Path(__file__).parents[1]
        / "custom_components"
        / DOMAIN
        / "strings.json"
    )
    with path.open(encoding="utf-8") as strings_file:
        config = json.load(strings_file)["config"]

    step = config["step"]["reconfigure"]
    assert step["title"] == "Reconfigurer OCEA Smart Building"
    assert set(step["data"]) == {CONF_EMAIL, CONF_PASSWORD}
    assert set(step["data_description"]) == {CONF_EMAIL, CONF_PASSWORD}
    assert config["abort"]["reconfigure_successful"] == (
        "La reconfiguration a réussi"
    )


@pytest.mark.parametrize(
    ("language", "title", "success"),
    [
        ("fr", "Reconfigurer OCEA Smart Building", "La reconfiguration a réussi"),
        ("en", "Reconfigure OCEA Smart Building", "Reconfiguration was successful"),
    ],
)
def test_reconfigure_translations(language: str, title: str, success: str) -> None:
    """Test French and English reconfigure translations are complete."""
    config = _translation_data(language)["config"]
    step = config["step"]["reconfigure"]

    assert step["title"] == title
    assert set(step["data"]) == {CONF_EMAIL, CONF_PASSWORD}
    assert set(step["data_description"]) == {CONF_EMAIL, CONF_PASSWORD}
    assert config["abort"]["reconfigure_successful"] == success
    assert {"cannot_connect", "invalid_auth", "unknown"} <= set(config["error"])


@pytest.mark.parametrize("filename", ["strings.json", "translations/en.json", "translations/fr.json"])
def test_flow_translations_cover_fields_and_abort_reasons(filename: str) -> None:
    """Every credential field and user-visible abort has a translation."""
    path = Path(__file__).parents[1] / "custom_components" / DOMAIN / filename
    translations = json.loads(path.read_text(encoding="utf-8"))
    config = translations["config"]
    expected_duplicate = (
        "This dwelling is already configured"
        if filename == "translations/en.json"
        else "Ce logement est déjà configuré"
    )
    assert config["abort"]["already_configured"] == expected_duplicate
    assert "account_already_configured" in config["abort"]
    assert config["abort"]["legacy_entry"]
    assert translations["issues"]["legacy_entry"]["title"]
    assert translations["issues"]["legacy_entry"]["description"]
    assert translations["config_subentries"]["dwelling"]["abort"]["legacy_entry"]
    assert "account_mismatch" in config["error"]
    for step in ("user", "reauth_confirm", "reconfigure"):
        assert set(config["step"][step]["data"]) == {CONF_EMAIL, CONF_PASSWORD}
        assert set(config["step"][step]["data_description"]) == {CONF_EMAIL, CONF_PASSWORD}
    assert {
        "already_configured",
        "reauth_successful",
        "reconfigure_successful",
    } <= set(config["abort"])


@pytest.mark.parametrize("source", [SOURCE_USER, SOURCE_REAUTH, SOURCE_RECONFIGURE])
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_flow_uses_email_and_password_selectors(
    hass: HomeAssistant, config_entry: MockConfigEntry, source: str
) -> None:
    """Credential inputs use appropriately typed Home Assistant selectors."""
    context = {"source": source}
    if source != SOURCE_USER:
        context["entry_id"] = config_entry.entry_id
    result = await hass.config_entries.flow.async_init(DOMAIN, context=context)
    fields = {key.schema: value for key, value in result["data_schema"].schema.items()}
    assert isinstance(fields[CONF_EMAIL], TextSelector)
    assert fields[CONF_EMAIL].config["type"] == "email"
    assert isinstance(fields[CONF_PASSWORD], TextSelector)
    assert fields[CONF_PASSWORD].config["type"] == "password"


@pytest.mark.parametrize(
    ("language", "no_address"),
    [("en", "Address unavailable"), ("fr", "Adresse indisponible")],
)
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_user_selects_accessible_dwelling(
    hass: HomeAssistant, language: str, no_address: str
) -> None:
    """Multiple accessible dwellings require a valid explicit choice."""
    hass.config.language = language
    data = {
        "resident": {"id": RESIDENT_ID, "prenom": "Synthetic"},
        "occupations": [
            {"logementId": "first", "dateDebut": "2020-01-01T00:00:00Z", "dateFin": None},
            {"logementId": "second"},
            {"logementId": "first"},
            {"logementId": "forbidden"},
        ],
    }

    async def check_access(local_id: str) -> None:
        if local_id == "forbidden":
            raise OCEAApiError("forbidden", status=403)

    with (
        patch(
            "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
        ) as client_class,
        patch("custom_components.ocea_smart_building.async_setup_entry", return_value=True),
    ):
        client = client_class.return_value
        client.get_resident.return_value = OCEAResident.from_api(data)
        client.check_dwelling_access.side_effect = check_access
        client.get_dwelling_details.side_effect = _requested(
            OCEADwellingDetails(id="synthetic-local", address=OCEAAddress(
                street_number=" 7 ", complement=" Unit A ", postal_code="12345",
                city="Example", country="Country",
            )),
            OCEADwellingDetails(id="synthetic-local", address=OCEAAddress(), floor="2"),
        )
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_EMAIL: OLD_EMAIL, CONF_PASSWORD: OLD_PASSWORD}
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "dwelling"
        assert client_class.call_args.kwargs["session"].closed
        schema = result["data_schema"]
        field, selector = next(iter(schema.schema.items()))
        assert isinstance(selector, SelectSelector)
        assert field.default is vol.UNDEFINED
        options = selector.config["options"]
        assert [option["value"] for option in options] == ["first", "second"]
        assert "7, Unit A, 12345 Example, Country" in options[0]["label"]
        expected_title = f"{no_address} — 2"
        assert expected_title in options[1]["label"]
        assert options[0]["label"] != options[1]["label"]
        with pytest.raises(vol.Invalid):
            schema({CONF_LOCAL_ID: "forbidden"})
        with pytest.raises(vol.Invalid):
            await hass.config_entries.flow.async_configure(
                result["flow_id"], {CONF_LOCAL_ID: "forbidden"}
            )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_LOCAL_ID: "second"}
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        subentry = next(iter(result["result"].subentries.values()))
        assert subentry.data[CONF_LOCAL_ID] == "second"
        assert subentry.title == expected_title
        await hass.async_block_till_done()
        assert client.check_dwelling_access.await_count == 3


@pytest.mark.parametrize("source", [SOURCE_REAUTH, SOURCE_RECONFIGURE])
@pytest.mark.parametrize("unavailable", ["missing", "forbidden"])
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_existing_dwelling_cannot_be_switched_implicitly(
    hass: HomeAssistant, config_entry: MockConfigEntry, source: str, unavailable: str
) -> None:
    with (
        patch(
            "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
        ) as client_class,
        patch.object(hass.config_entries, "async_schedule_reload"),
    ):
        client = client_class.return_value
        occupations = [{"logementId": "another"}]
        if unavailable == "forbidden":
            occupations.append({"logementId": OLD_LOCAL_ID})
            client.check_dwelling_access.side_effect = OCEAApiError("forbidden", status=403)
        client.get_resident.return_value = OCEAResident.from_api(
            {"resident": {"id": RESIDENT_ID}, "occupations": occupations}
        )
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": source, "entry_id": config_entry.entry_id}
        )
        inputs = {CONF_EMAIL: OLD_EMAIL, CONF_PASSWORD: "replacement"}
        result = await hass.config_entries.flow.async_configure(result["flow_id"], inputs)
        if source == SOURCE_USER:
            assert result["type"] is FlowResultType.FORM
            assert result["errors"] == {"base": "no_dwelling_access"}
            assert next(iter(config_entry.subentries.values())).data[CONF_LOCAL_ID] == OLD_LOCAL_ID
            assert config_entry.data[CONF_PASSWORD] == OLD_PASSWORD
        else:
            assert result["type"] is FlowResultType.ABORT
            assert result["reason"] == f"{source}_successful"
        if source == SOURCE_USER:
            client.get_resident.return_value = RESIDENT
            client.check_dwelling_access.side_effect = None
            with patch.object(hass.config_entries, "async_schedule_reload"):
                result = await hass.config_entries.flow.async_configure(result["flow_id"], inputs)
            assert result["type"] is FlowResultType.ABORT
            assert result["reason"] == f"{source}_successful"


@pytest.mark.parametrize(
    ("failure", "error"),
    [
        (OCEAApiError("forbidden", status=403), "no_dwelling_access"),
        (OCEAApiError("unauthorized", status=401), "invalid_auth"),
        (OCEAApiError("failure", status=500), "cannot_connect"),
        (TimeoutError(), "cannot_connect"),
    ],
)
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_user_access_errors_can_be_retried(
    hass: HomeAssistant, failure: Exception, error: str
) -> None:
    with (
        patch(
            "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
        ) as client_class,
        patch("custom_components.ocea_smart_building.async_setup_entry", return_value=True),
    ):
        client = client_class.return_value
        client.get_resident.return_value = RESIDENT
        client.get_dwelling_details.side_effect = _requested(OCEADwellingDetails(id="synthetic-local", address=OCEAAddress()))
        client.check_dwelling_access.side_effect = [failure, None]
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        inputs = {CONF_EMAIL: OLD_EMAIL, CONF_PASSWORD: OLD_PASSWORD}
        result = await hass.config_entries.flow.async_configure(result["flow_id"], inputs)
        assert result["errors"] == {"base": error}
        result = await hass.config_entries.flow.async_configure(result["flow_id"], inputs)
        assert result["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()


@pytest.mark.parametrize("source", [SOURCE_USER, SOURCE_REAUTH, SOURCE_RECONFIGURE])
@pytest.mark.parametrize(
    ("failure", "error"),
    [
        (OCEAApiError("unauthorized", status=401), "invalid_auth"),
        (OCEAApiError("forbidden", status=403), "cannot_connect"),
        (OCEAApiError("unavailable", status=500), "cannot_connect"),
        (OCEAApiError("invalid resident response"), "cannot_connect"),
        (TimeoutError(), "cannot_connect"),
    ],
)
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_resident_fetch_failure_does_not_save_and_allows_retry(
    hass: HomeAssistant, source: str, failure: Exception, error: str
) -> None:
    entry = None
    context = {"source": source}
    if source != SOURCE_USER:
        entry = MockConfigEntry(
            domain=DOMAIN,
            version=3,
            unique_id=RESIDENT_ID,
            title=OLD_TITLE,
            data={
                CONF_EMAIL: OLD_EMAIL,
                CONF_PASSWORD: OLD_PASSWORD,
                "access_token": "hidden-token",
            },
            subentries_data=[
                {
                    "data": {CONF_LOCAL_ID: OLD_LOCAL_ID},
                    "subentry_type": SUBENTRY_TYPE_DWELLING,
                    "title": "Logement 1",
                    "unique_id": OLD_LOCAL_ID,
                }
            ],
        )
        entry.add_to_hass(hass)
        context["entry_id"] = entry.entry_id
    with (
        patch(
            "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
        ) as client_class,
        patch("custom_components.ocea_smart_building.async_setup_entry", return_value=True),
        patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload,
    ):
        client = client_class.return_value
        client.get_dwelling_details.side_effect = _requested(OCEADwellingDetails(id="synthetic-local", address=OCEAAddress()))
        client.get_resident.side_effect = [failure, RESIDENT]
        result = await hass.config_entries.flow.async_init(DOMAIN, context=context)
        inputs = {CONF_EMAIL: OLD_EMAIL, CONF_PASSWORD: "replacement"}
        result = await hass.config_entries.flow.async_configure(result["flow_id"], inputs)
        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"base": error}
        assert client.validate_credentials.await_count == 1
        client.get_resident.assert_awaited_once_with()
        client.check_dwelling_access.assert_not_awaited()
        schedule_reload.assert_not_called()
        if entry is None:
            assert not hass.config_entries.async_entries(DOMAIN)
        else:
            assert entry.data[CONF_PASSWORD] == OLD_PASSWORD
            assert next(iter(entry.subentries.values())).data[CONF_LOCAL_ID] == OLD_LOCAL_ID
            assert entry.data["access_token"] == "hidden-token"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], inputs)
        assert result["type"] is (
            FlowResultType.CREATE_ENTRY if source == SOURCE_USER else FlowResultType.ABORT
        )
        if source != SOURCE_USER:
            assert result["reason"] == f"{source}_successful"
        assert client.validate_credentials.await_count == 2
        assert client.get_resident.await_count == 2
        if source == SOURCE_USER:
            client.check_dwelling_access.assert_awaited_once_with(OLD_LOCAL_ID)
            assert client.method_calls == [
                call.validate_credentials(),
                call.get_resident(),
                call.validate_credentials(),
                call.get_resident(),
                call.check_dwelling_access(OLD_LOCAL_ID),
                call.get_dwelling_details(OLD_LOCAL_ID),
            ]
        else:
            client.check_dwelling_access.assert_not_awaited()
        await hass.async_block_till_done()
        assert all(call.kwargs["session"].closed for call in client_class.call_args_list)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_detail_forbidden_leaves_single_valid_dwelling(hass: HomeAssistant) -> None:
    with (
        patch(
            "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
        ) as client_class,
        patch("custom_components.ocea_smart_building.async_setup_entry", return_value=True),
    ):
        client = client_class.return_value
        client.get_resident.return_value = OCEAResident.from_api({
            "resident": {"id": RESIDENT_ID},
            "occupations": [{"logementId": "first"}, {"logementId": "second"}]
        })
        client.get_dwelling_details.side_effect = _requested(
            OCEAApiError("forbidden", status=403), OCEADwellingDetails(id="synthetic-local", address=OCEAAddress())
        )
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_EMAIL: OLD_EMAIL, CONF_PASSWORD: OLD_PASSWORD}
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        subentry = next(iter(result["result"].subentries.values()))
        assert subentry.data[CONF_LOCAL_ID] == "second"
        await hass.async_block_till_done()


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (OCEAApiError("unavailable", status=500), "cannot_connect"),
        (OCEAApiError("unauthorized", status=401), "invalid_auth"),
        (OCEAApiError("forbidden", status=403), "no_dwelling_access"),
    ],
)
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_dwelling_detail_errors_allow_retry(
    hass: HomeAssistant, failure: OCEAApiError, expected: str
) -> None:
    with (
        patch(
            "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
        ) as client_class,
        patch("custom_components.ocea_smart_building.async_setup_entry", return_value=True),
    ):
        client = client_class.return_value
        client.get_resident.side_effect = [
            OCEAResident.from_api(
                {"resident": {"id": RESIDENT_ID},
                 "occupations": [{"logementId": "first"}, {"logementId": "second"}]}
            ),
            RESIDENT,
        ]
        client.get_dwelling_details.side_effect = _requested(
            *(
                [failure, failure, OCEADwellingDetails(id="synthetic-local", address=OCEAAddress())]
                if failure.status == 403
                else [failure, OCEADwellingDetails(id="synthetic-local", address=OCEAAddress())]
            )
        )
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        inputs = {CONF_EMAIL: OLD_EMAIL, CONF_PASSWORD: OLD_PASSWORD}
        result = await hass.config_entries.flow.async_configure(result["flow_id"], inputs)
        assert result["errors"] == {"base": expected}
        result = await hass.config_entries.flow.async_configure(result["flow_id"], inputs)
        assert result["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_abandon_dwelling_selection_discards_flow(hass: HomeAssistant) -> None:
    with patch(
        "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
    ) as client_class:
        client = client_class.return_value
        client.get_resident.return_value = OCEAResident.from_api({
            "resident": {"id": RESIDENT_ID},
            "occupations": [{"logementId": "first"}, {"logementId": "second"}]
        })
        client.get_dwelling_details.side_effect = _requested(OCEADwellingDetails(id="synthetic-local", address=OCEAAddress()))
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_EMAIL: OLD_EMAIL, CONF_PASSWORD: OLD_PASSWORD}
        )
        assert result["step_id"] == "dwelling"
        selector = next(iter(result["data_schema"].schema.values()))
        labels = [option["label"] for option in selector.config["options"]]
        assert len(set(labels)) == 2
        hass.config_entries.flow.async_abort(result["flow_id"])
        assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        assert client_class.call_args.kwargs["session"].closed


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_selector_missing_translations_uses_safe_title(hass: HomeAssistant) -> None:
    with (
        patch(
            "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
        ) as client_class,
        patch(
            "custom_components.ocea_smart_building.config_flow.async_get_translations",
            return_value={},
        ),
        patch("custom_components.ocea_smart_building.async_setup_entry", return_value=True),
    ):
        client = client_class.return_value
        client.get_resident.side_effect = [
            OCEAResident.from_api(
                {"resident": {"id": RESIDENT_ID},
                 "occupations": [{"logementId": "first"}, {"logementId": "second"}]}
            ),
            RESIDENT,
        ]
        client.get_dwelling_details.side_effect = _requested(OCEADwellingDetails(id="synthetic-local", address=OCEAAddress()))
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        inputs = {CONF_EMAIL: OLD_EMAIL, CONF_PASSWORD: OLD_PASSWORD}
        result = await hass.config_entries.flow.async_configure(result["flow_id"], inputs)
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "dwelling"
        selector = next(iter(result["data_schema"].schema.values()))
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_LOCAL_ID: selector.config["options"][0]["value"]},
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        subentry = next(iter(result["result"].subentries.values()))
        assert subentry.title == "Dwelling"
        assert subentry.unique_id not in subentry.title
        await hass.async_block_till_done()


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_selector_translation_unexpected_error_is_reported(hass: HomeAssistant) -> None:
    with (
        patch(
            "custom_components.ocea_smart_building.config_flow.OCEAApiClient", autospec=True
        ) as client_class,
        patch(
            "custom_components.ocea_smart_building.config_flow.async_get_translations",
            side_effect=RuntimeError("unavailable"),
        ),
    ):
        client_class.return_value.get_resident.return_value = RESIDENT
        client_class.return_value.get_dwelling_details.side_effect = _requested(OCEADwellingDetails(id="synthetic-local", address=OCEAAddress()))
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_EMAIL: OLD_EMAIL, CONF_PASSWORD: OLD_PASSWORD}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "unknown"}


@pytest.mark.parametrize("filename", ["strings.json", "translations/en.json", "translations/fr.json"])
def test_dwelling_translations_are_complete(filename: str) -> None:
    path = Path(__file__).parents[1] / "custom_components" / DOMAIN / filename
    translations = json.loads(path.read_text(encoding="utf-8"))
    assert set(translations["config"]["step"]["dwelling"]["data"]) == {CONF_LOCAL_ID}
    assert "no_dwelling_access" in translations["config"]["error"]
    assert {
        "already_configured",
        "invalid_auth",
        "cannot_connect",
        "no_occupation",
        "no_dwelling_access",
        "unknown",
    } <= set(translations["config_subentries"]["dwelling"]["abort"])
    assert set(translations["selector"]["dwelling"]["options"]) == {
        "no_address", "current", "future", "ended", "unknown"
    }


async def test_known_dwellings_are_keyed_by_local_id_and_titled_for_selection(
    hass: HomeAssistant,
) -> None:
    """Titles include localized location details and the translated address fallback."""
    address = OCEAAddress(street_number="12 rue Exemple", postal_code="75000", city="Paris")
    client = AsyncMock()
    client.get_dwelling_details.side_effect = [
        OCEAApiError("forbidden", status=403),
        OCEADwellingDetails("b", address, building="B", floor="02", door_number="A1"),
        OCEADwellingDetails("c", address, building="C", floor="03", door_number="A2"),
        OCEADwellingDetails("d", OCEAAddress()),
    ]
    references = [OCEADwellingReference(local_id, ()) for local_id in "abcd"]

    known = await _known_dwellings(client, references)
    prefix = f"component.{DOMAIN}.selector.dwelling.options"
    with patch(
        "custom_components.ocea_smart_building.config_flow.async_get_translations",
        new=AsyncMock(return_value={
            f"{prefix}.no_address": "Adresse indisponible",
        }),
    ):
        choices = await _dwelling_choices(hass, known)

    assert list(known) == ["b", "c", "d"]
    assert known["b"].address == known["c"].address
    assert choices["b"].title == "12 rue Exemple, 75000 Paris — B / 02 / A1"
    assert choices["c"].title == "12 rue Exemple, 75000 Paris — C / 03 / A2"
    assert choices["b"].label != choices["c"].label
    assert choices["d"].title == "Adresse indisponible"
    assert await _dwelling_choices(hass, {}) == {}


async def test_known_dwellings_isolate_mismatching_details() -> None:
    client = AsyncMock()
    client.get_dwelling_details.return_value = OCEADwellingDetails("other", OCEAAddress())

    assert await _known_dwellings(client, [OCEADwellingReference("requested", ())]) == {}


async def test_known_dwellings_keep_valid_after_invalid_and_propagate_auth() -> None:
    client = AsyncMock()
    references = [OCEADwellingReference(local_id, ()) for local_id in ("a", "b")]
    client.get_dwelling_details.side_effect = [
        OCEADataError("invalid details"),
        OCEADwellingDetails("b", OCEAAddress()),
    ]
    assert list(await _known_dwellings(client, references)) == ["b"]
    client.get_dwelling_details.side_effect = OCEAAuthError("authentication failed")
    with pytest.raises(OCEAAuthError):
        await _known_dwellings(client, references)


def test_config_flow_does_not_format_addresses() -> None:
    source = (Path(config_flow.__file__)).read_text()
    assert "street_number" not in source
    assert "postal_code" not in source
