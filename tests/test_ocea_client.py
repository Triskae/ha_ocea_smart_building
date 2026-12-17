"""Tests for OCEA authentication and HTTP contracts using a local server."""

from __future__ import annotations

import asyncio
import base64
import hashlib
from unittest.mock import AsyncMock

import aiohttp
import pytest
from aiohttp import web

from custom_components.ocea_smart_building.const import UA
from custom_components.ocea_smart_building.ocea import (
    OCEAAddress,
    OCEAApiClient,
    OCEAApiError,
    OCEAAuthError,
    OCEADwellingDetails,
    OCEAResident,
)
from custom_components.ocea_smart_building.ocea.const import MAX_CONCURRENT_API_REQUESTS

pytestmark = pytest.mark.usefixtures("local_http_only")


async def _server(aiohttp_server, monkeypatch, state):
    """Provide an isolated, synthetic B2C and OCEA API endpoint."""
    async def authorize(request):
        state["authorize"] = dict(request.query)
        response = web.Response(text=state.get("html", '{"transId":"StateProperties=abc=="}'))
        if not state.get("no_cookie"):
            cookies = state.get("cookies")
            response.set_cookie(
                "x-ms-cpim-csrf",
                cookies.pop(0) if cookies else "csrf-placeholder",
                path=state.get("cookie_path", "/"),
            )
        return response

    async def login(request):
        state["login_path"] = request.raw_path
        state["login_cookie"] = request.cookies.get("x-ms-cpim-csrf")
        state.setdefault("login_cookies", []).append(state["login_cookie"])
        state["csrf"] = request.headers.get("X-CSRF-TOKEN")
        state["user_agent"] = request.headers.get("User-Agent")
        state["login_form"] = dict(await request.post())
        return web.Response(status=state.get("login_status", 200), text=state.get("login_body", '{"status":"200"}'))

    async def confirmed(request):
        state["confirmed_path"] = request.raw_path
        location = state.get("location", "http://example.test/#code=code-placeholder")
        return web.Response(
            status=state.get("confirmed_status", 302),
            headers={"Location": location} if location else {},
        )

    async def token(request):
        form = dict(await request.post())
        state.setdefault("token_forms", []).append(form)
        if form["grant_type"] == "refresh_token":
            return web.json_response(
                state.get("refresh_response", {"access_token": "new-placeholder"}),
                status=state.get("refresh_status", 200),
            )
        return web.json_response(
            state.get("token_response", {"access_token": "token-placeholder", "refresh_token": "refresh-placeholder"}),
            status=state.get("token_status", 200),
        )

    async def api(request):
        state["active_requests"] = state.get("active_requests", 0) + 1
        state["max_active_requests"] = max(
            state.get("max_active_requests", 0), state["active_requests"]
        )
        try:
            if delay := state.get("api_delay"):
                await asyncio.sleep(delay)
            state.setdefault("raw_paths", []).append(request.raw_path)
            state.setdefault("requests", []).append(
                (request.method, request.path, request.headers.get("Authorization"))
            )
            if request.method == "POST":
                state["payload"] = await request.json()
            statuses = state.get("api_statuses", [])
            status = statuses.pop(0) if statuses else 200
            return web.json_response(
                state.get("api_response", {"resident": {"id": "resident-id"}, "occupations": []}),
                status=status,
            )
        finally:
            state["active_requests"] -= 1

    app = web.Application()
    app.router.add_get("/authorize", authorize)
    app.router.add_post("/tenant.onmicrosoft.com/B2C_1A_SIGNUP_SIGNIN/SelfAsserted", login)
    app.router.add_get("/tenant.onmicrosoft.com/B2C_1A_SIGNUP_SIGNIN/api/CombinedSigninAndSignup/confirmed", confirmed)
    app.router.add_post("/token", token)
    app.router.add_route("*", "/api/{path:.*}", api)
    server = await aiohttp_server(app)
    base = str(server.make_url("/")).rstrip("/")
    for name, value in {
        "B2C_BASE": base,
        "B2C_TENANT": "tenant",
        "B2C_AUTHORIZE": f"{base}/authorize",
        "B2C_TOKEN": f"{base}/token",
    }.items():
        monkeypatch.setattr(f"custom_components.ocea_smart_building.ocea.auth.{name}", value)
    monkeypatch.setattr("custom_components.ocea_smart_building.ocea.client.API_BASE", base)


