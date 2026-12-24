# Architecture

This document describes the responsibilities and boundaries of the OCEA Smart
Building integration for contributors and coding agents. User-facing setup and
sensor behavior is documented in the root [README](../README.md); repository
workflow and privacy requirements are in [AGENTS.md](../AGENTS.md).

## System context

```mermaid
C4Context
  title System Context - OCEA Smart Building for Home Assistant

  Person(user, "Home Assistant user", "Configures the integration and monitors consumption")
  System(homeAssistant, "Home Assistant", "Home automation platform hosting the OCEA Smart Building custom integration")
  System_Ext(b2c, "Azure AD B2C", "Authenticates OCEA resident accounts")
  System_Ext(oceaApi, "OCEA resident API", "Provides dwelling and meter consumption data")

  Rel(user, homeAssistant, "Configures and monitors")
  Rel(homeAssistant, b2c, "Authenticates resident accounts through", "HTTPS")
  Rel(homeAssistant, oceaApi, "Reads dwelling and meter data through", "HTTPS/JSON")
```

The integration is loaded into Home Assistant Core; it is not an independently
deployed service. The standalone [`ocea_cli.py`](../ocea_cli.py) is a separate
manual testing tool, not part of the integration's runtime.

## Containers

```mermaid
C4Container
  title Container Diagram - OCEA Smart Building

  Person(user, "Home Assistant user", "Configures the integration and monitors entities")

  System_Boundary(homeAssistant, "Home Assistant instance") {
    Container(core, "Home Assistant Core", "Python / Home Assistant", "Loads the custom integration, manages config entries, and publishes entities")
  }

  System_Ext(b2c, "Azure AD B2C", "Resident authentication and token service")
  System_Ext(oceaApi, "OCEA resident API", "Dwelling and meter data")

  Rel(user, core, "Configures and monitors")
  Rel(core, b2c, "Authenticates and refreshes tokens", "HTTPS")
  Rel(core, oceaApi, "Fetches consumption data", "HTTPS/JSON")
```

Home Assistant's config-entry store persists validated account credentials;
each dwelling subentry stores its discovered dwelling identifier. The
integration keeps access and refresh tokens in memory; it does not persist them.

## Integration components

```mermaid
C4Component
  title Component Diagram - OCEA Smart Building Integration

  Container_Boundary(integration, "OCEA Smart Building custom integration") {
    Component(configFlow, "Config flow", "config_flow.py", "Validates credentials and manages setup, reauthentication, and reconfiguration")
    Component(entrySetup, "Entry lifecycle", "__init__.py", "Creates account-scoped client resources and per-dwelling coordinators and history managers")
    Component(coordinator, "Data update coordinator", "coordinator.py", "Discovers meters, polls OCEA, and normalizes typed readings")
    Component(history, "History manager", "history.py", "Owns its background worker, backfills dwelling and PDS statistics, and updates corrected readings independently of current-data polling")
    Component(entities, "Entity platforms", "sensor.py, binary_sensor.py, entity.py", "Expose water leak estimates and alerts")
    Component(apiClient, "OCEA API client and models", "ocea/client.py, ocea/models.py", "Makes asynchronous API requests and validates response shapes")
    Component(authentication, "B2C authentication", "ocea/auth.py", "Performs browser-compatible authorization, PKCE, and token refresh")
  }

  System_Ext(homeAssistant, "Home Assistant Core", "Config-entry storage, HTTP session helpers, and entity runtime")
  System_Ext(b2c, "Azure AD B2C", "Resident authentication and token service")
  System_Ext(oceaApi, "OCEA resident API", "Dwelling and meter data")

  Rel(configFlow, apiClient, "Validates credentials and fetches resident data")
  Rel(configFlow, homeAssistant, "Creates or updates validated config entries")
  Rel(entrySetup, homeAssistant, "Creates an entry-scoped HTTP session, forwards platforms, and registers unload cleanup")
  Rel(entrySetup, coordinator, "Initializes and stores")
  Rel(coordinator, apiClient, "Fetches dwelling and meter readings")
  Rel(apiClient, authentication, "Obtains or refreshes access tokens")
  Rel(authentication, b2c, "Runs the authorization-code flow", "HTTPS")
  Rel(apiClient, oceaApi, "Reads resident and consumption endpoints", "HTTPS/JSON")
  Rel(coordinator, entities, "Publishes normalized coordinator data")
  Rel(entrySetup, history, "Starts; invokes stop on entry unload")
  Rel(history, coordinator, "Reads current validated readings without scheduling from refreshes")
  Rel(history, apiClient, "Fetches dated PDS and dwelling readings")
  Rel(history, homeAssistant, "Imports external Recorder statistics")
```

