"""Tests for typed OCEA meter models."""

from __future__ import annotations

import inspect
from dataclasses import fields
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from homeassistant.helpers.device_registry import DeviceEntryType

from custom_components.ocea_smart_building.coordinator import OCEAMeterReading
from custom_components.ocea_smart_building.entity import (
    meter_entity_unique_id,
    pds_device_info,
    physical_device_info,
)
from custom_components.ocea_smart_building.ocea import (
    OCEAApiError,
    OCEADevice,
    OCEAMeter,
    OCEAPds,
    OCEAResidentIdentityError,
)
from custom_components.ocea_smart_building.ocea.models import (
    OccupationStatus,
    OCEAAddress,
    OCEAConsumptionSeries,
    OCEADashboardData,
    OCEADeviceData,
    OCEADwelling,
    OCEADwellingDetails,
    OCEADwellingFluids,
    OCEADwellingReference,
    OCEAOccupation,
    OCEAPdsData,
    OCEAResident,
    OCEARfcConsumptionData,
    OCEAWaterConsumptionData,
    is_generic_consumption,
    is_rfc_consumption,
    is_water_consumption,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("12,340", Decimal("12.340")),
        (0.25, Decimal("0.25")),
        (5, Decimal(5)),
        (None, None),
        (True, None),
        ("not-a-number", None),
        ("Infinity", None),
        ("NaN", None),
    ],
)
def test_consumption_values_are_finite_decimals(raw, expected) -> None:
    """Convert supported JSON numbers without inventing missing values."""
    data = OCEAConsumptionSeries.from_api({"consommations": [{"valeur": raw}]})
    assert data.items[0].value == expected
    assert data.raw["consommations"] == [{"valeur": raw}]
    assert OCEADashboardData.from_api({"valeur": raw}).value == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2026-01-02", date(2026, 1, 2)),
        ("2026-01-02T03:04:05", datetime(2026, 1, 2, 3, 4, 5, tzinfo=ZoneInfo("Europe/Paris"))),
        ("2026-07-02T03:04:05", datetime(2026, 7, 2, 3, 4, 5, tzinfo=ZoneInfo("Europe/Paris"))),
        ("2026-01-02T03:04:05Z", datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)),
        ("2026-01-02T03:04:05+02:00",
         datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone(timedelta(hours=2)))),
        ("2026-03-29T02:30:00", None),
        ("2026-10-25T02:30:00", None),
        ("2026-03-29T01:59:59", datetime(2026, 3, 29, 1, 59, 59, tzinfo=ZoneInfo("Europe/Paris"))),
        ("2026-03-29T03:00:00", datetime(2026, 3, 29, 3, tzinfo=ZoneInfo("Europe/Paris"))),
        ("2026-10-25T02:30:00+02:00", datetime(2026, 10, 25, 2, 30, tzinfo=timezone(timedelta(hours=2)))),
        ("2026-10-25T02:30:00+01:00", datetime(2026, 10, 25, 2, 30, tzinfo=timezone(timedelta(hours=1)))),
        ("2024-02-29", date(2024, 2, 29)),
        ("2025-02-29", None),
        ("2024-12-31T23:59:59Z", datetime(2024, 12, 31, 23, 59, 59, tzinfo=timezone.utc)),
        ("invalid", None),
        (None, None),
        (False, None),
    ],
)
def test_consumption_dates_preserve_day_or_instant(raw, expected) -> None:
    """Preserve explicit offsets and reject ambiguous or nonexistent Paris times."""
    data = OCEAConsumptionSeries.from_api({"consommations": [{"date": raw, "valeur": 1}]})
    assert data.items[0].date == expected
    assert type(data.items[0].date) is type(expected)
    if isinstance(expected, datetime) and isinstance(data.items[0].date, datetime):
        assert data.items[0].date.utcoffset() == expected.utcoffset()