def _client(session):
    return OCEAApiClient(
        "resident@example.com", "placeholder-password",
        user_agent=UA, session=session,
    )


@pytest.mark.parametrize("separator", ["#", "?"])
async def test_validate_credentials_preserves_b2c_flow(aiohttp_server, monkeypatch, separator):
    """Verify the actual wire URL, cookies, PKCE, and both redirect formats."""
    state = {"location": f"http://example.test/{separator}code=code-placeholder"}
    await _server(aiohttp_server, monkeypatch, state)
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
        client = _client(session)
        assert await client.validate_credentials() is None
        assert state.get("requests", []) == []
        assert await client.get_resident() == OCEAResident(name="", dwellings=(), id="resident-id")
        assert not session.closed

    assert state["login_path"].endswith("?tx=StateProperties=abc==&p=B2C_1A_SIGNUP_SIGNIN")
    assert "tx=StateProperties=abc==&p=B2C_1A_SIGNUP_SIGNIN" in state["confirmed_path"]
    assert state["login_cookie"] == state["csrf"] == "csrf-placeholder"
    assert state["user_agent"] == UA
    assert state["login_form"]["email"] == "resident@example.com"
    assert state["authorize"]["code_challenge_method"] == "S256"
    token = state["token_forms"][0]
    assert token["code"] == "code-placeholder"
    digest = hashlib.sha256(token["code_verifier"].encode()).digest()
    assert state["authorize"]["code_challenge"] == base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    assert state["requests"] == [("GET", "/api/v1/resident", "Bearer token-placeholder")]
    assert len(state["token_forms"]) == 1


@pytest.mark.parametrize("stage", ["login_status", "confirmed_status", "token_status"])
@pytest.mark.parametrize("status", [429, 500])
async def test_temporary_b2c_failure_is_not_invalid_credentials(
    aiohttp_server, monkeypatch, stage: str, status: int
) -> None:
    """Keep transient authentication-service failures distinct from rejection."""
    state = {stage: status}
    await _server(aiohttp_server, monkeypatch, state)
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
        with pytest.raises(OCEAApiError) as error:
            await _client(session).validate_credentials()
    assert error.value.status == status


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_unauthorized_request_refreshes_once(aiohttp_server, monkeypatch, method):
    """The retried request uses the new token and preserves its payload."""
    state = {"api_statuses": [401, 200]}
    await _server(aiohttp_server, monkeypatch, state)
    async with aiohttp.ClientSession() as session:
        client = _client(session)
        client._auth._access_token = "old-placeholder"
        client._auth._refresh_token = "refresh-placeholder"
        payload = {"value": 1} if method == "POST" else None
        await client._api_request(method, "/api/test", payload)
    assert [request[2] for request in state["requests"]] == ["Bearer old-placeholder", "Bearer new-placeholder"]
    assert state["token_forms"][0]["grant_type"] == "refresh_token"
    if payload is not None:
        assert state["payload"] == payload


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_second_unauthorized_response_does_not_retry(aiohttp_server, monkeypatch, method):
    state = {"api_statuses": [401, 401]}
    await _server(aiohttp_server, monkeypatch, state)
    async with aiohttp.ClientSession() as session:
        client = _client(session)
        client._auth._access_token = "old-placeholder"
        client._auth._refresh_token = "refresh-placeholder"
        with pytest.raises(OCEAAuthError, match="HTTP 401"):
            await client._api_request(method, "/api/test", {} if method == "POST" else None)
    assert len(state["requests"]) == 2
    assert len(state["token_forms"]) == 1