Home Assistant lifecycle and presentation concerns stay in the integration
modules. The `ocea/` package owns OCEA HTTP requests, response-shape validation,
authentication, API models, and client exceptions. Resident information and
dwelling details, including structured addresses, are converted to typed
models at the client boundary. JSON request and response contracts also live
in `ocea/models.py`; known fields used by the coordinator are validated and
converted to model attributes at the client boundary. Additional fields are
retained in the models' raw data, which must never be logged. The models do
not represent a complete server schema. The address model formats its available
components for display; the config flow supplies a translated fallback when the
address is empty.

A dwelling is represented by the immutable `OCEADwelling` model in `ocea/models.py`,
identified by its required `id` (the OCEA `local_id`, any nonempty string) and holding its
required, non-null `address` and the resident's occupations when known. It is
built from the resident's dwelling reference (occupations) and the dwelling
details (address and optional building, floor and door designations, with `local.id`
checked against the requested ID).
`OCEAAddress.display_name` formats the address. The integration's
`presentation.py` module formats dwelling titles and selector labels using that
address and any available building, floor and door values without translating
those designations. The config flow supplies the translated missing-address
fallback and occupation status. The `local_id` is never used as a visible name.

Three collections are kept distinct. The dwellings known to the API are
`dict[str, OCEADwelling]` keyed by `local_id`: the config flow builds it from the
accessible dwellings to offer choices, and account setup merges resident references
and dwelling details into the account runtime's `known_dwellings`. Configured
dwellings are the account's subentries, keyed by `subentry_id`. Each
`OCEADwellingRuntime` (also keyed by `subentry_id`) references the same model as
its coordinator and owns its history manager; business data is never copied.
If details for a dwelling are unavailable, it has no runtime until discovery
succeeds on a scheduled account reload; other dwellings remain usable.

For dated consumption items, the client distinguishes generic, water and RFC
responses using `type`; only the water variant declares `fuiteEstimee`.
The client also retains an unclassified shape for missing, unknown or
incompletely understood variants. Type guards check the discriminator and
variant fields before constructing the typed models, without rejecting
previously accepted data.
Legacy leak fields remain usable even when the discriminator is missing.

Dashboard and consumption values are converted to finite `Decimal` values at
the API boundary. Dated readings use `date` for calendar-only dates and
timezone-aware `datetime` for timestamps. Explicit offsets are preserved;
naive timestamps are interpreted in `Europe/Paris`. Ambiguous or nonexistent
local times are invalid rather than guessed. When the latest calendar-only
reading cannot be ordered against a timestamp on the same Paris day, its
latest-reading metadata is unavailable.

Occupation timestamps retain their supplied offset: dwelling selection compares
instants, while history uses the calendar dates written by the API for occupation
start and end. Meter installation dates retain their existing calendar-date
interpretation.

The coordinator ignores individual consumption readings with invalid or
missing dates or values, warns without logging their contents, and aggregates
the remaining values. A partial total can understate actual consumption; a
nonempty series with no valid readings is unavailable. An empty series keeps
its existing behavior. Latest-reading metadata is unavailable when an invalid
date prevents ordering or the latest reading is invalid, so a stale leak
estimate cannot be reported as current. Numeric values are converted to floats
at the sensor boundary to preserve Home Assistant's exposed values. The dashboard
accepts the exact API fluid code `Cetc`; unsupported fluid codes are ignored with
a sanitized warning. History synchronization saves individually valid readings
from partial responses and retries the period without advancing its cursor. After
five incomplete attempts it moves past the period, so a permanently invalid
reading cannot block newer days; regular rechecks request it again.
Responses with refused consent or duplicate dates are rejected entirely.