def test_optional_consumption_numbers_are_typed_and_invalid_values_are_reported(caplog) -> None:
    """Keep corrected values precise and do not expose invalid metadata in logs."""
    data = {"consommations": [
        {"type": "ConsommationRfcResponse", "valeur": 1, "valeurCoefficientee": "1,50"},
        {"type": "ConsommationEauResponse", "valeur": 2, "fuiteEstimee": "private-value"},
    ]}
    series = OCEAConsumptionSeries.from_api(data)
    corrected, water = series.items
    assert isinstance(corrected, OCEARfcConsumptionData)
    assert corrected.corrected_value == Decimal("1.50")
    assert isinstance(water, OCEAWaterConsumptionData)
    assert water.estimated_leak is None
    assert "Invalid optional consumption value" in caplog.text
    assert "private-value" not in caplog.text


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        ({"type": "ConsommationResponse", "isEstimated": True}, (True, False, False)),
        ({"type": "ConsommationEauResponse", "fuiteEstimee": None}, (False, True, False)),
        (
            {"type": "ConsommationRfcResponse", "valeurCoefficientee": "1,5",
             "emplacement": "synthetic"},
            (False, False, True),
        ),
        ({"type": "ConsommationRfcResponse", "valeurCoefficientee": None}, (False, False, True)),
        ({"type": "ConsommationRfcResponse", "valeurCoefficientee": True}, (False, False, False)),
        ({"type": "ConsommationRfcResponse", "emplacement": 42}, (False, False, False)),
        ({"type": "ConsommationEauResponse", "isEstimated": "unknown"}, (False, False, False)),
        ({"type": "FutureResponse"}, (False, False, False)),
        ({}, (False, False, False)),
        ({"type": None}, (False, False, False)),
    ],
)
def test_consumption_variant_guards(item, expected) -> None:
    """Only refine a variant when its discriminator and typed fields are valid."""
    assert (
        is_generic_consumption(item),
        is_water_consumption(item),
        is_rfc_consumption(item),
    ) == expected


def test_pds_model_maps_ocea_response() -> None:
    """Test PDS fields are normalized from the OCEA response."""
    pds = OCEAPds.from_api(
        {
            "id": "pds-cold-1",
            "code": "pds-cold-1",
            "fluide": "EauFroide",
            "emplacement": "Cuisine",
            "typeReleve": "Tele",
            "fce": 1.0,
        }
    )

    assert pds == OCEAPds(
        id="pds-cold-1",
        code="pds-cold-1",
        fluid="EauFroide",
        location="Cuisine",
        reading_type="Tele",
        fce=1.0,
    )


def test_meter_model_links_pds_and_device() -> None:
    """Test a PDS is enriched with its OCEA device metadata."""
    meter = OCEAMeter.from_api(
        {
            "id": "pds-cold-1",
            "code": "pds-cold-1",
            "fluide": "EauFroide",
        },
        {
            "id": "device-cold-1",
            "pdsId": "pds-cold-1",
            "numeroSerie": "SERIAL-1",
            "datePose": "2023-07-07T00:00:00Z",
            "fc": 1.25,
        },
    )

    assert meter.pds.id == "pds-cold-1"
    assert meter.device is not None
    assert meter.device.serial_number == "SERIAL-1"
    assert meter.device.installation_date == "2023-07-07T00:00:00Z"
    assert meter.device.correction_factor == 1.25
    assert pds_device_info(meter.pds)["translation_placeholders"] == {
        "pds_id": "pds-cold-1"
    }


def test_device_info_signatures_use_domain_objects() -> None:
    """Device descriptors accept only their corresponding domain objects."""
    assert list(inspect.signature(physical_device_info).parameters) == ["device"]
    assert list(inspect.signature(pds_device_info).parameters) == ["pds"]