async def test_concurrent_unauthorized_requests_share_token_refresh(
    aiohttp_server, monkeypatch
):
    """Concurrent 401s refresh once and retry with the shared new token."""
    state = {"api_statuses": [401, 401, 200, 200]}
    await _server(aiohttp_server, monkeypatch, state)
    async with aiohttp.ClientSession() as session:
        client = _client(session)
        client._auth._access_token = "old-placeholder"
        client._auth._refresh_token = "refresh-placeholder"
        await asyncio.gather(
            client._api_request("GET", "/api/test"),
            client._api_request("GET", "/api/test"),
        )

    assert len(state["token_forms"]) == 1
    assert [request[2] for request in state["requests"]] == [
        "Bearer old-placeholder",
        "Bearer old-placeholder",
        "Bearer new-placeholder",
        "Bearer new-placeholder",
    ]


async def test_concurrent_initial_requests_share_authentication(
    aiohttp_server, monkeypatch
):
    """Concurrent first requests do not start duplicate B2C logins."""
    state = {"api_statuses": [200, 200]}
    await _server(aiohttp_server, monkeypatch, state)
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
        client = _client(session)
        await asyncio.gather(
            client._api_request("GET", "/api/test"),
            client._api_request("GET", "/api/test"),
        )

    assert len(state["token_forms"]) == 1
    assert len(state["requests"]) == 2


async def test_api_requests_share_a_client_wide_concurrency_limit(
    aiohttp_server, monkeypatch
):
    """Concurrent requests from all dwellings share the client limit."""
    state = {"api_delay": 0.01}
    await _server(aiohttp_server, monkeypatch, state)
    async with aiohttp.ClientSession() as session:
        client = _client(session)
        client._auth._access_token = "token-placeholder"
        await asyncio.gather(
            *(
                client._api_request("GET", "/api/test")
                for _ in range(MAX_CONCURRENT_API_REQUESTS * 2 + 1)
            )
        )

    assert state["max_active_requests"] == MAX_CONCURRENT_API_REQUESTS


@pytest.mark.parametrize(
    ("state", "error"),
    [
        ({"no_cookie": True}, "csrf"),
        ({"html": "{}"}, "transId"),
        ({"login_status": 403}, "Login failed"),
        ({"login_body": '{"status":"400"}'}, "Login rejected"),
        ({"location": ""}, "No redirect"),
        ({"location": "http://example.test/#error=invalid"}, "B2C authorization failed"),
        ({"location": "http://example.test/"}, "No authorization code"),
        ({"token_status": 400}, "Token exchange failed"),
        ({"token_response": {}}, "No access token received"),
        ({"token_response": []}, "Invalid token response"),
    ],
)
async def test_authentication_errors(aiohttp_server, monkeypatch, state, error):
    await _server(aiohttp_server, monkeypatch, state)
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
        with pytest.raises(OCEAAuthError, match=error):
            await _client(session).validate_credentials()


@pytest.mark.parametrize("body", ["", "not-json"])
async def test_login_empty_or_invalid_json_keeps_existing_behavior(aiohttp_server, monkeypatch, body):
    state = {"login_body": body}
    await _server(aiohttp_server, monkeypatch, state)
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
        await _client(session).validate_credentials()


async def test_failed_refresh_falls_back_to_full_authentication(aiohttp_server, monkeypatch):
    state = {"refresh_status": 400}
    await _server(aiohttp_server, monkeypatch, state)
    async with aiohttp.ClientSession() as session:
        client = _client(session)
        client._auth._refresh_token = "refresh-placeholder"
        client._auth.authenticate = AsyncMock()
        await client._auth.refresh_access_token()
        client._auth.authenticate.assert_awaited_once()
        assert client._auth._refresh_token is None


@pytest.mark.parametrize("status", [429, 500])
async def test_temporary_refresh_failure_preserves_refresh_token(
    aiohttp_server, monkeypatch, status: int
) -> None:
    """A temporary service failure must not discard the refresh token."""
    state = {"refresh_status": status}
    await _server(aiohttp_server, monkeypatch, state)
    async with aiohttp.ClientSession() as session:
        client = _client(session)
        client._auth._refresh_token = "refresh-placeholder"
        client._auth.authenticate = AsyncMock()
        with pytest.raises(OCEAApiError) as error:
            await client._auth.refresh_access_token()
        assert error.value.status == status
        assert client._auth._refresh_token == "refresh-placeholder"
        client._auth.authenticate.assert_not_awaited()