The client owns authentication state but is not bound to a dwelling. Each
dwelling-specific call receives its local ID explicitly, and POST methods
receive their complete typed payload from the caller. Dynamic URL segments are
encoded independently. The coordinator constructs the device and consumption
requests for the configured dwelling.

## Runtime flow

The initial setup flow validates the submitted credentials through B2C,
retrieves the typed resident, and checks dwelling access before saving anything.
It creates an account-level config entry and its first dwelling subentry;
additional dwellings can be added through the subentry flow without re-entering
credentials. The account entry uses the validated nonempty resident identifier as its unique
ID. Reauthentication and reconfiguration compare this identity, preserve the
configured dwellings, and update the title from validated resident data.
Reconfiguration keeps the stored password hidden and applies
changes through `data_updates` so unrelated entry data is retained.

When an account entry is set up, the integration creates one Home
Assistant-managed HTTP session and API client shared by its dwellings, and
validates account authentication and compares the returned resident identifier
with the entry's unique ID even if there are no dwellings. Each
dwelling subentry receives its own coordinator and history manager. The first
coordinator refresh discovers that dwelling's supported water and CETC meters
and associated device metadata. Meter discovery is cached for the loaded
dwelling. A failed initial discovery is retried by that dwelling's coordinator,
without blocking other dwellings; its entities are added when discovery succeeds.
If every configured dwelling fails its first refresh, Home Assistant retries
the account setup instead of waiting for the normal polling interval.
The coordinator then fetches dwelling totals and each discovered
meter's current-month historical readings on the five-hour interval; these are
not real-time measurements. Entity platforms
expose leak estimates and alerts to Home Assistant, while each history manager
imports dated water and CETC PDS readings and separate dwelling water and CETC
readings as external statistics.
A v1 upgrade does not recreate the former consumption sensors or migrate their
Recorder history into the external statistics; existing Recorder data is not
explicitly deleted. Dashboards and automations using those sensors need updating.
A parent with no dwellings remains loaded and listens for additions.

Schema-version 1 and 2 entries are migrated without network access. The old
dwelling becomes a subentry, existing registry entries are associated with it,
and any entry-keyed history cache is copied to the hashed dwelling key. A
durable marker permits registry reconciliation after an interrupted save. The
parent identity is established from the authenticated resident during setup;
an existing identity is never replaced, and a conflicting account blocks setup.
Old entries are not automatically merged. Unfinished development transitions
remain unsupported.
Dwelling fluid discovery does not depend on PDS discovery and uses the same
supported-fluid metadata. The front-end identifies the thermal fluid as `Cetc` and
maps it to kWh; the client classifies generic, water, RFC and unclassified
consumption responses while retaining OCEA's wire fields. A meter-specific
read failure makes that meter's leak entities unavailable without discarding
successful readings from other meters or the dwelling totals. A successful
response without a leak estimate produces an unknown state rather than
reporting “no leak.”

