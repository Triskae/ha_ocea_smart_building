"""Offline consistency checks for the OCEA API reference."""

from __future__ import annotations

import ast
import json
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from scripts.validate_api_fixtures import fixture_schema_ref

ROOT = Path(__file__).parents[1]
API = ROOT / "docs" / "api"
CLIENT = ROOT / "custom_components" / "ocea_smart_building" / "ocea" / "client.py"
METHODS = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}


class UniqueKeyLoader(yaml.SafeLoader):
    """Reject duplicate mapping keys instead of silently replacing operations."""

    def construct_mapping(self, node, deep=False):
        """Construct a mapping with unique keys."""
        self.flatten_mapping(node)
        mapping = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if key in mapping:
                raise ValueError(f"Duplicate YAML key: {key}")
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def load_yaml(path: Path) -> dict:
    """Load a reference document without accepting duplicate keys."""
    data = yaml.load(path.read_text(encoding="utf-8"), Loader=UniqueKeyLoader)
    assert isinstance(data, dict)
    return data


def validate_references(document: dict) -> None:
    """Resolve every local JSON pointer, rejecting external references."""
    def walk(value):
        if isinstance(value, dict):
            if "$ref" in value:
                ref = value["$ref"]
                assert isinstance(ref, str) and ref.startswith("#/"), f"Invalid ref: {ref}"
                target = document
                for part in ref[2:].split("/"):
                    part = part.replace("~1", "/").replace("~0", "~")
                    assert isinstance(target, dict) and part in target, f"Broken ref: {ref}"
                    target = target[part]
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk(document)