def test_device_info_distinguishes_pds_and_physical_device() -> None:
    """PDS devices use OCEA branding while physical devices omit unknown vendors."""
    meter = OCEAMeter.from_api(
        {
            "id": "pds-cold-1",
            "code": "pds-cold-1",
            "fluide": "EauFroide",
        },
        {
            "id": "device-cold-1",
            "pdsId": "pds-cold-1",
            "numeroSerie": "SERIAL-1",
        },
    )

    pds_info = pds_device_info(meter.pds)
    assert meter.device is not None
    physical_info = physical_device_info(meter.device)

    assert pds_info["identifiers"] == {("ocea_smart_building", "pds_pds-cold-1")}
    assert pds_info["manufacturer"] == "OCEA Smart Building"
    assert pds_info["entry_type"] is DeviceEntryType.SERVICE
    assert {"model", "sw_version", "hw_version"}.isdisjoint(pds_info)
    assert "serial_number" not in pds_info
    assert "via_device" not in pds_info
    assert physical_info["identifiers"] == {
        ("ocea_smart_building", "device_device-cold-1")
    }
    assert {"manufacturer", "model", "sw_version", "hw_version"}.isdisjoint(
        physical_info
    )
    assert physical_info["serial_number"] == "SERIAL-1"


def test_device_models_do_not_speculate_about_hardware_metadata() -> None:
    """Do not model hardware metadata absent from the OCEA API contract."""
    unsupported = {"manufacturer", "model", "sw_version", "hw_version"}
    for model in (OCEADevice, OCEADeviceData):
        assert unsupported.isdisjoint(field.name for field in fields(model))


def test_physical_properties_belong_only_to_device() -> None:
    """Keep physical properties out of the PDS and its association."""
    physical_fields = {"serial_number", "installation_date", "correction_factor"}
    assert {field.name for field in fields(OCEADevice)} == physical_fields | {"id"}
    assert "pds_code" in {field.name for field in fields(OCEADeviceData)}
    for model in (OCEAPds, OCEAMeter):
        assert physical_fields.isdisjoint(field.name for field in fields(model))
    assert {field.name for field in fields(OCEAMeter)} == {"pds", "device"}
    assert not hasattr(OCEADevice, "pds_code")
    assert not hasattr(OCEADevice, "pds_id")
    assert not hasattr(OCEADevice, "identifier")
    assert not hasattr(OCEAMeter, "pds_id")
    assert not hasattr(OCEAMeter, "identifier")


def test_meter_association_uses_pds_id_for_entity_identity() -> None:
    """Keep the PDS ID distinct from the code used to match the device."""
    pds = OCEAPds(id="pds-id", code="pds-code", fluid="EauFroide")
    device = OCEADevice(id="device-id", installation_date=None)
    meter = OCEAMeter(pds=pds, device=device)

    assert meter.pds is pds
    assert meter.device is device
    assert meter_entity_unique_id("local-id", meter, "consumption") == (
        "ocea_smart_building_local-id_pds-id_consumption"
    )
    with pytest.raises(OCEAApiError, match="PDS code does not match"):
        OCEAMeter.from_api(
            {"id": "pds-id", "code": "pds-code"},
            {"id": "other", "pdsId": "other-code"},
        )


def test_physical_device_does_not_require_a_pds_association() -> None:
    """Physical metadata is independent of the API's association information."""
    device = OCEADevice.from_api({
        "id": "device", "numeroSerie": "SERIAL", "datePose": "2023-01-01",
        "fc": 1.25,
    })

    assert device == OCEADevice(
        id="device", serial_number="SERIAL", installation_date="2023-01-01",
        correction_factor=1.25,
    )


def test_meter_display_name_falls_back_to_pds_id() -> None:
    """Test meter naming remains useful without a serial number."""
    meter = OCEAMeter.from_api(
        {"id": "pds-cold-1", "code": "pds-cold-1", "fluide": "EauFroide"},
        None,
    )

    assert pds_device_info(meter.pds)["translation_placeholders"] == {
        "pds_id": "pds-cold-1"
    }


def test_meter_reading_can_be_unavailable() -> None:
    """Test an unavailable reading still identifies its meter."""
    meter = OCEAMeter.from_api(
        {"id": "pds-cold-1", "code": "pds-cold-1", "fluide": "EauFroide"},
        None,
    )

    reading = OCEAMeterReading(meter=meter, value=None, latest_date=None)

    assert reading.meter is meter
    assert reading.value is None
    assert reading.latest_date is None


