"""Offline consistency checks for the OCEA API reference."""

from __future__ import annotations

import ast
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
    entry["evidence"].append("observed")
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
    assert schemas["Alert"]["properties"]["niveau"]["enum"] == [
        "Zero", "Un", "Deux", "Trois", "NonDetermine",
    ]
    assert set(schemas["Alert"]["properties"]["typeAlerte"]["enum"]) == {
        "Fuite", "Declipsage", "Depassement", "Residuel", "Autre",
    }
    assert set(schemas["ConsumptionItem"]["properties"]["type"]["enum"]) == {
        "ConsommationResponse", "ConsommationEauResponse",
        "ConsommationRfcResponse", None,
    }
    site_type = spec["paths"]["/api/v1/site/{codeSite}"]["get"]["responses"]["200"][
        "content"
    ]["application/json"]["schema"]["properties"]["type"]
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
        ("components", "schemas", "Alert", "properties", "niveau"),
        ("components", "schemas", "Alert", "properties", "typeAlerte"),
        ("paths", "/api/v1/site/{codeSite}", "get", "responses", "200", "content",
         "application/json", "schema", "properties", "type"),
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


def test_device_lookup_responses_use_shared_device_schema(reference):
    """Document fields the portal reads from both device lookup operations."""
    _, _, spec = reference
    expected_ref = "#/components/schemas/DeviceList"
    for path, method in (
        ("/api/v1/local/{localId}/appareils", "get"),
        ("/api/v1/local/appareils", "post"),
    ):
        response = spec["paths"][path][method]["responses"]["200"]
        actual_ref = response["content"]["application/json"]["schema"]["$ref"]
        assert actual_ref == expected_ref

    assert set(spec["components"]["schemas"]["Device"]["properties"]) == {
        "id", "pdsId", "numeroSerie", "fc", "datePose",
    }


def test_partial_response_types_preserve_client_variants(reference):
    """Document accepted types without making optional fields mandatory."""
    _, _, spec = reference
    schemas = spec["components"]["schemas"]
    expected = {
        "Pds": {
            "id": {"string"},
            "fce": {"number", "null"},
        },
        "Device": {
            "pdsId": {"string"},
            "datePose": {"string", "null"},
        },
        "ConsumptionItem": {
            "date": {"string", "null"},
            "valeur": {"number", "string", "null"},
            "consentement": {"boolean", "null"},
            "fuiteEstimee": {"number", "string", "null"},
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
    assert "format" not in schemas["ConsumptionItem"]["properties"]["date"]
    assert "type" not in schemas["ConsumptionItem"]["properties"]["isEstimated"]
    assert schemas["Resident"]["properties"]["consentement"]["$ref"].endswith("/Consent")
    assert schemas["Dwelling"]["properties"]["consentement"]["$ref"].endswith("/Consent")
    assert set(schemas["Consent"]["type"]) == {"object", "null"}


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
        ("Device", {"pdsId": "ID-796"},
         [{}, {"pdsId": None}, {"pdsId": ""}, {"pdsId": 123}]),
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
            OCEAPds.from_api({"id": "PDS_LIST_REDACTED", key: value})
        else:
            pds_id = (
                value if key == "pdsId" and isinstance(value, str) and value.strip()
                else "PDS_DEVICE_REDACTED"
            )
            OCEAMeter.from_api(
                {"id": pds_id},
                {"pdsId": "PDS_DEVICE_REDACTED", key: value},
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