def validate_inventory(inventory: dict, coverage: dict, spec: dict) -> None:
    """Check inventory, client coverage and supported OpenAPI operations agree."""
    assert inventory["version"] == coverage["version"] == 1
    entries = inventory["operations"]
    assert isinstance(entries, list) and entries
    known = {}
    supported = {}
    for entry in entries:
        assert isinstance(entry, dict)
        op_id = entry["id"]
        assert isinstance(op_id, str) and op_id and op_id not in known
        known[op_id] = entry
        assert isinstance(entry["source"], str) and entry["source"]
        assert isinstance(entry["domain"], str) and entry["domain"]
        evidence = entry["evidence"]
        assert isinstance(evidence, list) and evidence
        assert len(evidence) == len(set(evidence))
        assert set(evidence) <= {"discovered", "observed", "verified", "implemented"}
        observations = entry["observations"]
        assert isinstance(observations, list)
        assert len(observations) == len(set(observations))
        assert set(observations) <= {"request", "response"}
        assert ("observed" in evidence) == bool(observations)
        if "verified" in evidence:
            assert {"discovered", "observed"} <= set(evidence)
        assert isinstance(entry["note"], str) and entry["note"]
        assert entry["access"] == "read_only"
        assert entry["method"] in {"GET", "POST"}
        assert isinstance(entry["path"], str) and entry["path"].startswith("/api/v1/")
        key = (entry["path"], entry["method"].lower())
        assert key not in supported
        supported[key] = op_id

    assert spec["openapi"].startswith("3.1.")
    found = {}
    for path, path_item in spec["paths"].items():
        for method, operation in path_item.items():
            if method not in METHODS:
                continue
            key = (path, method)
            assert key in supported, f"Unsupported operation: {method} {path}"
            assert operation["operationId"] == supported[key]
            assert operation["x-ocea-access-mode"] == "read-only"
            if method == "post":
                assert operation.get("description"), "POST needs an evidence explanation"
            assert operation["operationId"] not in found
            found[operation["operationId"]] = key
    assert set(found) == set(supported.values())
    validate_references(spec)

    class_node = next(
        node for node in ast.parse(CLIENT.read_text(encoding="utf-8")).body
        if isinstance(node, ast.ClassDef) and node.name == "OCEAApiClient"
    )
    client_methods = {
        node.name for node in class_node.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    covered = set()
    for entry in coverage["operations"]:
        op_id = entry["id"]
        assert op_id in found and op_id not in covered
        covered.add(op_id)
        status = entry["status"]
        assert status in {"implemented", "partially_implemented", "not_implemented", "unclear"}
        methods = entry.get("methods", [])
        assert isinstance(methods, list) and set(methods) <= client_methods
        if status in {"implemented", "partially_implemented"}:
            assert methods and "implemented" in known[op_id]["evidence"]
        else:
            assert not methods and "implemented" not in known[op_id]["evidence"]
    assert covered == set(found)


def validate_fixture_observations(inventory: dict, manifest: dict) -> None:
    """Require each fixture's direction to be recorded in the inventory."""
    operations = {entry["id"]: entry for entry in inventory["operations"]}
    for fixture in manifest["fixtures"]:
        assert fixture["operationId"] in operations
        assert fixture["kind"] in operations[fixture["operationId"]]["observations"]


@pytest.fixture
def reference():
    """Read the three reference documents."""
    return (
        load_yaml(API / "inventory" / "endpoints.yaml"),
        load_yaml(API / "inventory" / "client_coverage.yaml"),
        load_yaml(API / "openapi.yaml"),
    )


def test_reference_is_consistent(reference):
    """All supported operations and client methods are cross-referenced."""
    validate_inventory(*reference)


def test_every_openapi_property_has_a_description(reference):
    """Every documented response and request field explains its purpose."""
    _, _, spec = reference

    def walk(value, path="$"):
        if isinstance(value, dict):
            for name, prop in value.get("properties", {}).items():
                assert isinstance(prop, dict)
                assert isinstance(prop.get("description"), str) and prop["description"].strip(), (
                    f"Missing description for {path}/properties/{name}"
                )
            for key, child in value.items():
                walk(child, f"{path}/{key}")
        elif isinstance(value, list):
            for index, child in enumerate(value):
                walk(child, f"{path}/{index}")

    walk(spec)
    for name, parameter in spec["components"]["parameters"].items():
        assert parameter.get("description"), f"Missing description for parameter {name}"


@pytest.mark.parametrize("direction", ["request", "response"])
def test_observation_can_be_one_direction_without_a_fixture(reference, direction):
    """An observation need not cover both directions or have a fixture."""
    inventory, coverage, spec = deepcopy(reference)
    entry = inventory["operations"][0]
    entry["evidence"] = ["discovered", "observed"]
    entry["observations"] = [direction]
    validate_inventory(inventory, coverage, spec)
    validate_fixture_observations(inventory, {"fixtures": []})


@pytest.mark.parametrize(
    ("evidence", "observations"),
    [
        (["discovered", "observed"], []),
        (["discovered"], ["request"]),
        (["discovered", "observed"], ["unknown"]),
        (["discovered", "observed"], ["request", "request"]),
        (["discovered", "verified"], []),
    ],
)
def test_inconsistent_observation_is_rejected(reference, evidence, observations):
    """Evidence labels and valid, unique observation directions must agree."""
    inventory, coverage, spec = deepcopy(reference)
    inventory["operations"][0]["evidence"] = evidence
    inventory["operations"][0]["observations"] = observations
    with pytest.raises(AssertionError):
        validate_inventory(inventory, coverage, spec)


def test_fixture_directions_match_inventory(reference):
    """A fixture must not imply an unrecorded observation."""
    inventory, _, _ = reference
    manifest = load_yaml(API / "fixtures" / "manifest.yaml")
    validate_fixture_observations(inventory, manifest)
    inventory = deepcopy(inventory)
    operation = next(
        entry for entry in inventory["operations"]
        if entry["id"] == manifest["fixtures"][0]["operationId"]
    )
    operation["observations"].remove(manifest["fixtures"][0]["kind"])
    with pytest.raises(AssertionError):
        validate_fixture_observations(inventory, manifest)


def test_correlated_device_fixtures_use_endpoint_specific_pds_references():
    """Keep the observed GET and POST PDS references distinct."""
    fixtures = API / "fixtures"
    pds = json.loads((fixtures / "pds/correlated-list-response.json").read_text())[0]
    dwelling_device = json.loads(
        (fixtures / "devices/dwelling-list-response.json").read_text()
    )[0]
    pds_device = json.loads(
        (fixtures / "devices/pds-correlated-response.json").read_text()
    )[0]

    assert dwelling_device["id"] == pds_device["id"]
    assert dwelling_device["pdsId"] == pds["code"]
    assert pds_device["pdsId"] == pds["id"]
    assert pds["id"] != pds["code"]


def test_client_coverage_is_sorted_by_operation_id(reference):
    """Keep the coverage inventory easy to scan."""
    _, coverage, _ = reference
    operation_ids = [entry["id"] for entry in coverage["operations"]]
    assert operation_ids == sorted(operation_ids)


def test_inventory_excludes_file_operations(reference):
    """Keep the reference focused on the integration's data APIs."""
    inventory, _, _ = reference
    for operation in inventory["operations"]:
        assert operation["domain"] != "documents"
        assert not operation["id"].lower().startswith("export")


def test_broken_schema_reference_is_rejected(reference):
    """A missing schema must not silently pass validation."""
    inventory, coverage, spec = deepcopy(reference)
    spec["paths"]["/api/v1/resident"]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]["$ref"] = "#/components/schemas/Missing"
    with pytest.raises(AssertionError, match="Broken ref"):
        validate_inventory(inventory, coverage, spec)