Current-month requests and historical timestamps use `Europe/Paris` as the
integration's calendar convention, independent of Home Assistant's configured
timezone. The actual timezone of OCEA's daily aggregation is not established.
For a PDS, the identity key hashes the dwelling ID and PDS ID; for a dwelling,
it hashes the dwelling ID alone. Dwelling external statistic IDs combine that
key with the supported fluid's `fluid_key` and a `consumption` suffix. PDS
external statistic IDs combine the dwelling-and-PDS key with only the
`consumption` suffix and are therefore independent of the fluid. The IDs do
not depend on the config-entry ID, cache generation, history start date, device
serial number or timezone. The private Store uses a hash of the dwelling ID in its storage key and indexes
each series' progress and daily values by its full statistic ID. This keeps
cache identity stable when config entries are reorganized without placing a
resident identifier in the Store key. For each occupation, dwelling water and
CETC history requests start at the later of its start and the earliest valid
installation date among the discovered meters of that fluid. Requests respect
inclusive occupation ends and skip future occupations. Invalid dates or
overlapping occupations prevent history synchronization until discovery succeeds
with valid periods. Within each dwelling's series, the progress key hashes the
occupation's original start date, independently of its end date and the
selected meter's installation date. When the end becomes known, progress is
retained and pending requests are limited to the updated occupation bounds.
The coordinator retains one selected device per PDS, so other devices returned
for the same PDS are not considered. Missing or invalid installation dates are
warned about; with partially valid dates the minimum of those dates is used, which
may be later than the true earliest installation. If no valid date or matching
meter is available, requests fall back to the occupation start with a warning.
Meter discovery remains cached until the integration is reloaded. If a request
bound changes, stored values are retained while dwelling and PDS requests respect
their current bounds, including after a selected meter is replaced. Display names
include the dwelling ID, the fluid label and `consumption`; PDS names also
include the serial number or a fallback derived from the PDS identity key.
If the Store is absent or invalid, the manager can rebuild under the current
statistic ID using Recorder and OCEA data; Recorder rows at matching timestamps
can be updated and are not reset by cache reconstruction.

The history manager owns its background task, separate from the five-hour data
coordinator. Entry setup starts the manager and registers `async_stop()` for
entry unload; `async_stop()` cancels and awaits its worker. The worker uses Home
Assistant's background-task API, which also cancels it during Home Assistant
shutdown. It backfills inclusive periods through the end of each calendar year,
bounded by the last completed day. After an HTTP 413 response, it reduces and
persists the per-series technical range limit without changing the calendar-year
boundary; successful ranges advance the cursor to the following day. The legacy
stored `chunk_days` value of 90 is treated as uncapped, even if it originally
resulted from an HTTP 413 response. Concurrent history
requests are capped at three per manager, while the shared API client also
limits concurrent API requests across all dwellings. API and network errors during history
requests leave the period's cursor in place and use a persisted exponential retry
delay, including the failed range and recheck type. A recheck that still fails
after five attempts is postponed to its next regular occurrence, while a backfill
keeps retrying daily until OCEA responds. Authentication failures and
failures during resident or fluid discovery use a global exponential retry delay
held in memory. A failed series does not block the others.

Unexpected synchronization errors are logged by exception type without their
details. If a series fails unexpectedly, the worker waits for the other
concurrent series to finish. It retries synchronization after at least 60
seconds, respecting longer scheduled delays. An unexpected scheduling error
also results in a 60-second delay. During entry unload, `async_stop()` awaits
worker cancellation before the session is detached.
The manager requests history only through the last completed day in its
`Europe/Paris` calendar.
Once an occupation catches up, active periods check a three-day overlap daily.
Older periods, including ended occupations, are revisited weekly using the same
annual boundaries to find late corrections. When OCEA returns a changed daily
value, the manager recalculates and republishes cumulative sums and affected
initial Recorder rows from the first changed day onward. A missing date is not
synthesized as zero or interpreted as a deletion. The API's maximum supported
period remains an empirical limit. Requests currently encode each inclusive
integration-side period with a midnight UTC start and a `23:59:59.999Z` end.
The observed portal uses midnight UTC for both bounds, but the server's
end-boundary semantics and data consolidation cannot be established from the
available offline examples.

The portal maps `Cetc` to kWh and sums consumption values for equivalences.
The integration treats daily values from both dwelling and PDS endpoints as
consumption, not cumulative indexes, and accumulates each series separately.
The available evidence does not fully establish the server semantics for both
endpoints; dwelling and PDS totals may overlap and must not be added together.

## Integration modules

