# OCEA Smart Building - Home Assistant Integration

[![marketplace][marketplace-badge]][marketplace-url]
[![release][release-badge]][release-url]
[![installations][installations-badge]][installations-url]

Home Assistant integration to monitor water and heating consumption from the [OCEA Smart Building](https://espace-resident.ocea-sb.com) resident portal.

Contributors can consult the independent [read-only API reference](docs/api/README.md).

## Features

- Dated cold- and warm-water consumption statistics in m³ for each PDS
  (point of measurement)
- Separate dated cold- and warm-water consumption statistics in m³ per dwelling
- Dated **CETC heating** statistics in kWh per PDS and dwelling (`Cetc` in
  the OCEA API), based on the resident portal's fluid and unit mapping
- Leak detection for each individual water meter
- Water statistics are compatible with the **Energy dashboard**
- Automatic Azure AD B2C authentication (no headless browser needed)
- Automatic token refresh
- UI-based configuration
- Native Home Assistant reconfiguration for the email and password

## Installation

### Marketplace (Home Assistant 2026.11 and above, recommended)

[![Open your Home Assistant instance and open this repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=Triskae&repository=ha_ocea_smart_building&category=integration)

Since Home Assistant 2026.11, HACS is built into Home Assistant as the
[Marketplace](https://www.home-assistant.io/integrations/marketplace/), found
under **Settings** → **Marketplace**. This integration is available in its
catalog.

1. Open the integration with the button above, or search for **OCEA Smart Building** under **Settings** → **Marketplace**
2. If this is your first time using the Marketplace, read the notice and accept it
3. Select **Install**, which takes you straight into the [configuration](#configuration)

If you previously installed the integration with HACS, Home Assistant migrates
it to the Marketplace automatically when you upgrade to 2026.11. You do not
need to reinstall it.

### HACS (Home Assistant 2026.10 and below)

On earlier versions, install the integration with HACS, where it is available
in the default repository:

1. [Open the repository in HACS](https://my.home-assistant.io/redirect/hacs_repository/?owner=Triskae&repository=ha_ocea_smart_building&category=integration)
2. Select **Download**
3. Restart Home Assistant

### Manual

Copy `custom_components/ocea_smart_building/` into `config/custom_components/` and restart Home Assistant.

## Configuration

[![Open your Home Assistant instance and add the integration](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=ocea_smart_building)

Settings → Devices & Services → Add Integration → "OCEA Smart Building"

- **Email**: your OCEA resident portal email
- **Password**: your OCEA password

The integration creates one Home Assistant entry for the OCEA account and a
dwelling subentry for the selected dwelling. If your account has one accessible
dwelling, it is selected automatically. If several are accessible, choose which
one to monitor. To monitor another dwelling on the same account, open the
integration entry and select **Add dwelling**; you do not need to enter the
credentials again. OCEA dwelling and PDS identifiers are globally unique; a
dwelling can only be added once, even if several accounts can access it. The displayed occupation
status is indicative, based on the dates supplied by OCEA, and does not
determine access.

The integration's System Health page reports update status per configured
dwelling and aggregates per-meter reading availability across loaded account
entries. After a failed update, cached readings for that dwelling are counted as
unavailable until its next successful update.

### Water meters

The integration imports an external statistic for each cold- or warm-water PDS.
Water consumption is not exposed as a sensor. Leak entities remain available
per water meter.

When the detailed OCEA response includes `fuiteEstimee`, an additional
`Fuite estimée` sensor is created for that meter. It uses m³ and represents the
latest leak estimate reported by OCEA; it is not created when OCEA provides no
leak estimate. If OCEA starts reporting a leak after setup, the entity is added
automatically during the next coordinator update; no integration reload is
needed.

The integration also creates a `Fuite détectée` binary sensor for every
individual water meter. It is `off` when OCEA reports an estimated leak of
`0`, and `on` when the estimate is greater than `0`. If OCEA responds without
an estimate, the binary sensor is unknown rather than being treated as `off`.
If the meter cannot be reached, its leak entities are unavailable.

Use this binary sensor in automations, for example:

```yaml
alias: Alerte fuite d'eau OCEA
trigger:
  - platform: state
    entity_id: binary_sensor.ocea_smart_building_compteur_cuisine_fuite_detectee
    from: "off"
    to: "on"
action:
  - service: notify.mobile_app_telephone
    data:
      title: Fuite d'eau détectée
      message: Le compteur OCEA signale une fuite estimée.
```

The integration polls OCEA every five hours. Leak detection therefore follows
that refresh interval and is not real-time.

If OCEA returns an invalid or incomplete dated reading, the coordinator skips
it and logs a warning; its meter total can therefore be incomplete. The history
synchronizer does not advance over a response containing invalid readings and
retries that period later.

The integration discovers the available PDS and meter serial numbers during
setup, then refreshes each meter's consumption for the current calendar month.
Each PDS is named as a service point using its OCEA PDS ID. Its associated
physical meter is named for the PDS fluid and the meter serial number, or its
device ID when the serial number is unavailable. An unassociated meter uses a
generic name. A fluid is not reported as the PDS or meter hardware model.
The physical meter's manufacturer, model, and software and hardware versions
are omitted because no reliable OCEA source for them is known.
If one meter is temporarily unavailable, its leak entities remain present but
unavailable until a later refresh succeeds; other meters continue to update.
PDS and physical meter inventories are refreshed independently at each poll.
Complete, unambiguous inventories allow absent devices and their own entities
to be removed when registry dependencies permit; incomplete, invalid or failed
responses never authorize cleanup for that inventory. Removing a PDS does not
delete its Recorder history or a physical meter still listed by OCEA.

### Developer structure

See [docs/architecture.md](docs/architecture.md) for module responsibilities,
data flow, and contributor-facing design invariants.

### Manual consumption explorer

The standalone CLI uses Python and `requests`, without Home Assistant:

Run the following commands in Bash. If your terminal uses another shell, such
as zsh, run `bash` first; the password prompt below uses Bash-specific options.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install requests
read -r -s -p "OCEA password: " OCEA_PASSWORD; echo
.venv/bin/python ocea_cli.py --email "YOUR_EMAIL" --password "$OCEA_PASSWORD" --verbose
unset OCEA_PASSWORD
```

Replace `YOUR_EMAIL` with your OCEA login. The password is not typed into shell
history, but it can be visible to other users through the process arguments
while the command runs. Use a trusted machine.

The CLI displays dashboard totals, requests dwelling-level consumption for
each supported fluid advertised by the first dwelling, and queries every
measurement point (PDS), including heating and other fluids. It reports the
unit, presence of known fields, and actual readings for each dwelling fluid;
unexpected fields are counted without displaying their names or values. By
default it requests daily granularity from the start of the current month
through today.
To choose an inclusive interval, add both `--start-date YYYY-MM-DD` and
`--end-date YYYY-MM-DD`. The default dates use the machine's local calendar;
the API request expresses each bound at the start or end of the day in UTC.
`--verbose` adds sanitized request traces.

The API may return no readings or readings spaced by months even when `Day` is
requested; the CLI displays only what OCEA actually returns. Daily readings
are available the following day, so today and future dates are excluded when
checking for missing readings. A failed PDS is reported without stopping the
others, and causes a nonzero exit status. Failure to discover dwelling fluids
or fetch one dwelling series is also reported without stopping PDS exploration.
This tool does not import historical data into Home Assistant.

Dates and consumption values are private even when dwelling and PDS identifiers
are omitted. Review and anonymize output before sharing it; do not commit it to
the repository. Do not share token output:
`--dump-tokens` deliberately displays parts of the authentication tokens.

### Reconfiguration

Open Settings → Devices & Services → OCEA Smart Building, then select the native **Reconfigure** action.

- The current email address is prefilled. A changed email can be saved only
  when OCEA confirms the same resident identifier; another resident requires
  a separate integration entry.
- The stored password is never displayed. Leave the password field unchanged to keep it, or enter a new password to replace it.
- Credentials are validated with OCEA before changes are saved.
- Home Assistant reloads the integration only when the validated configuration has actually changed.

If Home Assistant requests reauthentication, sign in with the same OCEA account
used for the entry. A successful reauthentication also
refreshes the account entry name. Reauthentication and reconfiguration retain
all configured dwellings even if a dwelling is no longer accessible.

Removing a dwelling subentry removes its devices and entities and its private
history cache; imported Recorder statistics are not deleted. Review automations,
dashboards and other references before removal. Removing the account entry
removes all of its dwelling subentries and their caches, but also leaves
Recorder statistics intact.

### Upgrading an existing installation

Back up Home Assistant before upgrading. Single-dwelling entries using schema
versions 1 or 2 are migrated to an account and a dwelling subentry without
requiring network access. The resident identity is established after successful
authentication. Existing leak entities and meter devices retain their identities
and customizations. An older private history cache, when present, is copied to
the dwelling cache. Until the resident identity is established, reauthentication
requires the existing email and a dwelling listed on the account.

Consumption from OCEA is historical data, not a real-time measurement. The
former consumption sensors are intentionally not recreated; their registry
entries may remain unavailable. Review dashboards, automations and Energy
sources that referenced them. The integration does not explicitly delete their
Recorder history, but retention is governed by Home Assistant and old sensor
statistics are not merged into the new external statistics.

Entries belonging to the same resident are not automatically merged. If more
than one old entry resolves to the same account, the additional entry cannot
finish setup; its configuration and history are retained for review. Do not
remove it before backing up and reviewing its customizations and references.
Unfinished development transitions remain unsupported.

## Energy dashboard

In Settings → Dashboards → Energy → Water consumption, select the OCEA
external statistics for either the dwelling or its meters. Do not select both
for the same water consumption: the dwelling series can include those meters
and would be counted twice. Replace the old OCEA
sensor sources instead of adding both: otherwise water may be counted twice.
Home Assistant does not change existing Energy dashboard settings automatically.
The previous water consumption entities are no longer provided; check dashboards
and automations that referenced them. Their existing Recorder history is not
deleted or migrated into the new statistics.
After an update that changes a PDS statistic ID, reselect the new OCEA meter
series in the Energy dashboard if that meter was previously selected.

The integration progressively fetches daily dwelling water and CETC readings
for each occupation, starting at the later of its start and the earliest valid
installation date among the selected meters for that fluid. If some installation
dates are missing or invalid, only valid dates are considered; if none is valid
or no meter is found, the occupation start is used. Both cases produce a warning.
The actual earliest installation may be unknown, and the API's historical
availability before the selected installation date is not established.
Only one device per PDS is selected, and meter discovery is cached until the
integration is reloaded. PDS history starts at the later of the occupation start
and that PDS's selected meter installation date. Occupation end dates are inclusive;
future occupations are ignored. Invalid dates or overlapping occupations prevent
history synchronization until discovery succeeds with valid periods.

The history manager runs separately from the five-hour current-data coordinator.
It backfills completed days in inclusive periods ending at the end of each
calendar year, bounded by the last completed day. If the server responds with
HTTP 413, it reduces the requested range and persists that technical limit for
the series; subsequent requests continue from the day after the last successful
period. Each occupation has independent progress and retries. Once caught up,
it checks the last three completed days of active occupations daily and revisits
older periods, including ended occupations, weekly using the same annual
boundaries. A correction is applied when its period is rechecked; the time for a
full pass depends on the amount of history. Missing readings are not estimated,
and an omitted date is not treated as zero or as a deletion. Earlier readings
from a replaced meter may not be requested from OCEA, but already imported
readings are retained.

The integration uses `Europe/Paris` as its calendar convention; OCEA's actual
aggregation timezone is not established. Daily values are assigned to the last
full hour of that day; they are not hourly measurements. The Home Assistant
timezone does not affect the statistic ID or the day assigned to a reading. A
PDS statistic series is identified by the dwelling and PDS. A
replacement device using the same PDS therefore continues that PDS series; a
different PDS creates a different series. Dwelling series have separate stable
identifiers derived from the dwelling and fluid. Statistic display names include
the dwelling identifier, which is visible in Home Assistant and stored in
Recorder metadata.

Backfill progress and readings are cached privately in Home Assistant. If the
cache is missing or invalid, the integration can rebuild history under the same
statistic ID using Recorder and available OCEA data; existing Recorder
statistics are neither reset nor deleted. Removing an entry deletes its cache
but leaves Recorder statistics intact. Changing or removing an occupation or
changing a meter installation date can change which dates OCEA is asked for,
but previously cached and published values are retained, even outside the new
boundaries. These changes do not change the PDS statistic ID.

Home Assistant does not support a fixed or entity price for an external water
statistic; this integration does not provide a separate cost statistic.

The resident portal identifies the thermal fluid as `Cetc`, maps it to kWh and
adds consumption values for its equivalence calculations. A daily PDS response
has been observed with dated `consommations` values in kWh; dwelling responses
use the same expected format. These indications do not establish the server's
complete semantics for both endpoints. The integration assumes daily
consumption values and requires kWh for both, rejecting a different or missing unit.
Unavailable or invalid data is not imported. An unavailable installation date
also prevents importing that PDS. Daily values must represent consumption
rather than cumulative meter indexes. Dwelling and PDS heating statistics may
overlap and should not be counted together. An energy statistic does not
establish that the heat is electricity or that a specific Energy dashboard
section is appropriate for it.

The former dwelling-level CETC sensor is no longer provided, even when no CETC
PDS history is available. External statistics are not sensor entities: update
any dashboards and automations that referenced the old sensor. Its existing
Recorder history is not deleted or migrated into the new statistics.

## Troubleshooting

### The integration cannot connect or asks for authentication

Check that you can sign in to the OCEA resident portal and that Home Assistant
can access the internet. If your credentials have changed, use the integration's
**Reconfigure** action to update them. If a meter is missing after replacement,
reload the integration to rediscover the available meters. The System Health
page can help identify connection or meter-reading failures.

If history synchronization encounters an unexpected error, it logs the error
and retries automatically; historical statistics may be delayed.

You can download diagnostics from the integration menu in Settings → Devices &
Services. They omit credentials and dwelling or meter identifiers, but include
consumption data; review the file before sharing it.

Debug logging can also be enabled:

```yaml
logger:
  logs:
    custom_components.ocea_smart_building: debug
```

The integration's debug messages summarize API response shapes, types and
selected formats without logging account data or measurement values. Unknown
field names are replaced by temporary per-client fingerprints, so they cannot
be recovered from the logs. Other Home Assistant components may log different
information; review logs before sharing them.

## Removing the integration

In Settings → Devices & Services, open OCEA Smart Building and select
**Delete** from the integration menu. This removes its configuration and
entities from Home Assistant; it does not delete your OCEA account.
Then uninstall it from **Settings** → **Marketplace** (or from HACS on Home
Assistant 2026.10 and below) and restart Home Assistant to remove the
integration files.

<!-- Badge references -->
[marketplace-badge]: https://img.shields.io/badge/Home%20Assistant-Marketplace-41BDF5.svg?logo=home-assistant&logoColor=white
[marketplace-url]: https://my.home-assistant.io/redirect/marketplace_repository/?owner=Triskae&repository=ha_ocea_smart_building&category=integration
[release-badge]: https://img.shields.io/github/v/release/Triskae/ha_ocea_smart_building
[release-url]: https://github.com/Triskae/ha_ocea_smart_building/releases
[installations-badge]: https://img.shields.io/badge/dynamic/json?color=41BDF5&logo=home-assistant&label=integration%20usage&suffix=%20installs&cacheSeconds=15600&url=https://analytics.home-assistant.io/custom_integrations.json&query=$.ocea_smart_building.total
[installations-url]: https://analytics.home-assistant.io/custom_integrations.json