@pytest.mark.parametrize("classification", ["unknown", "state_changing"])
def test_other_inventory_classifications_are_rejected(reference, classification):
    """Only evidenced consultation operations belong in the inventory."""
    inventory, coverage, spec = deepcopy(reference)
    inventory["operations"][0]["access"] = classification
    with pytest.raises(AssertionError):
        validate_inventory(inventory, coverage, spec)


def test_openapi_documents_known_values_without_account_payloads(reference):
    """Keep known categories while excluding captured account-specific values."""
    _, _, spec = reference
    schemas = spec["components"]["schemas"]
    assert set(schemas["Fluid"]["enum"]) == {
        "Rfc", "Cetc", "Cetf", "EauChaude", "EauFroide", "Radiateur", "Gaz",
        "Electricite", "NonApplicable", "Temperature", "Hygrometrie", "Air",
        "Fioul", "Horaire", "DeltaP", "CO2", "Inconnu", None,
    }
    electricity_profile = spec["paths"]["/api/v1/resident/elecType"]["get"][
        "responses"
    ]["200"]["content"]["application/json"]["schema"]
    assert electricity_profile["$ref"] == "#/components/schemas/ElectricityProfile"
    assert set(schemas["ElectricityProfile"]["enum"]) == {
        "ChauffageChauffeEau", "ChauffageNoChauffeEau",
        "NoChauffageChauffeEau", "NoChauffageNoChauffeEau", "NoResponse",
    }
    assert set(schemas["ConsumptionUnit"]["enum"]) == {"m3", "kWh", None}
    assert set(schemas["ReadingType"]["enum"]) == {
        "NonApplicable", "Visuelle", "Radio", "Tele", None,
    }
    assert schemas["ConsumptionQuery"]["properties"]["granularity"]["enum"] == [
        "Day", "Month", "Hour",
    ]
    distribution = schemas["Dwelling"]["properties"]["fluidesRestitues"]["items"][
        "properties"
    ]["typeDistribution"]
    assert set(distribution["enum"]) == {
        "NonApplicable", "CompteurDivisionnaire", "CompteGeneral",
        "SousCompteurGeneral", "Sectorisation", None,
    }
    alert_level = schemas["Alert"]["properties"]["niveau"]
    assert alert_level["anyOf"][0]["enum"] == [
        "Zero", "Un", "Deux", "Trois", "NonDetermine",
    ]
    alert_category = schemas["Alert"]["properties"]["typeAlerte"]
    api_alert_categories = set(alert_category["anyOf"][0]["enum"])
    assert api_alert_categories == {
        "Fuite", "Declipsage", "Depassement", "Residuel", "Autre",
    }
    assert set(schemas["ConsumptionItem"]["properties"]["type"]["enum"]) == {
        "ConsommationResponse", "ConsommationEauResponse",
        "ConsommationRfcResponse", None,
    }
    site_type = schemas["Site"]["properties"]["type"]
    assert set(site_type["enum"]) == {"Disabled", "Conso", "Documentaire"}
    assert spec["components"]["parameters"]["fluideGroupe"]["schema"]["enum"] == [
        "Eau", "Chauffage", "Thermique", "Electricite", "Gaz", "Temperature",
        "Hygrometrie",
    ]
    assert set(
        schemas["Resident"]["properties"]["occupations"]["items"]["properties"][
            "typeOccupation"
        ]["enum"]
    ) == {"Proprietaire", "Occupant", None}

    allowed_enums = {
        ("components", "schemas", "Fluid"),
        ("components", "schemas", "ElectricityProfile"),
        ("components", "schemas", "ConsumptionUnit"),
        ("components", "schemas", "ReadingType"),
        ("components", "schemas", "Dwelling", "properties", "fluidesRestitues",
         "items", "properties", "typeDistribution"),
        ("components", "schemas", "ConsumptionQuery", "properties", "granularity"),
        ("components", "schemas", "ConsumptionItem", "properties", "type"),
        ("components", "schemas", "Alert", "properties", "niveau", "anyOf", 0),
        ("components", "schemas", "Alert", "properties", "typeAlerte", "anyOf", 0),
        ("components", "schemas", "Site", "properties", "type"),
        ("components", "parameters", "fluideGroupe", "schema"),
        ("components", "schemas", "Resident", "properties", "occupations", "items",
         "properties", "typeOccupation"),
    }
    found_enums = set()

    def assert_no_payload_examples(value, path=()):
        if isinstance(value, dict):
            assert not {"example", "examples", "default"} & value.keys()
            if "enum" in value:
                found_enums.add(path)
            for key, child in value.items():
                assert_no_payload_examples(child, (*path, key))
        elif isinstance(value, list):
            for index, child in enumerate(value):
                assert_no_payload_examples(child, (*path, index))

    assert_no_payload_examples(spec)
    assert found_enums == allowed_enums