async def test_refresh_without_refresh_token_authenticates():
    async with aiohttp.ClientSession() as session:
        client = _client(session)
        client._auth.authenticate = AsyncMock()
        await client._auth.refresh_access_token()
        client._auth.authenticate.assert_awaited_once()


async def test_refresh_without_access_token_fails(aiohttp_server, monkeypatch):
    state = {"refresh_response": {}}
    await _server(aiohttp_server, monkeypatch, state)
    async with aiohttp.ClientSession() as session:
        client = _client(session)
        client._auth._refresh_token = "refresh-placeholder"
        with pytest.raises(OCEAAuthError, match="No access token on refresh"):
            await client._auth.refresh_access_token()


async def test_client_targets_each_requested_dwelling(aiohttp_server, monkeypatch):
    """One authenticated client can address distinct dwellings."""
    state = {"api_response": []}
    await _server(aiohttp_server, monkeypatch, state)
    async with aiohttp.ClientSession() as session:
        client = _client(session)
        client._auth._access_token = "token-placeholder"
        assert await client.get_consumptions("local-123") == []
        assert await client.get_pds("local-456") == []
        state["api_response"] = {}
        payload = {
            "debut": "2026-09-01T00:00:00.000Z",
            "fin": "2026-09-30T23:59:59.999Z",
            "granularity": "Day",
        }
        assert (await client.get_pds_consumption("local-123", "pds-1", payload)).raw == {}
        assert (await client.get_pds_consumption("local-456", "pds-2", payload)).raw == {}
    assert [request[1] for request in state["requests"]] == [
        "/api/v1/local/local-123/dashboard/consos",
        "/api/v1/local/local-456/pds",
        "/api/v1/local/local-123/pds/pds-1/conso",
        "/api/v1/local/local-456/pds/pds-2/conso",
    ]


async def test_dwelling_and_pds_ids_are_escaped_in_paths(aiohttp_server, monkeypatch):
    """Identifiers are treated as path segments rather than URL syntax."""
    state = {"api_response": []}
    await _server(aiohttp_server, monkeypatch, state)
    async with aiohttp.ClientSession() as session:
        client = _client(session)
        client._auth._access_token = "token-placeholder"
        await client.get_consumptions("local/one?x")
        await client.get_pds("local/one?x")
        state["api_response"] = {}
        await client.get_pds_consumption(
            "local/one?x",
            "pds/two?x",
            {
                "debut": "2026-09-01T00:00:00.000Z",
                "fin": "2026-09-30T23:59:59.999Z",
                "granularity": "Day",
            },
        )
    assert state["raw_paths"] == [
        "/api/v1/local/local%2Fone%3Fx/dashboard/consos",
        "/api/v1/local/local%2Fone%3Fx/pds",
        "/api/v1/local/local%2Fone%3Fx/pds/pds%2Ftwo%3Fx/conso",
    ]


async def test_dwelling_consumption_contract(aiohttp_server, monkeypatch):
    """Fetch advertised fluids and a dated aggregate using escaped path segments."""
    state = {"api_response": {
        "local": {"id": "local/one", "adresse": {}},
        "fluidesRestitues": [{"fluide": "EauFroide"}],
    }}
    await _server(aiohttp_server, monkeypatch, state)
    payload = {"debut": "2024-01-01", "fin": "2024-01-02", "granularity": "Day"}
    async with aiohttp.ClientSession() as session:
        client = _client(session)
        client._auth._access_token = "token-placeholder"
        assert await client.get_dwelling_fluids("local/one") == ["EauFroide"]
        state["api_response"] = {
            "unite": "m3",
            "consommations": [
                {"date": "2024-01-01", "valeur": 0.5, "type": "ConsommationEauResponse"}
            ],
        }
        series = await client.get_dwelling_consumption("local/one", "fluid/one", payload)
    assert series.unit == "m3"
    assert str(series.items[0].value) == "0.5"
    assert state["payload"] == payload
    assert state["raw_paths"] == [
        "/api/v1/local/local%2Fone",
        "/api/v1/local/local%2Fone/conso/fluid%2Fone",
    ]


