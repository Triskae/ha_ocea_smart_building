# Incomplete data formats

The [OpenAPI document](openapi.yaml) is a read-only reference for consultation
operations. Field meanings are informed by supplied API observations and the
client code that uses those fields. Observations establish only the values and
structures they contain; client code establishes how fields are interpreted,
not the complete format of every server response. The reference is not a
complete server contract.

Evidence and limitations belong in this document. OpenAPI field descriptions
state what a value means; they do not qualify its source or imply that a
response has been observed when it has not.

Enum values are not closed enumerations: they list values declared in the
specification, but do not establish an exhaustive set of server responses or
that every value is accepted by every operation or returned for every account.

## Identifiers and models

- A PDS identifier and a device `pdsId` identify a measurement point and must
  remain distinct from the PDS code. They are nonempty strings; `pdsId` is
  required to associate a device with its point of service.
  `UUID v4 observed` applies to some captured fields, but
  `Observed PDS identifiers are 40-character hexadecimal strings` is only a
  measurement-point format observation, not a universal contract.
- A PDS code, if present, is optional string metadata. It must not replace the
  PDS identifier.
- Device `id`, `pdsId` and `numeroSerie` have distinct meanings: physical
  device identifier, associated measurement-point identifier and physical
  serial number. They are equipment metadata, not Home Assistant entity
  identity. The raw device response has not established that all three fields
  are always present; the integration currently uses `pdsId` and accepts a
  missing serial number.
- `resident.id` identifies the resident account. A nonempty opaque string is
  valid; stability across email changes is not guaranteed by the supplied
  observations.
- `occupations[].logementId` and `local.id` identify the dwelling. The dwelling
  identifier must be nonempty and match the requested dwelling.
- `OCEADwelling.id` is the OCEA `local_id`. It is separate from Home Assistant
  entry, subentry and entity identifiers. Private history keys are hashes of
  dwelling identifiers.

The resident response provides dwelling references; the dwelling response
provides the matching dwelling and address. The integration combines those
responses into a dwelling model with address, occupations and optional building,
floor and door designations.

## Types and nullability

The schemas retain observed formats and the formats expected by the client
models. A property not listed as required is optional. A nullable schema
records a supported or tolerated form; it does not prove that the server sends
`null`. For unobserved responses, model-derived types describe the client's
expected values, not a complete guarantee about server responses.

String fields must contain strings when present unless the schema explicitly
allows `null`. Address components, PDS locations and dwelling designations
follow this rule. PDS `emplacement` accepts a string or `null`.

Numeric readings accept JSON numbers and decimal strings when required by the
integration's parsing rules. Consumption parsing supports a comma decimal
separator. Reading dates may be ISO dates or timestamps; unsupported values
may be unavailable. These behaviors are compatibility rules, not evidence of
all possible server representations.

The supplied resident response places resident details under `resident`, and
the dwelling response places dwelling details under `local`. The observations
include a root-level string `codeClient` on the resident response; under
`resident`, they include a string `civilite` and a null `externalIdentity`;
under `local`, they include strings for `numeroLot` and `identificationLocal`,
a boolean for `isPatrimoineHarmonie`, and a null `referenceClient`.

The supplied OCEA portal JavaScript maps `resident.civilite`,
`resident.externalIdentity`, `local.referenceClient` and `local.numeroLot`.
The [ocea-exporter Go client](https://github.com/sywesk/ocea-exporter/blob/main/pkg/oceaapi/models.go)
also defines `codeClient`, `resident.civilite`, `local.referenceClient`,
`local.numeroLot`, `local.identificationLocal` and `local.isPatrimoineHarmonie`.
The [gladys-ocea client](https://github.com/guim31/gladys-ocea/blob/main/src/ocea/parse.js)
reads `local.identificationLocal`. A null observation does not establish a
non-null representation for `externalIdentity` or `referenceClient`.

The schemas also retain optional root-level counterparts of resident and
dwelling fields represented by client models. Apart from resident response
fields such as `codeClient`, `nomClient` and `logOutCallbackUrl`, these
counterpart paths were not present at the root of the supplied responses.
Their presence and nullable formats at those paths are not confirmed by the
observations.

Alert, dashboard measurement, insight, comfort and goal responses have not
been observed in the supplied exchanges. Their partial structures reflect the
fields and formats used by the client. Their OpenAPI types represent those
client expectations; raw response types and nullability remain unconfirmed.

## Presentation and grouping

Display units and labels are presentation details, not proof of the raw server
unit for a fluid or measurement. Unit and fluid mappings are limited to the
cases recognized by the integration.

Portal granularity choices describe requested grouping. They do not establish
server aggregation rules, date boundaries or which combinations are available.

If PDS locations are missing or disagree, the integration uses a single known
location when appropriate and an unclassified fallback otherwise. The fallback
is for presentation only and does not change the measurement-point
identifier.

## Main unknowns

The following areas remain only partially established:

- Complete resident, dwelling, site and nested consent structures.
- Dwelling devices and resident links.
- Complete PDS and equipment optionality, dates and serial numbers.
- Server representations and nullability for consumption, dashboards,
  comfort, insights, alerts and goals.
- Date formats, time zones, boundaries, aggregation and retention.
- Unit and fluid mappings outside the observed integration paths.
- The name and type of external identity values.

Fixture values are synthetic replacements, not observations of original server
data. Future observations must be limited to authorized resources and
anonymized before recording. See the [fixture policy](README.md#fixtures-and-privacy).