def test_meter_keeps_ocea_device_factor() -> None:
    """Test the device correction factor is retained when provided."""
    meter = OCEAMeter.from_api(
        {"id": "pds-cold-1", "code": "pds-cold-1", "fluide": "EauFroide"},
        {"id": "device-cold-1", "pdsId": "pds-cold-1", "fc": 1.25},
    )

    assert meter.device is not None
    assert meter.device.correction_factor == 1.25


def test_meter_reading_keeps_consumption_metadata() -> None:
    """Test consumption metadata is represented by the typed reading."""
    meter = OCEAMeter.from_api(
        {"id": "pds-cold-1", "code": "pds-cold-1", "fluide": "EauFroide"},
        None,
    )

    reading = OCEAMeterReading(
        meter=meter,
        value=Decimal("0.321"),
        latest_date=date(2026, 9, 15),
        unit="m3",
        estimated_leak=Decimal(0),
        consent=True,
        response_type="ConsommationEauResponse",
    )

    assert reading.unit == "m3"
    assert reading.estimated_leak == 0.0
    assert reading.consent is True
    assert reading.response_type == "ConsommationEauResponse"


@pytest.mark.parametrize(
    ("field", "value"),
    [("numeroSerie", 3), ("datePose", False), ("fc", "invalid")],
)
def test_invalid_device_fields_are_explicit_errors(field: str, value: object) -> None:
    """Reject invalid response types without including field values in errors."""
    with pytest.raises(OCEAApiError, match="Invalid"):
        OCEAMeter.from_api(
            {"id": "pds-1", "code": "pds-1"},
            {"id": "device-1", "pdsId": "pds-1", field: value},
        )


def test_invalid_pds_factor_is_an_explicit_error() -> None:
    with pytest.raises(OCEAApiError, match="Invalid meter field: fce"):
        OCEAPds.from_api({"id": "pds-1", "code": "pds-1", "fce": True})


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [
        ("2025-01-01T00:00:00Z", None, OccupationStatus.CURRENT),
        ("2027-01-01T01:00:00+01:00", None, OccupationStatus.FUTURE),
        ("2024-01-01T00:00:00Z", "2025-01-01T00:00:00Z", OccupationStatus.ENDED),
        ("2024-01-01T00:00:00Z", "2027-01-01T00:00:00Z", OccupationStatus.CURRENT),
        ("2026-01-01T00:00:00Z", None, OccupationStatus.UNKNOWN),
        ("2024-01-01T00:00:00Z", "2026-01-01T00:00:00Z", OccupationStatus.UNKNOWN),
        ("2027-01-01T00:00:00Z", "2025-01-01T00:00:00Z", OccupationStatus.UNKNOWN),
        ("2024-01-01", None, OccupationStatus.UNKNOWN),
        ("not-a-date", None, OccupationStatus.UNKNOWN),
        ("2024-01-01T00:00:00Z", "bad", OccupationStatus.UNKNOWN),
        (None, None, OccupationStatus.UNKNOWN),
    ],
)
def test_occupation_status(start: object, end: object, expected: OccupationStatus) -> None:
    occupation = OCEAOccupation.from_api({"dateDebut": start, "dateFin": end})
    assert occupation.status(datetime(2026, 1, 1, tzinfo=timezone.utc)) == expected


def test_occupation_preserves_offset_and_compares_instants() -> None:
    """Keep the original calendar day while comparing aware instants."""
    occupation = OCEAOccupation.from_api({
        "dateDebut": "2026-01-01T00:00:00+01:00",
        "dateFin": "2026-01-02T00:00:00+01:00",
    })
    assert occupation.start is not None
    assert occupation.start.date() == date(2026, 1, 1)
    assert occupation.start.utcoffset() == timedelta(hours=1)
    assert occupation.status(datetime(2025, 12, 31, 22, 59, tzinfo=timezone.utc)) is (
        OccupationStatus.FUTURE
    )
    assert occupation.status(datetime(2025, 12, 31, 23, tzinfo=timezone.utc)) is (
        OccupationStatus.UNKNOWN
    )
    assert occupation.status(datetime(2026, 1, 1, 0, tzinfo=timezone.utc)) is (
        OccupationStatus.CURRENT
    )
    assert occupation.status(datetime(2026, 1, 1, 23, 1, tzinfo=timezone.utc)) is (
        OccupationStatus.ENDED
    )