| Module | Responsibility |
| --- | --- |
| `__init__.py` | Account-entry lifecycle: create a shared HTTP session and API client, set up per-dwelling coordinators and history managers, forward platforms, and clean up on unload or subentry removal. |
| `config_flow.py` | Account setup, dwelling subentry setup, reauthentication, and reconfiguration. Validate credentials with the client, derive dwelling IDs and account titles from resident data, and persist validated config. |
| `coordinator.py` | Discover PDS/meter metadata at startup; fetch and normalize dwelling totals and per-meter readings; expose a typed coordinator payload and translate API failures to Home Assistant update/auth errors. |
| `history.py` | Own the background-task lifecycle for dwelling and PDS history, persist per-series progress, and enqueue external Recorder statistics. |
| `entity.py` | Shared coordinator entity base, device metadata, and stable unique-ID construction for dwelling and meter entities. |
| `sensor.py` | Estimated-leak sensors for water meters when OCEA provides estimates. |
| `binary_sensor.py` | Per-meter leak state, derived from the latest estimated-leak value. Missing estimates are unknown, not “no leak.” |
| `const.py` | Integration domain, version/User-Agent, config keys, polling interval, and fluid-to-sensor mapping. |
| `strings.json`, `translations/` | Config-flow, entity, and device translations. Keep the source and English/French translations aligned when translated keys change. |
| `ocea/` | Asynchronous OCEA API client, browser-compatible B2C authentication, API models, protocol constants, and client exceptions. This package uses but does not own the injected HTTP session. |
| `ocea_cli.py` | Standalone manual API-testing CLI. It intentionally runs without Home Assistant and uses `requests`; it is not the integration's runtime client. |

Tests live under `tests/`. Config-flow and entry lifecycle behavior is covered
in `test_config_flow.py` and `test_setup.py`; coordinator and sensor behavior in
`test_consumption_sensors.py`, `test_api_meters.py`, and
`test_leak_binary_sensor.py`; authentication/client behavior in
`test_ocea_client.py`; and API model validation in `test_models.py`.

## Boundaries and invariants

- One account entry owns the lifetime of its Home Assistant-created session and
  shares its client across dwelling subentries; `OCEAApiClient` and
  `OCEAAuthentication` use it but do not close it. Config flows use their own
  isolated sessions so cookies are not shared across accounts or flow attempts.
- Preserve the browser-compatible B2C flow, including cookie handling, PKCE,
  redirect parsing, and the User-Agent prefix. Authentication changes require
  focused client tests.
- Credentials are stored in config-entry data; access and refresh tokens are
  held by the client in memory. Never put credentials, tokens, cookies,
  resident/dwelling identifiers, or authenticated API responses in logs,
  documentation, fixtures, or committed output.
- Debug response summaries contain only known field paths, JSON types, bounded
  list lengths, selected format categories, and explicitly allowlisted
  non-sensitive codes. Unknown keys are represented by keyed, per-client
  ephemeral fingerprints and their value's type, never their names or values.
  Their names cannot be recovered from these summaries. The traversal is
  bounded and only runs when debug logging is enabled.
- Entity unique IDs are derived from the dwelling and, for meter entities, the
  PDS identifier. Changing this scheme can orphan existing entities; treat it
  as a migration, not a cosmetic refactor.
- The account config-entry unique ID is the validated nonempty resident identifier; each
  dwelling subentry's unique ID is its OCEA dwelling ID. Home Assistant entry
  and subentry IDs remain separate from both identifiers.
- OCEA dwelling (`local_id`) and PDS identifiers are globally unique, so
  dwelling deduplication and the existing history-cache keys remain global.
- A dwelling subentry owns its coordinator, entities and history cache. Removing
  one subentry must not remove another dwelling's cache or Recorder statistics.
- PDS discovery is cached for the lifetime of the loaded entry. Reload the
  integration to synchronize meter additions or removals.
- Keep the polling interval at five hours unless a separately requested and
  tested behavior change says otherwise.

When behavior or module ownership changes, update this document alongside the
affected implementation and tests.