def test_documentation_describes_enum_scope_and_evidence_locations(reference):
    """Keep evidence caveats in Markdown and field meanings in OpenAPI."""
    readme = (API / "README.md").read_text(encoding="utf-8")
    formats = (API / "data-formats.md").read_text(encoding="utf-8")
    assert "do not establish the complete" in readme
    assert "closed enumerations" in formats
    assert "not an official OCEA contract" in readme
    assert "Evidence and limitations belong in this document." in formats
    assert "ocea-exporter" in formats
    assert "gladys-ocea" in formats

    def descriptions(value):
        if isinstance(value, dict):
            if "description" in value:
                yield value["description"].lower()
            for child in value.values():
                yield from descriptions(child)
        elif isinstance(value, list):
            for child in value:
                yield from descriptions(child)

    _, _, spec = reference
    assert "not an official OCEA contract" in spec["info"]["description"]
    for description in descriptions(spec):
        assert "portal" not in description
        assert "observed" not in description
        assert "raw response" not in description
    for markdown in API.rglob("*.md"):
        content = markdown.read_text(encoding="utf-8")
        assert "/home/" not in content


def test_device_lookup_responses_use_distinct_device_schemas(reference):
    """Distinguish dwelling device codes from measurement-point identifiers."""
    _, _, spec = reference
    for path, method, name in (
        ("/api/v1/local/{localId}/appareils", "get", "DwellingDeviceList"),
        ("/api/v1/local/appareils", "post", "DeviceList"),
    ):
        response = spec["paths"][path][method]["responses"]["200"]
        actual_ref = response["content"]["application/json"]["schema"]["$ref"]
        assert actual_ref == f"#/components/schemas/{name}"

    for name in ("Device", "DwellingDevice"):
        assert set(spec["components"]["schemas"][name]["properties"]) == {
            "id", "pdsId", "numeroSerie", "fc", "datePose",
        }


def test_correlated_device_fixtures_use_the_correct_pds_identifiers():
    """Keep the two observed PDS links distinct in corresponding examples."""
    dwelling_device = json.loads(
        (API / "fixtures/devices/dwelling-list-response.json").read_text()
    )[0]
    pds_device = json.loads(
        (API / "fixtures/devices/pds-correlated-response.json").read_text()
    )[0]
    pds = json.loads(
        (API / "fixtures/pds/correlated-list-response.json").read_text()
    )[0]
    assert dwelling_device["id"] == pds_device["id"]
    assert dwelling_device["pdsId"] == pds["code"]
    assert pds_device["pdsId"] == pds["id"]
    assert pds["id"] != pds["code"]


def test_response_types_preserve_optional_device_identity(reference):
    """Require the device's measurement-point link, not optional metadata."""
    _, _, spec = reference
    schemas = spec["components"]["schemas"]
    expected = {
        "Pds": {
            "id": {"string"},
            "emplacement": {"string", "null"},
            "fce": {"number", "null"},
        },
        "Device": {
            "id": {"string"},
            "pdsId": {"string"},
            "numeroSerie": {"string", "null"},
            "fc": {"number", "null"},
            "datePose": {"string", "null"},
        },
        "ConsumptionItem": {
            "date": {"string", "null"},
            "valeur": {"number", "string", "null"},
            "isEstimated": {"boolean", "null"},
            "consentement": {"boolean", "null"},
            "fuiteEstimee": {"number", "string", "null"},
            "valeurCoefficientee": {"number", "string", "null"},
            "emplacement": {"string", "null"},
        },
    }
    for name, fields in expected.items():
        schema = schemas[name]
        assert set(schema.get("required", [])) == (
            {"id"} if name == "Pds" else {"pdsId"} if name == "Device" else set()
        )
        for field, types in fields.items():
            actual = schema["properties"][field]["type"]
            assert ({actual} if isinstance(actual, str) else set(actual)) == types
    device = schemas["Device"]
    assert not {"id", "numeroSerie"} & set(device.get("required", []))
    assert "format" not in schemas["ConsumptionItem"]["properties"]["date"]
    assert schemas["Resident"]["properties"]["consentement"]["$ref"].endswith("/Consent")
    assert schemas["Dwelling"]["properties"]["consentement"]["$ref"].endswith("/Consent")
    assert set(schemas["Consent"]["type"]) == {"object", "null"}