def test_occupation_missing_end_is_unknown() -> None:
    occupation = OCEAOccupation.from_api({"dateDebut": "2024-01-01T00:00:00Z"})
    assert occupation.status(datetime(2026, 1, 1, tzinfo=timezone.utc)) is OccupationStatus.UNKNOWN


def test_used_resource_uuid_v4_values_are_preserved() -> None:
    resident_id = "7bb10000-0000-4000-8000-000000000001"
    dwelling_id = "b6c10000-0000-4000-8000-000000000002"

    resident = OCEAResident.from_api({
        "resident": {"id": resident_id, "prenom": "Synthetic"},
        "occupations": [{
            "residentId": resident_id,
            "logementId": dwelling_id,
            "dateDebut": "2024-01-01T00:00:00Z",
        }],
    })
    pds = OCEAPds.from_api({
        "id": "ID-796",
        "code": "ID-796",
        "fluide": "EauFroide",
    })

    assert resident.id == resident_id
    assert resident.dwellings[0].id == dwelling_id
    assert pds.id == "ID-796"


@pytest.mark.parametrize(
    "identifier",
    [
        "11111111-1111-1111-8111-111111111111",
        "77777777-7777-7777-8777-777777777777",
        "44444444-4444-4444-8444-444444444444",
        "opaque-id",
    ],
)
def test_technical_resource_identifiers_preserve_non_v4_and_opaque_values(
    identifier: str,
) -> None:
    """PDS identifiers remain opaque strings when matching device responses."""
    meter = OCEAMeter.from_api(
        {"id": identifier, "code": identifier},
        {"id": f"device-{identifier}", "pdsId": identifier},
    )
    assert meter.pds.id == identifier


def test_unused_resource_identifiers_do_not_reject_usable_data() -> None:
    """Unconsumed metadata cannot invalidate otherwise usable dates or addresses."""
    occupation = OCEAOccupation.from_api({
        "residentId": [], "dateDebut": "2024-01-01T00:00:00Z", "dateFin": None,
    })
    assert occupation.status(datetime(2026, 1, 1, tzinfo=timezone.utc)) is OccupationStatus.CURRENT
    details = OCEADwellingDetails.from_api({"local": {"id": "local", "adresse": {"ville": "Example"}}})
    assert details.address == OCEAAddress(city="Example")


@pytest.mark.parametrize(
    ("identifier", "expected"),
    [
        ("11111111-1111-1111-8111-111111111111", "11111111-1111-1111-8111-111111111111"),
        ("77777777-7777-7777-8777-777777777777", "77777777-7777-7777-8777-777777777777"),
        ("opaque-id", "opaque-id"),
        ("  opaque-id  ", "opaque-id"),
        ("  AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA  ",
         "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA"),
        ("AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA", "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA"),
        ("AAAAAAAAAAAA4AAA8AAAAAAAAAAAAAAA", "AAAAAAAAAAAA4AAA8AAAAAAAAAAAAAAA"),
    ],
)
def test_resident_identity_accepts_nonempty_identifiers(identifier: str, expected: str) -> None:
    """Keep nonempty identifiers without interpreting their format."""
    resident = OCEAResident.from_api({"resident": {"id": identifier}})
    assert resident.id == expected


@pytest.mark.parametrize("resident", [{}, {"id": None}])
def test_missing_or_null_resident_identity_cannot_identify_account(
    resident: dict[str, object],
) -> None:
    with pytest.raises(OCEAResidentIdentityError):
        OCEAResident.from_api({"resident": resident})