@pytest.mark.parametrize(
    "response",
    [{}, {"fluidesRestitues": None}, {"fluidesRestitues": [None]},
     {"fluidesRestitues": [{"fluide": None}]}],
)
async def test_invalid_dwelling_fluids(aiohttp_server, monkeypatch, response):
    """Do not treat malformed fluid discovery as an empty dwelling."""
    state = {"api_response": {"local": {"id": "local", "adresse": {}}, **response}}
    await _server(aiohttp_server, monkeypatch, state)
    async with aiohttp.ClientSession() as session:
        client = _client(session)
        client._auth._access_token = "token-placeholder"
        with pytest.raises(OCEAApiError, match="Invalid dwelling fluid"):
            await client.get_dwelling_fluids("local")


async def test_dwelling_access_and_details(aiohttp_server, monkeypatch):
    state = {"api_response": []}
    await _server(aiohttp_server, monkeypatch, state)
    async with aiohttp.ClientSession() as session:
        client = _client(session)
        client._auth._access_token = "token-placeholder"
        await client.check_dwelling_access("other-local")
        state["api_response"] = {"local": {
            "id": "other-local", "batiment": "B", "etage": "02", "numeroPorte": "A1",
            "adresse": {
                "numeroRue": "9",
                "complement": "Unit B",
                "ville": "Example",
                "codePostal": "12345",
                "pays": "Country",
            },
        }}
        assert await client.get_dwelling_details("other-local") == OCEADwellingDetails(
            id="other-local",
            address=OCEAAddress(
                street_number="9",
                complement="Unit B",
                postal_code="12345",
                city="Example",
                country="Country",
            ),
            building="B",
            floor="02",
            door_number="A1",
        )
    assert [request[1] for request in state["requests"]] == [
        "/api/v1/local/other-local/dashboard/consos",
        "/api/v1/local/other-local",
    ]


@pytest.mark.parametrize("method", ["get_dwelling_details", "get_dwelling_fluids"])
async def test_dwelling_response_identity_must_match_request(aiohttp_server, monkeypatch, method):
    state = {"api_response": {
        "local": {"id": "different", "adresse": {}}, "fluidesRestitues": []
    }}
    await _server(aiohttp_server, monkeypatch, state)
    async with aiohttp.ClientSession() as session:
        client = _client(session)
        client._auth._access_token = "token-placeholder"
        with pytest.raises(OCEAApiError, match="does not match"):
            await getattr(client, method)("local")


@pytest.mark.parametrize(
    "response",
    [[], {}, {"local": {"adresse": []}}, {"local": {"adresse": {"ville": []}}}],
)
async def test_invalid_dwelling_details_response(aiohttp_server, monkeypatch, response):
    state = {"api_response": response}
    await _server(aiohttp_server, monkeypatch, state)
    async with aiohttp.ClientSession() as session:
        client = _client(session)
        client._auth._access_token = "token-placeholder"
        with pytest.raises(OCEAApiError):
            await client.get_dwelling_details("other-local")


@pytest.mark.parametrize("status", [403, 500])
async def test_api_error_exposes_http_status(aiohttp_server, monkeypatch, status):
    state = {"api_statuses": [status]}
    await _server(aiohttp_server, monkeypatch, state)
    async with aiohttp.ClientSession() as session:
        client = _client(session)
        client._auth._access_token = "token-placeholder"
        with pytest.raises(OCEAApiError) as error:
            await client.check_dwelling_access("other-local")
    assert error.value.status == status