def test_partial_response_schemas_keep_client_expected_formats(reference):
    """Retain formats inferred from client parsing for unobserved responses."""
    spec = reference[2]
    paths = spec["paths"]
    schemas = spec["components"]["schemas"]
    goals = schemas["Goal"]["properties"]
    insights = paths["/api/v1/local/{localId}/maitriser/{fluideGroupe}"]["get"][
        "responses"
    ]["200"]["content"]["application/json"]["schema"]["properties"]
    dashboard = schemas["DashboardMeasurements"]["items"]["properties"]
    comfort = schemas["Comfort"]["properties"]["interieur"]["items"]["properties"]
    alert = schemas["Alert"]["properties"]
    threshold_alert = schemas["ThresholdAlert"]["properties"]
    breakdown = insights["consos"]["items"]["properties"]

    expected = [
        (goals["eauFroide"], {"number", "null"}),
        (goals["eauChaude"], {"number", "null"}),
        (insights["consoStart"], {"string", "null"}),
        (insights["valuePerMonth"], {"number", "null"}),
        (insights["valuePerDay"], {"number", "null"}),
        (insights["unite"], {"string", "null"}),
        (insights["consos"], {"array", "null"}),
        (breakdown["value"], {"number", "null"}),
        (breakdown["consoLabel"], {"string", "null"}),
        (dashboard["moyenne"], {"number", "null"}),
        (dashboard["unite"], {"string", "null"}),
        (dashboard["dateDerniereReleve"], {"string", "null"}),
        (comfort["valeurMin"], {"number", "null"}),
        (comfort["valeurAvg"], {"number", "null"}),
        (comfort["valeurMax"], {"number", "null"}),
        (comfort["datePeriode"], {"string", "null"}),
        (comfort["unite"], {"string", "null"}),
        (alert["dateDebut"], {"string", "null"}),
        (alert["dateFin"], {"string", "null"}),
        (alert["numeroSerieAppareil"], {"string", "null"}),
        (alert["emplacementAppareil"], {"string", "null"}),
        (alert["perteTotale"], {"number", "null"}),
        (alert["debitMoyen"], {"number", "null"}),
        (threshold_alert["dateDebut"], {"string", "null"}),
        (threshold_alert["dateFin"], {"string", "null"}),
        (threshold_alert["numeroSerieAppareil"], {"string", "null"}),
        (threshold_alert["emplacementAppareil"], {"string", "null"}),
        (threshold_alert["volumeDepassement"], {"number", "null"}),
        (threshold_alert["seuil"], {"number", "null"}),
    ]
    for field, expected_types in expected:
        actual = field["type"]
        assert ({actual} if isinstance(actual, str) else set(actual)) == expected_types


def test_openapi_preserves_documented_fields_and_response_shapes(reference):
    """Keep every field and partial response shape in the API reference."""
    spec = reference[2]
    paths = spec["paths"]
    schemas = spec["components"]["schemas"]
    resident = schemas["Resident"]["properties"]
    dwelling = schemas["Dwelling"]["properties"]
    assert set(resident) == {
        "resident", "occupations", "notifications", "consentement",
        "nomClient", "codeClient", "logOutCallbackUrl",
    }
    assert set(resident["resident"]["properties"]) == {
        "id", "nom", "email", "telephone", "civilite", "prenom",
        "isWelcomeModaleDisplayed", "dateAccountDisabled", "dateLastConnection",
        "externalIdentity",
    }
    assert set(resident["occupations"]["items"]["properties"]) == {
        "residentId", "codeSite", "logementId", "dateDebut", "dateFin",
        "typeOccupation",
    }
    notification = resident["notifications"]["items"]["properties"]
    assert set(notification) == {"typeNotificationResident", "configurationNotification"}
    assert set(notification["configurationNotification"]["properties"]) == {
        "notifMail", "notifSms",
    }
    assert set(dwelling) == {"local", "fluidesRestitues", "lastOccupation", "consentement"}
    local = dwelling["local"]["properties"]
    assert set(local) == {
        "id", "batiment", "etage", "numeroPorte", "usage", "type", "numeroLot",
        "codeSite", "identificationLocal", "isPatrimoineHarmonie", "adresse",
        "surface", "tantieme", "referenceClient",
    }
    assert set(local["adresse"]["properties"]) == {
        "numeroRue", "complement", "codePostal", "ville", "pays",
    }
    assert set(dwelling["fluidesRestitues"]["items"]["properties"]) == {
        "fluide", "typeDistribution", "typeReleve",
    }
    assert set(dwelling["lastOccupation"]["properties"]) == {
        "nom", "prenom", "dateDebutOccupation",
    }

    dashboard = schemas["DashboardMeasurements"]["items"]["properties"]
    assert set(dashboard) == {"fluide", "moyenne", "unite", "dateDerniereReleve"}
    assert set(schemas["Comfort"]["properties"]["interieur"]["items"]["properties"]) == {
        "valeurMin", "valeurAvg", "valeurMax", "datePeriode", "unite",
    }
    insights = paths["/api/v1/local/{localId}/maitriser/{fluideGroupe}"]["get"][
        "responses"
    ]["200"]["content"]["application/json"]["schema"]["properties"]
    assert set(schemas["Goal"]["properties"]) == {"eauFroide", "eauChaude"}
    assert set(insights["consos"]["items"]["properties"]) == {"value", "consoLabel"}
    assert set(schemas["Alert"]["properties"]) == {
        "niveau", "dateDebut", "dateFin", "fluide", "typeAlerte",
        "numeroSerieAppareil", "emplacementAppareil", "perteTotale", "debitMoyen",
    }
    assert set(schemas["ThresholdAlert"]["properties"]) == {
        "dateDebut", "dateFin", "fluide", "numeroSerieAppareil",
        "emplacementAppareil", "volumeDepassement", "seuil",
    }

    for response, list_schema, item_schema in (
        ("Alerts", "AlertList", "Alert"),
        ("ThresholdAlerts", "ThresholdAlertList", "ThresholdAlert"),
    ):
        response_schema = spec["components"]["responses"][response]["content"][
            "application/json"
        ]["schema"]
        assert response_schema["$ref"] == f"#/components/schemas/{list_schema}"
        assert schemas[list_schema]["type"] == "array"
        assert schemas[list_schema]["items"]["$ref"] == (
            f"#/components/schemas/{item_schema}"
        )
    assert paths["/api/v1/local/{localId}/comfort/{fluide}"]["post"]["responses"][
        "200"
    ]["content"]["application/json"]["schema"]["$ref"] == "#/components/schemas/Comfort"