@pytest.mark.parametrize("value", [None, "", "   ", 42, True, []])
def test_required_identifiers_are_rejected(value: object) -> None:
    """Missing or invalid identity values cannot reach entity construction."""
    with pytest.raises(OCEAResidentIdentityError):
        OCEAResident.from_api({"resident": {"id": value}})
    with pytest.raises(OCEAResidentIdentityError):
        OCEAResident(name="", dwellings=(), id=value)  # type: ignore[arg-type]
    resident = OCEAResident.from_api({
        "resident": {"id": "resident"}, "occupations": [{"logementId": value}]
    })
    assert resident.dwellings == ()
    with pytest.raises(OCEAApiError):
        OCEADwellingDetails.from_api({"local": {"id": value, "adresse": {}}})
    with pytest.raises(OCEAApiError):
        OCEAPdsData.from_api({"id": value})
    with pytest.raises(OCEAApiError):
        OCEADeviceData.from_api({"pdsId": value})
    with pytest.raises(OCEAApiError):
        OCEAPds.from_api({"id": value, "code": "code"})


def test_absent_required_identifiers_and_direct_entity_models_fail() -> None:
    with pytest.raises(OCEAResidentIdentityError):
        OCEAResident.from_api({})
    resident = OCEAResident.from_api(
        {"resident": {"id": "resident"}, "occupations": [{}]}
    )
    assert resident.dwellings == ()
    with pytest.raises(OCEAApiError):
        OCEADwellingDetails.from_api({"local": {"adresse": {}}})
    with pytest.raises(OCEAApiError):
        OCEAPds.from_api({})
    with pytest.raises(OCEAApiError):
        OCEADwellingReference(id="", occupations=())
    with pytest.raises(OCEAApiError):
        OCEAPds(id="", code="", fluid="EauFroide")


def test_non_uuid_business_identifiers_are_accepted() -> None:
    resident = OCEAResident.from_api({
        "resident": {"id": "resident-opaque"},
        "occupations": [{"logementId": "dwelling-opaque"}],
    })
    details = OCEADwellingDetails.from_api({
        "local": {"id": "dwelling-opaque", "adresse": {}}
    })
    pds = OCEAPdsData.from_api({"id": "ID-796", "code": "ID-796"})
    device = OCEADeviceData.from_api({"id": "device", "pdsId": "ID-796"})
    assert resident.id == "resident-opaque"
    assert resident.dwellings[0].id == details.id == "dwelling-opaque"
    assert pds.as_meter(device).pds.id == "ID-796"
    assert device.pds_code == "ID-796"


def test_business_identifiers_are_trimmed_consistently() -> None:
    resident = OCEAResident.from_api({
        "resident": {"id": " Resident-X "},
        "occupations": [{"logementId": " OCEADwelling-X "}],
    })
    details = OCEADwellingDetails.from_api({
        "local": {"id": " OCEADwelling-X ", "adresse": {}}
    })
    pds = OCEAPdsData.from_api({"id": " PDS-X ", "code": " PDS-X "})
    device = OCEADeviceData.from_api({"id": "device", "pdsId": " PDS-X "})
    assert resident.id == "Resident-X"
    assert resident.dwellings[0].id == details.id == "OCEADwelling-X"
    assert pds.as_meter(device).pds.id == "PDS-X"


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        (OCEAAddress(), ""),
        (OCEAAddress(city="  Paris  "), "Paris"),
        (OCEAAddress(postal_code=" 75000 ", city=" Paris "), "75000 Paris"),
        (
            OCEAAddress(
                street_number=" 12  rue Exemple ", complement=" Bâtiment A ",
                postal_code="75000", city="Paris", country="France",
            ),
            "12 rue Exemple, Bâtiment A, 75000 Paris, France",
        ),
        (OCEAAddress(street_number=" ", complement="", country=" France "), "France"),
    ],
)
def test_address_display_name(address: OCEAAddress, expected: str) -> None:
    assert address.display_name == expected