async def test_first_api_call_authenticates_when_token_is_missing(aiohttp_server, monkeypatch):
    state = {}
    await _server(aiohttp_server, monkeypatch, state)
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
        assert await _client(session).get_resident() == OCEAResident(name="", dwellings=(), id="resident-id")
    assert state["requests"][0][2] == "Bearer token-placeholder"


async def test_get_resident_returns_validated_model(aiohttp_server, monkeypatch):
    state = {"api_response": {
        "resident": {"id": "resident-id", "prenom": "Synthetic"},
        "occupations": [{
            "logementId": "synthetic-dwelling",
            "dateDebut": "2024-01-01T00:00:00Z",
            "dateFin": None,
        }],
    }}
    await _server(aiohttp_server, monkeypatch, state)
    async with aiohttp.ClientSession() as session:
        client = _client(session)
        client._auth._access_token = "token-placeholder"
        resident = await client.get_resident()
    assert resident.name == "Synthetic"
    assert [dwelling.id for dwelling in resident.dwellings] == ["synthetic-dwelling"]


async def test_get_resident_keeps_valid_occupation_among_invalid_entries(
    aiohttp_server, monkeypatch, caplog
):
    state = {"api_response": {
        "resident": {"id": "resident-id"},
        "occupations": [
            {"logementId": None},
            {
                "logementId": "synthetic-dwelling",
                "dateDebut": "2024-01-01T00:00:00Z",
                "dateFin": None,
            },
        ],
    }}
    await _server(aiohttp_server, monkeypatch, state)
    async with aiohttp.ClientSession() as session:
        client = _client(session)
        client._auth._access_token = "token-placeholder"
        resident = await client.get_resident()
    assert [dwelling.id for dwelling in resident.dwellings] == ["synthetic-dwelling"]
    assert "Ignoring invalid OCEA occupation" in caplog.text


async def test_refresh_updates_rotated_refresh_token(aiohttp_server, monkeypatch):
    state = {"refresh_response": {"access_token": "new-placeholder", "refresh_token": "rotated-placeholder"}}
    await _server(aiohttp_server, monkeypatch, state)
    async with aiohttp.ClientSession() as session:
        client = _client(session)
        client._auth._refresh_token = "old-placeholder"
        await client._auth.refresh_access_token()
        assert client._auth._refresh_token == "rotated-placeholder"


@pytest.mark.parametrize("response", [None, [], "invalid"])
async def test_invalid_resident_response(aiohttp_server, monkeypatch, response):
    state = {"api_response": response}
    await _server(aiohttp_server, monkeypatch, state)
    async with aiohttp.ClientSession() as session:
        client = _client(session)
        client._auth._access_token = "token-placeholder"
        with pytest.raises(OCEAApiError, match="Invalid API object"):
            await client.get_resident()


async def test_invalid_list_response(aiohttp_server, monkeypatch):
    state = {"api_response": {}}
    await _server(aiohttp_server, monkeypatch, state)
    async with aiohttp.ClientSession() as session:
        client = _client(session)
        client._auth._access_token = "token-placeholder"
        with pytest.raises(OCEAApiError, match="Invalid API list"):
            await client.get_pds("local-123")


async def test_authentication_cookies_are_isolated_between_sessions(aiohttp_server, monkeypatch):
    """Each independently injected session keeps its own B2C cookies."""
    state = {"cookies": ["first-placeholder", "second-placeholder"]}
    await _server(aiohttp_server, monkeypatch, state)
    async with (
        aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as first,
        aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as second,
    ):
        await _client(first).validate_credentials()
        await _client(second).validate_credentials()
        assert first.cookie_jar is not second.cookie_jar
    assert state["login_cookies"] == ["first-placeholder", "second-placeholder"]


async def test_authentication_accepts_path_scoped_csrf_cookie(aiohttp_server, monkeypatch):
    """The CSRF cookie can be scoped to the B2C tenant path."""
    state = {"cookie_path": "/tenant.onmicrosoft.com"}
    await _server(aiohttp_server, monkeypatch, state)
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
        await _client(session).validate_credentials()
    assert state["login_cookie"] == state["csrf"] == "csrf-placeholder"