def test_external_identity_remains_unconstrained(reference):
    """An observed null does not establish a non-null identity representation."""
    resident = reference[2]["components"]["schemas"]["Resident"]["properties"]
    validator = pytest.importorskip("jsonschema").Draft202012Validator
    field = resident["resident"]["properties"]["externalIdentity"]
    assert validator(field).is_valid(None)
    assert validator(field).is_valid("opaque")
    assert validator(field).is_valid({"unknown": "shape"})


@pytest.mark.parametrize(
    ("name", "valid", "invalid"),
    [
        ("isEstimated", [True, False, None], [0, "true", {}, []]),
        ("emplacement", ["Kitchen", "", None], [1, False, {}, []]),
        ("valeurCoefficientee", [1, 1.5, "1,5", None], [False, {}, []]),
    ],
)
def test_consumption_field_types(reference, name, valid, invalid):
    """Validate documented types independently of the client's permissive fallback."""
    field = reference[2]["components"]["schemas"]["ConsumptionItem"]["properties"][name]
    validator = pytest.importorskip("jsonschema").Draft202012Validator(field)
    assert all(validator.is_valid(value) for value in valid)
    assert all(not validator.is_valid(value) for value in invalid)


def test_client_code_is_nullable_string(reference):
    """The resident customer code allows its documented nullable format."""
    field = reference[2]["components"]["schemas"]["Resident"]["properties"]["codeClient"]
    validator = pytest.importorskip("jsonschema").Draft202012Validator(field)
    assert validator.is_valid("reference")
    assert not validator.is_valid(42)
    assert validator.is_valid(None)


def test_resource_identifier_formats(reference):
    """UUID fields are distinguished from opaque PDS and internal HA IDs."""
    _, _, spec = reference
    schemas = spec["components"]["schemas"]
    resident = schemas["Resident"]["properties"]["resident"]["properties"]
    occupation = schemas["Resident"]["properties"]["occupations"]["items"]["properties"]
    dwelling = schemas["Dwelling"]["properties"]["local"]["properties"]
    pds = schemas["Pds"]["properties"]
    device = schemas["Device"]["properties"]

    assert "format" not in resident["id"]
    assert "format" not in occupation["residentId"]
    assert "format" not in occupation["logementId"]
    assert "format" not in dwelling["id"]
    assert "format" not in pds["code"]
    assert "format" not in device["id"]
    assert "format" not in pds["id"]
    assert "format" not in device["pdsId"]
    assert "format" not in spec["components"]["parameters"]["localId"]["schema"]
    assert "format" not in spec["components"]["parameters"]["pdsId"]["schema"]


def test_required_identity_and_address_contracts(reference):
    _, _, spec = reference
    schemas = spec["components"]["schemas"]
    resident = schemas["Resident"]
    dwelling = schemas["Dwelling"]
    required_fields = [
        (resident, "resident", "object"),
        (resident["properties"]["resident"], "id", "string"),
        (resident["properties"]["occupations"]["items"], "logementId", "string"),
        (dwelling, "local", "object"),
        (dwelling["properties"]["local"], "id", "string"),
        (dwelling["properties"]["local"], "adresse", "object"),
        (schemas["Pds"], "id", "string"),
        (schemas["Device"], "pdsId", "string"),
    ]
    for parent, key, expected_type in required_fields:
        assert key in parent["required"]
        field = parent["properties"][key]
        assert field["type"] == expected_type
        assert "nullable" not in field
        if expected_type == "string":
            assert field["minLength"] == 1
            assert field["pattern"] == r"\S"