def test_dwelling_merges_reference_and_details() -> None:
    occupation = OCEAOccupation.from_api({"dateDebut": "2020-01-01T00:00:00Z", "dateFin": None})
    details = OCEADwellingDetails.from_api({
        "local": {
            "id": "local",
            "adresse": {"numeroRue": "12 rue Exemple", "ville": "Paris"},
            "batiment": "B",
            "etage": "02",
            "numeroPorte": "A1",
        }
    })
    dwelling = OCEADwelling.from_sources(
        OCEADwellingReference("local", (occupation,)), details,
    )
    assert dwelling == OCEADwelling(
        "local", OCEAAddress(street_number="12 rue Exemple", city="Paris"), (occupation,),
        building="B", floor="02", door_number="A1",
    )


@pytest.mark.parametrize("key", ["batiment", "etage", "numeroPorte"])
@pytest.mark.parametrize("value", [None, 1, True, [], {}])
def test_dwelling_location_ignores_invalid_optional_values(key: str, value: object) -> None:
    details = OCEADwellingDetails.from_api({
        "local": {"id": "local", "adresse": {}, key: value}
    })
    assert (details.building, details.floor, details.door_number) == (None, None, None)


def test_dwelling_location_preserves_empty_and_missing_values() -> None:
    reference = OCEADwellingReference("local", ())
    details = OCEADwellingDetails.from_api({
        "local": {"id": "local", "adresse": {}, "batiment": ""}
    })
    dwelling = OCEADwelling.from_sources(reference, details)
    assert (dwelling.building, dwelling.floor, dwelling.door_number) == ("", None, None)


def test_dwelling_rejects_mismatch_and_invalid_values() -> None:
    with pytest.raises(OCEAApiError):
        OCEADwelling.from_sources(
            OCEADwellingReference("a", ()), OCEADwellingDetails("b", OCEAAddress())
        )
    with pytest.raises(OCEAApiError):
        OCEADwelling(" ", OCEAAddress(), ())
    with pytest.raises(OCEAApiError):
        OCEADwelling("local", None, ())  # type: ignore[arg-type]


@pytest.mark.parametrize("local_id", ["", "  ", None, 12])
def test_dwelling_requires_a_valid_identifier(local_id: object) -> None:
    with pytest.raises(OCEAApiError):
        OCEADwelling(local_id, OCEAAddress(), ())  # type: ignore[arg-type]


def test_dwelling_accepts_any_nonempty_identifier_format() -> None:
    assert OCEADwelling(" not-a-uuid ", OCEAAddress(), ()).id == "not-a-uuid"


def test_dwellings_with_same_address_stay_distinct_in_local_id_map() -> None:
    address = OCEAAddress(street_number="12 rue Exemple", postal_code="75000", city="Paris")
    first, second = OCEADwelling("first", address, ()), OCEADwelling("second", address, ())
    known = {dwelling.id: dwelling for dwelling in (first, second)}

    assert first.address.display_name == second.address.display_name == "12 rue Exemple, 75000 Paris"
    assert known["second"] is second
    assert len(known) == 2


@pytest.mark.parametrize("device", [{}, {"pdsId": None}, {"pdsId": "other"}])
def test_meter_rejects_missing_or_mismatched_device_pds(device: dict) -> None:
    with pytest.raises(OCEAApiError, match="PDS"):
        OCEAMeter.from_api({"id": "ID-796", "code": "ID-796"}, device)


def test_resident_deduplicates_and_does_not_infer_conflicting_statuses() -> None:
    resident = OCEAResident.from_api({
        "resident": {"id": "resident", "prenom": "Synthetic"},
        "occupations": [
            {"logementId": "one", "dateDebut": "2024-01-01T00:00:00Z", "dateFin": None},
            {"logementId": "one", "dateDebut": "2027-01-01T00:00:00Z", "dateFin": None},
        ],
    })
    assert len(resident.dwellings) == 1
    assert resident.dwellings[0].status(datetime(2026, 1, 1, tzinfo=timezone.utc)) is OccupationStatus.UNKNOWN