def test_device_only_requires_valid_pds_identifier(reference):
    """Keep device metadata optional while requiring its PDS association."""
    schema = reference[2]["components"]["schemas"]["Device"]
    validator = pytest.importorskip("jsonschema").Draft202012Validator(schema)
    assert validator.is_valid({"pdsId": "pds-1"})
    assert validator.is_valid({"id": "device-1", "pdsId": "pds-1"})
    assert validator.is_valid(
        {"pdsId": "pds-1", "numeroSerie": "serial-1", "fc": None, "datePose": None}
    )
    assert not validator.is_valid({})
    assert not validator.is_valid({"pdsId": 123})
    assert not validator.is_valid({"pdsId": ""})


def test_evidenced_fields_are_documented_at_observed_paths(reference):
    """Keep the evidenced fields at their observed nested paths."""
    schemas = reference[2]["components"]["schemas"]
    resident = schemas["Resident"]["properties"]
    dwelling = schemas["Dwelling"]["properties"]
    for fields, nested, names in (
        (resident, "resident", ("civilite", "externalIdentity")),
        (dwelling, "local", (
            "referenceClient", "numeroLot", "isPatrimoineHarmonie",
            "identificationLocal",
        )),
    ):
        for name in names:
            assert name in fields[nested]["properties"]


@pytest.mark.parametrize("name", ["dateDebut", "dateFin", "codeSite"])
def test_occupation_fields_accept_strings_and_null(reference, name):
    """Keep occupation dates and site identifiers consistent with the responses."""
    occupation = reference[2]["components"]["schemas"]["Resident"]["properties"][
        "occupations"
    ]["items"]
    validator = pytest.importorskip("jsonschema").Draft202012Validator(occupation)
    for value in ("value", None):
        assert validator.is_valid({"logementId": "local", name: value})
    assert not validator.is_valid({"logementId": "local", name: 42})


def test_captured_uuid_v4_formats_are_distinct_from_pds_ids(reference):
    """Keep observed UUID and PDS identifier formats in data-format notes."""
    _, _, spec = reference
    api_dir = ROOT / "docs" / "api"
    formats = (api_dir / "data-formats.md").read_text(encoding="utf-8")
    schemas = spec["components"]["schemas"]

    assert "UUID v4 observed" in formats
    assert "Observed PDS identifiers are 40-character hexadecimal strings" in formats
    for schema, name in [
        ("Resident", "id"),
        ("Dwelling", "id"),
        ("Pds", "code"),
        ("Device", "id"),
    ]:
        field = schemas[schema]["properties"].get(name)
        if field is None and schema == "Resident":
            field = schemas[schema]["properties"]["resident"]["properties"][name]
        if field is None and schema == "Dwelling":
            field = schemas[schema]["properties"]["local"]["properties"][name]
        assert "observed" not in field["description"].lower()


def test_presentation_fields_allow_null(reference):
    _, _, spec = reference
    dwelling = spec["components"]["schemas"]["Dwelling"]["properties"]["local"]["properties"]
    fields = [dwelling[key] for key in ("batiment", "etage", "numeroPorte")]
    fields.extend(dwelling["adresse"]["properties"].values())

    assert all(field["type"] == ["string", "null"] for field in fields)


@pytest.mark.parametrize(
    ("schema_name", "valid", "invalid"),
    [
        ("Resident", {"resident": {"id": "resident-id"}},
         [{"resident": {}}, {"resident": {"id": None}},
          {"resident": {"id": "resident-id"}, "occupations": [{}]}]),
        ("Dwelling", {"local": {"id": "dwelling-id", "adresse": {}}},
         [{"local": {"adresse": {}}}, {"local": {"id": "dwelling-id"}},
          {"local": {"id": "dwelling-id", "adresse": None}}]),
        ("Pds", {"id": "ID-796"}, [{}, {"id": None}, {"id": "  "}, {"id": 123}]),
    ],
)
def test_schemas_reject_incomplete_business_identity(reference, schema_name, valid, invalid):
    Draft202012Validator = pytest.importorskip("jsonschema").Draft202012Validator
    schema = reference[2]["components"]["schemas"][schema_name]
    validator = Draft202012Validator(schema)
    assert validator.is_valid(valid)
    assert all(not validator.is_valid(value) for value in invalid)


def test_observed_nested_resident_and_dwelling_shapes(reference):
    """Keep the observed structures distinct and their fields optional."""
    _, _, spec = reference
    schemas = spec["components"]["schemas"]
    consent = schemas["Consent"]
    assert set(consent["type"]) == {"object", "null"}
    assert set(consent["properties"]["isValid"]["type"]) == {"boolean", "null"}
    assert set(consent["properties"]["lastUpdateConsentement"]["type"]) == {"string", "null"}
    assert not consent.get("required")
    resident = schemas["Resident"]["properties"]
    notification = resident["notifications"]["items"]
    assert set(notification["properties"]["configurationNotification"]["properties"][
        "notifMail"
    ]["type"]) == {"boolean", "null"}
    address = schemas["Dwelling"]["properties"]["local"]["properties"]["adresse"]
    for key in ("numeroRue", "complement", "codePostal", "ville", "pays"):
        assert address["properties"][key]["type"] == ["string", "null"]
    assert not address.get("required")
    local = schemas["Dwelling"]["properties"]["local"]
    for key in ("batiment", "etage", "numeroPorte"):
        assert local["properties"][key]["type"] == ["string", "null"]
        assert key not in local["required"]
    assert "format" not in consent["properties"]["lastUpdateConsentement"]


@pytest.mark.parametrize("key", ["batiment", "etage", "numeroPorte"])
def test_dwelling_location_schema_accepts_strings_and_null(reference, key):
    Draft202012Validator = pytest.importorskip("jsonschema").Draft202012Validator
    validator = Draft202012Validator(reference[2]["components"]["schemas"]["Dwelling"])
    local = {"id": "dwelling-id", "adresse": {}}
    for value in ("A1", "", None):
        assert validator.is_valid({"local": {**local, key: value}})
    for value in (1, True, [], {}):
        assert not validator.is_valid({"local": {**local, key: value}})


@pytest.mark.parametrize(
    ("group", "key"),
    [
        *[("location", key) for key in ("batiment", "etage", "numeroPorte")],
        *[("address", key) for key in ("numeroRue", "complement", "codePostal", "ville", "pays")],
        ("pds", "id"),
        ("device", "pdsId"),
        ("device", "numeroSerie"),
    ],
)
@pytest.mark.parametrize("value", ["REDACTED", "", "  ", None, 7, True, [], {}])
def test_observed_field_schema_and_parser_behavior(reference, group, key, value):
    from custom_components.ocea_smart_building.ocea import (
        OCEAApiError,
        OCEADwellingDetails,
        OCEAMeter,
        OCEAPds,
    )

    validator = pytest.importorskip("jsonschema").Draft202012Validator
    schemas = reference[2]["components"]["schemas"]
    local = schemas["Dwelling"]["properties"]["local"]["properties"]
    fields = {
        "location": local,
        "address": local["adresse"]["properties"],
        "pds": schemas["Pds"]["properties"],
        "device": schemas["Device"]["properties"],
    }
    valid_schema = validator(fields[group][key]).is_valid(value)
    try:
        if group == "location":
            OCEADwellingDetails.from_api({"local": {"id": "local", "adresse": {}, key: value}})
        elif group == "address":
            OCEADwellingDetails.from_api({
                "local": {"id": "local", "adresse": {key: value}}
            })
        elif group == "pds":
            OCEAPds.from_api({"id": "PDS_LIST_REDACTED", "code": "code", key: value})
        else:
            pds_id = (
                value if key == "pdsId" and isinstance(value, str) and value.strip()
                else "PDS_DEVICE_REDACTED"
            )
            OCEAMeter.from_api(
                {"id": "PDS_DEVICE_REDACTED", "code": pds_id},
                {"id": "device", "pdsId": "PDS_DEVICE_REDACTED", "datePose": "2024-01-01", key: value},
            )
    except OCEAApiError:
        valid_python = False
    else:
        valid_python = True
    if group in ("location", "address") and value is not None and not isinstance(value, str):
        assert valid_python and not valid_schema
    else:
        assert valid_python == valid_schema


def test_missing_or_unclassified_coverage_is_rejected(reference):
    """Coverage must point to a known supported operation."""
    inventory, coverage, spec = deepcopy(reference)
    coverage["operations"][0]["id"] = "nonexistent"
    with pytest.raises(AssertionError):
        validate_inventory(inventory, coverage, spec)


def test_duplicate_yaml_keys_are_rejected():
    """A duplicate path or operation cannot be hidden by YAML parsing."""
    with pytest.raises(ValueError, match="Duplicate YAML key"):
        yaml.load("key: first\nkey: second\n", Loader=UniqueKeyLoader)


def test_fixture_schema_matches_request_or_response(reference):
    """The right schema must be selected for each direction."""
    _, _, spec = reference
    operation = spec["paths"]["/api/v1/local/appareils"]["post"]
    request = {
        "kind": "request",
        "schema": "#/components/schemas/DevicesRequest",
    }
    response = {
        "kind": "response",
        "status": "200",
        "schema": "#/components/schemas/DeviceList",
    }
    assert fixture_schema_ref(operation, request, spec) == request["schema"]
    assert fixture_schema_ref(operation, response, spec) == response["schema"]
    response["schema"] = request["schema"]
    with pytest.raises(ValueError, match="does not match"):
        fixture_schema_ref(operation, response, spec)