@pytest.mark.parametrize(
    "data",
    [
        {"resident": []},
        {"resident": {"prenom": 12}},
        {"occupations": {}},
    ],
)
def test_invalid_resident_fields_raise(data: dict[str, object]) -> None:
    with pytest.raises(OCEAApiError):
        OCEAResident.from_api({"resident": {"id": "resident"}, **data})


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"local": {"id": "local", "adresse": {}}}, OCEAAddress()),
        (
            {"local": {"id": "local", "adresse": {
                "numeroRue": "7",
                "complement": " Unit A ",
                "ville": "Example",
                "codePostal": "12345",
                "pays": "Country",
            }}},
            OCEAAddress(
                street_number="7",
                complement=" Unit A ",
                postal_code="12345",
                city="Example",
                country="Country",
            ),
        ),
    ],
)
def test_dwelling_address(data: dict[str, object], expected: OCEAAddress) -> None:
    assert OCEADwellingDetails.from_api(data) == OCEADwellingDetails(
        id="local", address=expected
    )


@pytest.mark.parametrize("key", ["numeroRue", "complement", "codePostal", "ville", "pays"])
@pytest.mark.parametrize("value", [None, 7, True, [], {}])
def test_dwelling_address_ignores_invalid_optional_fields(key: str, value: object) -> None:
    details = OCEADwellingDetails.from_api({
        "local": {"id": "local", "adresse": {key: value}}
    })
    assert details.address == OCEAAddress()


def test_invalid_pds_and_device_metadata_is_rejected() -> None:
    with pytest.raises(OCEAApiError, match="PDS code"):
        OCEAPds.from_api({"id": "ID-796", "fluide": "EauFroide", "code": 123})
    with pytest.raises(OCEAApiError, match="device identifier"):
        OCEADeviceData.from_api({"id": [], "pdsId": "ID-796"})
    with pytest.raises(OCEAApiError, match="PDS code"):
        OCEAMeter.from_api(
            {"id": "ID-796", "fluide": "EauFroide", "code": {}},
            {"id": "device", "pdsId": "ID-796"},
        )


def test_partial_invalid_occupations_are_rejected_individually(
    caplog: pytest.LogCaptureFixture,
) -> None:
    resident = OCEAResident.from_api({
        "resident": {"id": "resident"},
        "occupations": [
            None,
            {"logementId": ""},
            {"logementId": None},
            {
                "logementId": "local",
                "dateDebut": "2024-01-01T00:00:00Z",
                "dateFin": None,
            },
        ],
    })
    assert [dwelling.id for dwelling in resident.dwellings] == ["local"]
    assert "Ignoring invalid OCEA occupation" in caplog.text


@pytest.mark.parametrize(
    "data", [
        {}, {"local": {}}, {"local": {"id": "local", "adresse": None}},
        {"local": {"id": "local", "adresse": []}},
    ]
)
def test_invalid_dwelling_details_raise(data: dict[str, object]) -> None:
    with pytest.raises(OCEAApiError):
        OCEADwellingDetails.from_api(data)


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"fluidesRestitues": []}, ()),
        (
            {"local": None, "fluidesRestitues": [
                {"fluide": "EauFroide"}, {"fluide": "Cetc"}, {"fluide": "Other"}
            ]},
            ("EauFroide", "Cetc", "Other"),
        ),
    ],
)
def test_dwelling_fluids(data: dict[str, object], expected: tuple[str, ...]) -> None:
    """Map all advertised fluids independently of the address."""
    assert OCEADwellingFluids.from_api(data).fluids == expected


@pytest.mark.parametrize(
    "data",
    [{}, {"fluidesRestitues": None}, {"fluidesRestitues": [None]},
     {"fluidesRestitues": [{}]}, {"fluidesRestitues": [{"fluide": None}]}],
)
def test_invalid_dwelling_fluids_raise(data: dict[str, object]) -> None:
    """Reject malformed discovery data instead of treating it as an empty list."""
    with pytest.raises(OCEAApiError, match="Invalid dwelling fluid"):
        OCEADwellingFluids.from_api(data)
