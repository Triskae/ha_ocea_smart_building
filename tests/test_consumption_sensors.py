"""Tests for OCEA consumption sensors."""

from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.typing import UNDEFINED
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ocea_smart_building.const import CONF_LOCAL_ID, DOMAIN
from custom_components.ocea_smart_building.coordinator import (
    OCEAData,
    OCEADataUpdateCoordinator,
    OCEADwellingRuntime,
    OCEAMeterReading,
    _as_update_error,
    _build_meter_data,
    _current_month_payload,
)
from custom_components.ocea_smart_building.device.coordinator import DeviceCoordinator
from custom_components.ocea_smart_building.ocea import (
    OCEAAddress,
    OCEAApiClient,
    OCEAApiError,
    OCEAAuthError,
    OCEADataError,
    OCEADwelling,
    OCEAMeter,
)
from custom_components.ocea_smart_building.ocea.client import (
    OCEADeviceList,
    OCEAPdsList,
)
from custom_components.ocea_smart_building.ocea.models import (
    OCEAConsumptionSeries,
    OCEADashboardData,
    OCEADeviceData,
    OCEAPdsData,
)
from custom_components.ocea_smart_building.sensor import (
    SENSOR_TYPES,
    OCEAMeterSensor,
)
from tests.dwelling_helpers import dwelling_details, dwelling_model


def _coordinator(hass: HomeAssistant, client: Mock) -> OCEADataUpdateCoordinator:
    """Create a coordinator bound to an actual config entry."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local-123"})
    entry.add_to_hass(hass)
    dwelling = dwelling_model("local-123")
    device_coordinator = DeviceCoordinator(hass, client, entry, dwelling)
    coordinator = OCEADataUpdateCoordinator(
        hass,
        client,
        entry,
        dwelling,
        device_coordinator,
    )
    original_setup = coordinator._async_setup

    async def test_async_setup() -> None:
        await device_coordinator._async_setup()
        device_coordinator._publish_device_data()
        await original_setup()

    coordinator._async_setup = test_async_setup

    original_async_update_data = coordinator._async_update_data

    async def test_async_update_data() -> OCEAData:
        await device_coordinator._async_update_data()
        device_coordinator._publish_device_data()
        return await original_async_update_data()

    coordinator._async_update_data = test_async_update_data

    original_async_refresh = coordinator.async_refresh

    async def test_async_refresh(*args, **kwargs) -> None:
        await device_coordinator.async_refresh(*args, **kwargs)
        await original_async_refresh(*args, **kwargs)

    coordinator.async_refresh = test_async_refresh
    assert coordinator.config_entry is entry
    return coordinator


def test_leak_sensor_description_is_water_measurement() -> None:
    """Test estimated leaks use the standard water measurement contract."""
    leak = next(description for description in SENSOR_TYPES if description.key == "fuite")

    assert leak.translation_key == "fuite"
    assert leak.native_unit_of_measurement == UnitOfVolume.CUBIC_METERS
    assert leak.device_class is SensorDeviceClass.WATER
    assert leak.state_class is SensorStateClass.MEASUREMENT


def test_meter_data_builder_aggregates_one_meter_response() -> None:
    """Test meter response parsing is isolated from coordinator I/O."""
    meter = OCEAMeter.from_api(
        {"id": "pds-cold-1", "code": "pds-cold-1", "fluide": "EauFroide"},
        {"id": "device", "pdsId": "pds-cold-1", "datePose": "2024-01-01", "numeroSerie": "SERIAL-1"},
    )

    assert _build_meter_data(
        meter,
        OCEAConsumptionSeries.from_api({
            "consommations": [
                {"date": "2026-09-01", "valeur": "0,321"},
                {"date": "2026-09-15", "valeur": 0.654},
            ]
        }),
    ).value == Decimal("0.975")
    assert _build_meter_data(
        meter,
        OCEAConsumptionSeries.from_api(
            {"consommations": [{"date": "2026-09-15", "valeur": 0.654}]}
        ),
    ).latest_date == date(2026, 9, 15)


def test_current_month_payload_uses_requested_calendar_date() -> None:
    """Test the API payload represents the OCEA calendar month."""
    assert _current_month_payload(datetime(2026, 9, 16, tzinfo=timezone.utc)) == {
        "debut": "2026-09-01T00:00:00.000Z",
        "fin": "2026-09-16T23:59:59.999Z",
        "granularity": "Day",
    }


@pytest.mark.parametrize(
    ("now", "start", "end"),
    [
        (datetime(2023, 12, 31, 23, tzinfo=timezone.utc), "2024-01-01", "2024-01-01"),
        (datetime(2024, 2, 29, 22, tzinfo=timezone.utc), "2024-02-01", "2024-02-29"),
        (datetime(2024, 2, 29, 23, tzinfo=timezone.utc), "2024-03-01", "2024-03-01"),
        (datetime(2024, 3, 30, 23, tzinfo=timezone.utc), "2024-03-01", "2024-03-31"),
        (datetime(2024, 10, 26, 22, tzinfo=timezone.utc), "2024-10-01", "2024-10-27"),
    ],
)
def test_current_month_payload_at_paris_calendar_boundaries(
    now: datetime, start: str, end: str
) -> None:
    """The request follows Paris dates regardless of the UTC calendar day."""
    assert _current_month_payload(now) == {
        "debut": f"{start}T00:00:00.000Z",
        "fin": f"{end}T23:59:59.999Z",
        "granularity": "Day",
    }


@pytest.mark.parametrize("error", [TimeoutError("secret-url"), RuntimeError("secret-url")])
def test_coordinator_error_does_not_expose_exception_details(error: Exception) -> None:
    """Network and unexpected exception details may contain credentials."""
    assert "secret-url" not in str(_as_update_error(error))


async def test_coordinator_uses_ocea_timezone(
    hass: HomeAssistant,
) -> None:
    """Test current-month boundaries follow OCEA's Paris calendar."""
    client = AsyncMock(spec=OCEAApiClient)
    client.get_dwelling_details.side_effect = dwelling_details
    client.get_consumptions.return_value = []
    client.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "pds-cold-1", "code": "pds-cold-1", "fluide": "EauFroide"}),
    ]
    client.get_appareils.return_value = []
    client.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({"consommations": []})
    coordinator = _coordinator(hass, client)

    with patch(
        "custom_components.ocea_smart_building.coordinator.dt_util.now",
        return_value=datetime(2026, 9, 30, 18, tzinfo=ZoneInfo("America/Los_Angeles")),
    ):
        await coordinator._async_setup()
        await coordinator._async_update_data()

    client.get_pds.assert_awaited_once_with("local-123")
    client.get_consumptions.assert_awaited_once_with("local-123")
    assert client.get_pds_consumption.call_args.args[:2] == ("local-123", "pds-cold-1")
    payload = client.get_pds_consumption.call_args.args[2]
    assert payload["debut"] == "2026-10-01T00:00:00.000Z"
    assert payload["fin"] == "2026-10-01T23:59:59.999Z"


async def test_coordinator_uses_injected_local_id(hass: HomeAssistant) -> None:
    """Use the explicitly configured dwelling instead of reading it from the entry."""
    client = AsyncMock(spec=OCEAApiClient)
    client.get_dwelling_details.side_effect = dwelling_details
    client.get_consumptions.return_value = []
    client.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "pds-cold-1", "code": "pds-cold-1", "fluide": "EauFroide"}),
    ]
    client.get_appareils.return_value = []
    client.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({
        "consommations": []
    })
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "entry-local"})
    entry.add_to_hass(hass)
    dwelling = dwelling_model("injected-local")
    device_coordinator = DeviceCoordinator(hass, client, entry, dwelling)
    coordinator = OCEADataUpdateCoordinator(
        hass, client, entry, dwelling, device_coordinator
    )

    await device_coordinator._async_setup()
    device_coordinator._publish_device_data()
    await coordinator._async_setup()
    await coordinator._async_update_data()

    assert coordinator.local_id == "injected-local"
    client.get_pds.assert_awaited_once_with("injected-local")
    client.get_consumptions.assert_awaited_once_with("injected-local")
    assert client.get_pds_consumption.call_args.args[:2] == (
        "injected-local",
        "pds-cold-1",
    )


async def test_coordinator_normalizes_cetc_consumption(hass: HomeAssistant) -> None:
    """Test the Cetc API code is normalized for the heating sensor."""
    client = AsyncMock(spec=OCEAApiClient)
    client.get_dwelling_details.side_effect = dwelling_details
    client.get_consumptions.return_value = [
        OCEADashboardData.from_api({"fluide": "EauFroide", "valeur": "12,34"}),
        OCEADashboardData.from_api({"fluide": "EauChaude", "valeur": "5,67"}),
        OCEADashboardData.from_api({"fluide": "Cetc", "valeur": "89,01"}),
    ]
    client.get_pds.return_value = []
    client.get_appareils.return_value = []
    coordinator = _coordinator(hass, client)

    await coordinator._async_setup()
    data = await coordinator._async_update_data()

    assert data.totals == {
        "eau_froide": Decimal("12.34"),
        "eau_chaude": Decimal("5.67"),
        "cetc": Decimal("89.01"),
    }
    assert data.meters == {}


def test_unsupported_fluid_does_not_match_cetc(caplog: pytest.LogCaptureFixture) -> None:
    """Only the confirmed API spelling maps to the existing CETC sensor key."""
    data = [
        OCEADashboardData.from_api({"fluide": "CETC", "valeur": "99"}),
        OCEADashboardData.from_api({"fluide": "Cetc", "valeur": "1,5"}),
        OCEADashboardData.from_api({"fluide": "EauFroide", "valeur": "private-value"}),
    ]
    with caplog.at_level(logging.WARNING):
        totals = OCEADataUpdateCoordinator._aggregate_totals(data)
    assert totals == {"cetc": Decimal("1.5")}
    assert "Ignoring unsupported dashboard fluid" in caplog.text
    assert "Ignoring invalid dashboard consumption value" in caplog.text
    assert "private-value" not in caplog.text


async def test_coordinator_keeps_consumption_separate_per_pds(
    hass: HomeAssistant,
) -> None:
    """Test two points of the same fluid produce independent meter data."""
    client = AsyncMock(spec=OCEAApiClient)
    client.get_dwelling_details.side_effect = dwelling_details
    client.get_consumptions.return_value = [
        OCEADashboardData.from_api({"fluide": "EauFroide", "valeur": "1,14"}),
    ]
    client.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "pds-cold-1", "code": "pds-cold-1", "fluide": "EauFroide", "emplacement": "Cuisine"}),
        OCEAPdsData.from_api({"id": "pds-cold-2", "code": "pds-cold-2", "fluide": "EauFroide", "emplacement": "Salle de bain"}),
    ]
    client.get_appareils.return_value = [
        OCEADeviceData.from_api({"id": "device-cold-1", "pdsId": "pds-cold-1", "datePose": "2024-01-01", "numeroSerie": "SERIAL-1"}),
        OCEADeviceData.from_api({"id": "device-cold-2", "pdsId": "pds-cold-2", "datePose": "2024-01-01", "numeroSerie": "SERIAL-2"}),
    ]
    client.get_pds_consumption.side_effect = [
        OCEAConsumptionSeries.from_api({"unite": "m3", "consommations": [{"date": "2026-09-15", "valeur": 0.321}]}),
        OCEAConsumptionSeries.from_api({"unite": "m3", "consommations": [{"date": "2026-09-15", "valeur": 0.654}]}),
    ]
    coordinator = _coordinator(hass, client)

    await coordinator._async_setup()
    data = await coordinator._async_update_data()

    assert data.totals["eau_froide"] == Decimal("1.14")
    assert data.meters["pds-cold-1"].meter.pds.location == "Cuisine"
    assert data.meters["pds-cold-1"].meter.device is not None
    assert data.meters["pds-cold-1"].meter.device.serial_number == "SERIAL-1"
    assert data.meters["pds-cold-1"].value == Decimal("0.321")
    assert data.meters["pds-cold-2"].meter.pds.location == "Salle de bain"
    assert data.meters["pds-cold-2"].meter.device is not None
    assert data.meters["pds-cold-2"].meter.device.serial_number == "SERIAL-2"
    assert data.meters["pds-cold-2"].value == Decimal("0.654")


async def test_coordinator_ignores_metadata_for_unsupported_points(
    hass: HomeAssistant,
) -> None:
    """Unselected PDS and devices do not fail validation of supported meters."""
    client = AsyncMock(spec=OCEAApiClient)
    client.get_dwelling_details.side_effect = dwelling_details
    client.get_consumptions.return_value = []
    client.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "water", "code": "water", "fluide": "EauFroide"}),
        OCEAPdsData.from_api({"id": "other", "code": "other", "fluide": "Inconnu", "fce": "unused"}),
    ]
    client.get_appareils.return_value = [
        OCEADeviceData.from_api({"id": "other-device", "pdsId": "other", "datePose": "2024-01-01"}),
    ]
    client.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({})
    coordinator = _coordinator(hass, client)

    await coordinator._async_setup()
    data = await coordinator._async_update_data()

    assert set(data.meters) == {"water"}
    client.get_appareils.assert_awaited_once_with("local-123")


async def test_discovery_isolates_invalid_pds_and_device_metadata(
    hass: HomeAssistant,
) -> None:
    client = AsyncMock(spec=OCEAApiClient)
    client.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "pds-a", "code": "pds-a", "fluide": "EauFroide", "fce": "invalid"}),
        OCEAPdsData.from_api({"id": "pds-b", "code": "pds-b", "fluide": "EauFroide"}),
        OCEAPdsData.from_api({"id": "pds-c", "code": "pds-c", "fluide": "EauFroide"}),
    ]
    client.get_appareils.return_value = [
        OCEADeviceData.from_api({"id": "device-b", "pdsId": "pds-b", "datePose": "2024-01-01", "numeroSerie": 42}),
        OCEADeviceData.from_api({"id": "device-c", "pdsId": "pds-c", "datePose": "2024-01-01", "numeroSerie": "REDACTED"}),
    ]
    meters = await _coordinator(hass, client).device_coordinator._discover_meters()
    assert set(meters) == {"pds-b", "pds-c"}
    assert meters["pds-b"].device is None
    assert meters["pds-c"].device is not None
    assert meters["pds-c"].device.serial_number == "REDACTED"


async def test_discovery_preserves_pds_without_device_and_rejects_orphans(
    hass: HomeAssistant,
) -> None:
    client = AsyncMock(spec=OCEAApiClient)
    client.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "pds-a", "code": "pds-a", "fluide": "EauFroide"}),
        OCEAPdsData.from_api({"id": "pds-b", "code": "pds-b", "fluide": "EauFroide"}),
    ]
    client.get_appareils.return_value = [
        OCEADeviceData.from_api({"id": "device-a", "pdsId": "pds-a", "datePose": "2024-01-01"}),
        OCEADeviceData.from_api({"id": "device-orphan", "pdsId": "not-discovered", "datePose": "2024-01-01"}),
    ]

    meters = await _coordinator(hass, client).device_coordinator._discover_meters()

    assert set(meters) == {"pds-a", "pds-b"}
    assert meters["pds-a"].device is not None
    assert meters["pds-a"].device.id == "device-a"
    assert meters["pds-b"].device is None


async def test_discovery_rejects_duplicate_pds_and_device_associations(
    hass: HomeAssistant,
) -> None:
    client = AsyncMock(spec=OCEAApiClient)
    client.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "pds-a", "code": "pds-a", "fluide": "EauFroide"}),
        OCEAPdsData.from_api({"id": "pds-a", "code": "pds-a", "fluide": "EauFroide"}),
        OCEAPdsData.from_api({"id": "pds-b", "code": "pds-b", "fluide": "EauFroide"}),
    ]
    client.get_appareils.return_value = [
        OCEADeviceData.from_api({"id": "device-a", "pdsId": "pds-a", "datePose": "2024-01-01"}),
        OCEADeviceData.from_api({"id": "device-a", "pdsId": "pds-b", "datePose": "2024-01-01"}),
        OCEADeviceData.from_api({"id": "device-b", "pdsId": "pds-b", "datePose": "2024-01-01"}),
    ]

    meters = await _coordinator(hass, client).device_coordinator._discover_meters()

    assert set(meters) == {"pds-a", "pds-b"}
    assert meters["pds-a"].device is None
    assert meters["pds-b"].device is None


@pytest.mark.parametrize(
    "extra_date",
    ["2024-06-01T23:59:59+01:00", "2026-01-01"],
)
async def test_discovery_selects_latest_unambiguous_calendar_day(
    hass: HomeAssistant, extra_date: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Match the GET code and reject ties or installations in the future."""
    client = AsyncMock(spec=OCEAApiClient)
    client.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "pds-id", "code": "code-distinct", "fluide": "EauFroide"})
    ]
    client.get_appareils.return_value = [
        OCEADeviceData.from_api({"id": "new", "pdsId": "code-distinct", "datePose": "2024-06-01T00:00:00Z"}),
        OCEADeviceData.from_api({"id": "old", "pdsId": "code-distinct", "datePose": "2023-01-01"}),
        OCEADeviceData.from_api({"id": "extra", "pdsId": "code-distinct", "datePose": extra_date}),
    ]
    with patch(
        "custom_components.ocea_smart_building.coordinator.dt_util.now",
        return_value=datetime(2025, 1, 1, tzinfo=timezone.utc),
    ):
        meters = await _coordinator(hass, client).device_coordinator._discover_meters()
    meter = meters["pds-id"]
    assert meter.pds.code == "code-distinct"
    assert meter.device is None
    assert "ambiguous" in caplog.text


@pytest.mark.parametrize("previously_known", [False, True])
@pytest.mark.parametrize("has_current_candidate", [False, True])
async def test_future_device_preserves_affected_pds_but_updates_other_pds(
    hass: HomeAssistant, previously_known: bool, has_current_candidate: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A future device never selects or clears a PDS, even with other candidates."""
    client = AsyncMock(spec=OCEAApiClient)
    client.get_pds.return_value = [
        OCEAPdsData.from_api({"id": code, "code": code, "fluide": "EauFroide"})
        for code in ("a", "b")
    ]
    old = OCEADeviceData.from_api({
        "id": "old-a", "pdsId": "a", "datePose": "2023-01-01",
        "numeroSerie": "SERIAL", "fc": 1.25,
    })
    client.get_appareils.return_value = [old] if previously_known else []
    coordinator = _coordinator(hass, client)
    with patch(
        "custom_components.ocea_smart_building.coordinator.dt_util.now",
        return_value=datetime(2025, 1, 1, tzinfo=timezone.utc),
    ):
        await coordinator.device_coordinator._discover_meters()
        client.get_appareils.return_value = [
            OCEADeviceData.from_api({"id": "future", "pdsId": "a", "datePose": "2026-01-01"}),
            OCEADeviceData.from_api({"id": "new-b", "pdsId": "b", "datePose": "2024-01-01"}),
        ]
        if has_current_candidate:
            client.get_appareils.return_value.append(
                OCEADeviceData.from_api({"id": "new-a", "pdsId": "a", "datePose": "2024-01-01"})
            )
        await coordinator.device_coordinator._refresh_devices()
    meter_a = coordinator.device_coordinator.meters["a"]
    assert (meter_a.device.id if meter_a.device else None) == ("old-a" if previously_known else None)
    if previously_known:
        assert meter_a.device is not None
        assert meter_a.device.serial_number == "SERIAL"
        assert meter_a.device.installation_date == "2023-01-01"
        assert meter_a.device.correction_factor == 1.25
    assert coordinator.device_coordinator.meters["b"].device.id == "new-b"
    assert coordinator.device_coordinator.uncertain_device_pds_ids == {"a"}
    assert "future installation date; retaining the last known association" in caplog.text


async def test_device_refresh_retains_last_association_on_temporary_failure(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture,
) -> None:
    """An unavailable device endpoint does not prevent consumption polling."""
    client = AsyncMock(spec=OCEAApiClient)
    client.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "pds-id", "code": "code", "fluide": "EauFroide"})
    ]
    device = OCEADeviceData.from_api({"id": "device", "pdsId": "code", "datePose": "2024-01-01"})
    client.get_appareils.side_effect = [[device], OCEAApiError("unavailable", status=503)]
    client.get_consumptions.return_value = []
    client.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({})
    coordinator = _coordinator(hass, client)
    await coordinator._async_setup()
    await coordinator._async_update_data()
    data = await coordinator._async_update_data()
    assert data.meters["pds-id"].meter.device is not None
    assert data.meters["pds-id"].meter.device.id == "device"
    assert client.get_pds_consumption.await_count == 2
    assert "retaining the last known associations" in caplog.text


@pytest.mark.parametrize("second_date", [None, "2024-01-01"])
async def test_unknown_installation_dates_do_not_replace_known_device(
    hass: HomeAssistant, second_date: str | None, caplog: pytest.LogCaptureFixture,
) -> None:
    """An undated device is usable alone, but not comparable to another."""
    client = AsyncMock(spec=OCEAApiClient)
    client.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "pds", "code": "code", "fluide": "EauFroide"})
    ]
    first = OCEADeviceData.from_api({
        "id": "first", "pdsId": "code", "numeroSerie": "SERIAL", "fc": 1.25
    })
    second = OCEADeviceData.from_api({"id": "second", "pdsId": "code", "datePose": second_date})
    client.get_appareils.return_value = [first, second]
    coordinator = _coordinator(hass, client)
    await coordinator.device_coordinator._discover_meters()
    assert coordinator.device_coordinator.meters["pds"].device is None
    client.get_appareils.return_value = [first]
    await coordinator.device_coordinator._refresh_devices()
    assert coordinator.device_coordinator.meters["pds"].device.id == "first"

    client.get_appareils.return_value = [first, second]
    await coordinator.device_coordinator._refresh_devices()
    retained = coordinator.device_coordinator.meters["pds"].device
    assert retained is not None
    assert retained.id == "first"
    assert retained.serial_number == "SERIAL"
    assert retained.installation_date is None
    assert retained.correction_factor == 1.25
    assert coordinator.device_coordinator.uncertain_device_pds_ids == {"pds"}
    assert "ambiguous or incomplete" in caplog.text


async def test_incomplete_device_response_protects_only_affected_pds(
    hass: HomeAssistant,
) -> None:
    """Rejected items cannot cause a replacement for their PDS."""
    client = AsyncMock(spec=OCEAApiClient)
    client.get_pds.return_value = [
        OCEAPdsData.from_api({"id": name, "code": name, "fluide": "EauFroide"})
        for name in ("a", "b")
    ]
    old = OCEADeviceData.from_api({"id": "old", "pdsId": "a"})
    client.get_appareils.return_value = [old]
    coordinator = _coordinator(hass, client)
    await coordinator.device_coordinator._discover_meters()
    response = OCEADeviceList()
    response.extend([
        OCEADeviceData.from_api({"id": "replacement", "pdsId": "a"}),
        OCEADeviceData.from_api({"id": "independent", "pdsId": "b"}),
    ])
    response.record_invalid({"pdsId": "a"})
    client.get_appareils.return_value = response
    await coordinator.device_coordinator._refresh_devices()
    assert coordinator.device_coordinator.meters["a"].device.id == "old"
    assert coordinator.device_coordinator.meters["b"].device.id == "independent"
    assert coordinator.device_coordinator.uncertain_device_pds_ids == {"a"}

    response.record_invalid(None)
    await coordinator.device_coordinator._refresh_devices()
    assert coordinator.device_coordinator.uncertain_device_pds_ids == {"a", "b"}


@pytest.mark.parametrize("same_as_previous", [False, True])
async def test_rejected_device_id_protects_all_affected_associations(
    hass: HomeAssistant, same_as_previous: bool,
) -> None:
    """An invalid device ID cannot be assigned to a different PDS by guessing."""
    client = AsyncMock(spec=OCEAApiClient)
    client.get_pds.return_value = [
        OCEAPdsData.from_api({"id": code, "code": code, "fluide": "EauFroide"})
        for code in ("a", "b", "c")
    ]
    client.get_appareils.return_value = [
        OCEADeviceData.from_api({"id": "previous-b", "pdsId": "b"}),
    ]
    coordinator = _coordinator(hass, client)
    await coordinator.device_coordinator._discover_meters()
    response = OCEADeviceList()
    response.extend([
        OCEADeviceData.from_api({"id": "candidate-b", "pdsId": "b"}),
        OCEADeviceData.from_api({"id": "candidate-c", "pdsId": "c"}),
    ])
    response.record_invalid({
        "id": "previous-b" if same_as_previous else "candidate-b",
        "pdsId": "a",
        "datePose": "invalid",
    })
    client.get_appareils.return_value = response
    await coordinator.device_coordinator._refresh_devices()
    assert coordinator.device_coordinator.meters["b"].device.id == "previous-b"
    assert coordinator.device_coordinator.meters["c"].device.id == "candidate-c"
    assert coordinator.device_coordinator.uncertain_device_pds_ids == {"a", "b"}


async def test_duplicate_pds_code_is_uncertain_even_with_empty_device_list(
    hass: HomeAssistant,
) -> None:
    """An empty device list cannot resolve conflicting PDS codes."""
    client = AsyncMock(spec=OCEAApiClient)
    client.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "a", "code": "shared", "fluide": "EauFroide"}),
        OCEAPdsData.from_api({"id": "b", "code": "shared", "fluide": "EauFroide"}),
        OCEAPdsData.from_api({"id": "c", "code": "independent", "fluide": "EauFroide"}),
    ]
    client.get_appareils.return_value = []
    coordinator = _coordinator(hass, client)
    await coordinator.device_coordinator._discover_meters()
    assert coordinator.device_coordinator.uncertain_device_pds_ids == {"a", "b"}


async def test_conflicting_pds_codes_do_not_attach_devices(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture,
) -> None:
    """Unsupported PDS and contradictory duplicate IDs still prevent guessing."""
    client = AsyncMock(spec=OCEAApiClient)
    client.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "a", "code": "shared", "fluide": "EauFroide"}),
        OCEAPdsData.from_api({"id": "b", "code": "shared", "fluide": "Unsupported"}),
        OCEAPdsData.from_api({"id": "c", "code": "code-c", "fluide": "EauFroide"}),
        OCEAPdsData.from_api({"id": "c", "code": "other-code", "fluide": "EauFroide"}),
        OCEAPdsData.from_api({"id": "d", "code": "code-d", "fluide": "EauFroide"}),
    ]
    client.get_appareils.return_value = [
        OCEADeviceData.from_api({"id": "a", "pdsId": "shared", "datePose": "2024-01-01"}),
        OCEADeviceData.from_api({"id": "c", "pdsId": "code-c", "datePose": "2024-01-01"}),
        OCEADeviceData.from_api({"id": "d", "pdsId": "code-d", "datePose": "2024-01-01"}),
    ]
    meters = await _coordinator(hass, client).device_coordinator._discover_meters()
    assert set(meters) == {"a", "d"}
    assert meters["a"].device is None
    assert meters["d"].device is not None
    assert "ambiguous" in caplog.text
    assert "conflicting OCEA PDS metadata" in caplog.text


def test_partial_series_never_reports_stale_latest_metadata() -> None:
    meter = OCEAMeter.from_api({"id": "pds", "code": "pds", "fluide": "EauFroide"}, None)
    series = OCEAConsumptionSeries.from_api({
        "unite": "m3",
        "consommations": [
            {"date": "2024-01-03", "valeur": 0.2, "fuiteEstimee": 0.1},
            {"date": "2024-01-04", "valeur": 0.3, "consentement": "invalid"},
        ],
    })
    reading = _build_meter_data(meter, series)
    assert reading.value == Decimal("0.2")
    assert reading.latest_date is None
    assert reading.estimated_leak is None
    assert reading.daily_consumptions is None


def test_meter_data_builder_keeps_latest_leak_estimate() -> None:
    """Test the latest leak estimate is retained from the daily response."""
    meter = OCEAMeter.from_api(
        {"id": "pds-cold-1", "code": "pds-cold-1", "fluide": "EauFroide"},
        None,
    )

    reading = _build_meter_data(
        meter,
        OCEAConsumptionSeries.from_api({
            "unite": "m3",
            "consommations": [
                {
                    "date": "2026-09-01",
                    "valeur": 0.1,
                    "fuiteEstimee": 0.0,
                    "consentement": True,
                    "type": "ConsommationEauResponse",
                },
                {
                    "date": "2026-09-15",
                    "valeur": 0.2,
                    "fuiteEstimee": 0.015,
                    "consentement": True,
                    "type": "ConsommationEauResponse",
                },
            ],
        }),
    )

    assert reading.value == Decimal("0.3")
    assert reading.estimated_leak == Decimal("0.015")
    assert reading.unit == "m3"
    assert reading.latest_date == date(2026, 9, 15)


def test_meter_data_builder_normalizes_string_leak_estimate() -> None:
    """Test string estimates and comma decimals are exposed as numbers."""
    meter = OCEAMeter.from_api(
        {"id": "pds-cold-1", "code": "pds-cold-1", "fluide": "EauFroide"},
        None,
    )

    reading = _build_meter_data(
        meter,
        OCEAConsumptionSeries.from_api({
            "consommations": [
                {
                    "date": "2026-09-15",
                    "valeur": "0,321",
                    "fuiteEstimee": "0,015",
                    "type": "ConsommationEauResponse",
                }
            ],
        }),
    )

    assert reading.value == Decimal("0.321")
    assert reading.estimated_leak == Decimal("0.015")


@pytest.mark.parametrize("kind", [None, "FutureResponse", "ConsommationEauResponse"])
def test_meter_data_builder_preserves_leaks_for_unclassified_items(kind: str | None) -> None:
    """A missing or new discriminator does not discard an existing leak estimate."""
    meter = OCEAMeter.from_api({"id": "pds-1", "code": "pds-1", "fluide": "EauFroide"}, None)
    response = {
        "consommations": [
            {"type": kind, "date": "2026-09-15", "valeur": 1, "fuiteEstimee": 0.2}
        ]
    }

    assert _build_meter_data(meter, OCEAConsumptionSeries.from_api(response)).estimated_leak == Decimal("0.2")


def test_invalid_readings_produce_a_warned_partial_total(caplog: pytest.LogCaptureFixture) -> None:
    """Ignore invalid readings without exposing their values or treating them as zero."""
    meter = OCEAMeter.from_api({"id": "pds-private", "code": "pds-private", "fluide": "EauFroide"}, None)
    response = OCEAConsumptionSeries.from_api({"consommations": [
        {"date": "2026-09-01", "valeur": "0,1"},
        {"date": "2026-09-02", "valeur": "private-value"},
        {"date": "private-date", "valeur": 10},
        {"date": "2026-09-03", "valeur": "0,2", "fuiteEstimee": "0,1"},
    ]})
    with caplog.at_level(logging.WARNING):
        reading = _build_meter_data(meter, response)
    assert reading.value == Decimal("0.3")
    assert reading.latest_date is None
    assert reading.estimated_leak is None
    assert "total may be incomplete" in caplog.text
    assert "private" not in caplog.text


@pytest.mark.parametrize(
    ("invalid_date", "expected_leak"),
    [("2026-09-01", Decimal("0.1")), ("2026-09-03", None)],
)
def test_invalid_reading_cannot_cause_stale_leak_metadata(
    invalid_date: str, expected_leak: Decimal | None, caplog: pytest.LogCaptureFixture
) -> None:
    """Keep valid latest metadata only when the invalid reading is known to be older."""
    meter = OCEAMeter.from_api({"id": "pds", "code": "pds", "fluide": "EauFroide"}, None)
    response = OCEAConsumptionSeries.from_api({"consommations": [
        {"date": "2026-09-02", "valeur": 1, "fuiteEstimee": "0,1"},
        {"date": invalid_date, "valeur": "invalid", "fuiteEstimee": "0"},
    ]})
    with caplog.at_level(logging.WARNING):
        reading = _build_meter_data(meter, response)
    assert reading.value == Decimal(1)
    assert reading.estimated_leak == expected_leak
    assert "total may be incomplete" in caplog.text
    if expected_leak is None:
        assert "metadata is unavailable" in caplog.text


def test_all_invalid_readings_are_unavailable(caplog: pytest.LogCaptureFixture) -> None:
    """An entirely invalid series cannot become a zero consumption."""
    meter = OCEAMeter.from_api({"id": "pds", "code": "pds", "fluide": "EauFroide"}, None)
    response = OCEAConsumptionSeries.from_api({"consommations": [{"valeur": 5}]})
    with caplog.at_level(logging.WARNING):
        reading = _build_meter_data(meter, response)
    assert reading.value is None
    assert reading.latest_date is None
    assert "total may be incomplete" in caplog.text
    assert _build_meter_data(meter, OCEAConsumptionSeries.from_api({})).value == Decimal(0)


def test_latest_instant_respects_explicit_offsets() -> None:
    """Compare actual instants rather than the lexical order of timestamps."""
    meter = OCEAMeter.from_api({"id": "pds", "code": "pds", "fluide": "EauFroide"}, None)
    response = OCEAConsumptionSeries.from_api({"consommations": [
        {"date": "2026-09-10T12:00:00+02:00", "valeur": 1, "fuiteEstimee": "0,1"},
        {"date": "2026-09-10T10:30:00Z", "valeur": 2, "fuiteEstimee": "0,2"},
    ]})
    reading = _build_meter_data(meter, response)
    assert reading.latest_date == datetime(2026, 9, 10, 10, 30, tzinfo=timezone.utc)
    assert reading.estimated_leak == Decimal("0.2")


def test_latest_instant_orders_both_folds_of_autumn_clock_change() -> None:
    """The second 02:15 occurs after the first 02:45 in Paris."""
    meter = OCEAMeter.from_api({"id": "pds", "code": "pds", "fluide": "EauFroide"}, None)
    response = OCEAConsumptionSeries.from_api({"consommations": [
        {"date": "2024-10-27T02:15:00+01:00", "valeur": 1, "fuiteEstimee": "0,2"},
        {"date": "2024-10-27T02:45:00+02:00", "valeur": 2, "fuiteEstimee": "0,1"},
    ]})
    reading = _build_meter_data(meter, response)
    assert reading.latest_date == datetime(
        2024, 10, 27, 1, 15, tzinfo=timezone.utc
    )
    assert reading.estimated_leak == Decimal("0.2")


def test_mixed_day_and_instant_metadata_is_not_guessed(caplog: pytest.LogCaptureFixture) -> None:
    """An unspecific date and a timestamp on the same day have no definite ordering."""
    meter = OCEAMeter.from_api({"id": "pds", "code": "pds", "fluide": "EauFroide"}, None)
    response = OCEAConsumptionSeries.from_api({"consommations": [
        {"date": "2026-09-10", "valeur": 1, "fuiteEstimee": 0.1},
        {"date": "2026-09-10T12:00:00", "valeur": 2, "fuiteEstimee": 0.2},
    ]})
    with caplog.at_level(logging.WARNING):
        reading = _build_meter_data(meter, response)
    assert reading.value == Decimal(3)
    assert reading.latest_date == date(2026, 9, 10)
    assert reading.estimated_leak is None
    assert "metadata is unavailable" in caplog.text


def test_sensor_values_remain_floats() -> None:
    """Keep Home Assistant's existing externally exposed numeric values."""
    coordinator = Mock()
    meter = OCEAMeter.from_api({"id": "pds", "code": "pds", "fluide": "EauFroide"}, None)
    coordinator.data = OCEAData(
        totals={"cetc": Decimal("1.25")},
        meters={"pds": OCEAMeterReading(
            meter=meter, value=Decimal("0.321"), latest_date=date(2026, 9, 15),
            estimated_leak=Decimal("0.015"),
        )},
    )
    description = next(description for description in SENSOR_TYPES if description.key == "fuite")
    sensor = OCEAMeterSensor(coordinator, description, "local", meter)
    assert sensor.native_value == 0.015
    assert isinstance(sensor.native_value, float)


async def test_coordinator_isolates_malformed_meter_response(
    hass: HomeAssistant,
) -> None:
    """Test malformed meter data does not discard other meter readings or totals."""
    client = AsyncMock(spec=OCEAApiClient)
    client.get_dwelling_details.side_effect = dwelling_details
    client.get_consumptions.return_value = [
        OCEADashboardData.from_api({"fluide": "EauFroide", "valeur": "1,14"}),
    ]
    client.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "pds-cold-1", "code": "pds-cold-1", "fluide": "EauFroide"}),
        OCEAPdsData.from_api({"id": "pds-cold-2", "code": "pds-cold-2", "fluide": "EauFroide"}),
    ]
    client.get_appareils.return_value = []
    client.get_pds_consumption.side_effect = [
        OCEAConsumptionSeries.from_api({"consommations": [{"date": "2026-09-15", "valeur": 0.321}]}),
        OCEAConsumptionSeries.from_api({"consommations": [{"date": "2026-09-15", "valeur": "invalid"}]}),
    ]
    coordinator = _coordinator(hass, client)

    await coordinator._async_setup()
    data = await coordinator._async_update_data()

    assert data.totals["eau_froide"] == Decimal("1.14")
    assert data.meters["pds-cold-1"].value == Decimal("0.321")
    assert data.meters["pds-cold-2"].value is None


async def test_coordinator_refreshes_meter_discovery_once_per_poll(
    hass: HomeAssistant,
) -> None:
    """Setup discovery is reused for the first update, then refreshed per poll."""
    client = AsyncMock(spec=OCEAApiClient)
    client.get_dwelling_details.side_effect = dwelling_details
    client.get_consumptions.return_value = []
    client.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "pds-cold-1", "code": "pds-cold-1", "fluide": "EauFroide"}),
    ]
    client.get_appareils.return_value = [
        OCEADeviceData.from_api({"id": "device", "pdsId": "pds-cold-1", "datePose": "2024-01-01", "numeroSerie": "SERIAL-1"}),
    ]
    client.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({
        "consommations": [{"date": "2026-09-15", "valeur": 0.321}],
    })
    coordinator = _coordinator(hass, client)

    await coordinator._async_setup()
    await coordinator._async_update_data()
    await coordinator._async_update_data()

    assert client.get_pds.await_count == 2
    client.get_pds.assert_awaited_with("local-123")
    assert client.get_appareils.await_count == 2
    client.get_appareils.assert_awaited_with("local-123")
    assert client.get_pds_consumption.call_count == 2


@pytest.mark.parametrize("response", ["missing", "invalid", "unknown"])
async def test_dynamic_pds_refresh_preserves_uncertain_associations(
    hass: HomeAssistant, response: str,
) -> None:
    """Keep uncertain points, but drop points absent from a complete inventory."""
    client = AsyncMock(spec=OCEAApiClient)
    points = [
        OCEAPdsData.from_api({"id": code, "code": code, "fluide": "EauFroide"})
        for code in ("a", "b")
    ]
    client.get_pds.return_value = points
    client.get_appareils.return_value = [
        OCEADeviceData.from_api({"id": f"old-{code}", "pdsId": code, "datePose": "2023-01-01"})
        for code in ("a", "b")
    ]
    client.get_consumptions.return_value = []
    client.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({})
    coordinator = _coordinator(hass, client)
    await coordinator._async_setup()
    await coordinator._async_update_data()

    refreshed = OCEAPdsList()
    refreshed.extend([
        OCEAPdsData.from_api({"id": "b", "code": "b", "fluide": "EauFroide", "emplacement": "Updated"}),
        OCEAPdsData.from_api({"id": "c", "code": "c", "fluide": "EauFroide"}),
    ])
    if response == "invalid":
        refreshed.record_invalid({"id": "a", "code": "a", "fluide": 1})
    elif response == "unknown":
        refreshed.record_invalid(None)
    client.get_pds.return_value = refreshed
    client.get_appareils.return_value = [
        OCEADeviceData.from_api({"id": "new-b", "pdsId": "b", "datePose": "2024-01-01"}),
        OCEADeviceData.from_api({"id": "new-c", "pdsId": "c"}),
    ]
    if response != "missing":
        client.get_appareils.return_value.append(
            OCEADeviceData.from_api({"id": "old-a", "pdsId": "a", "datePose": "2023-01-01"})
        )
    if response == "unknown":
        client.get_appareils.return_value.append(
            OCEADeviceData.from_api({"id": "old-b", "pdsId": "b", "datePose": "2023-01-01"})
        )
    data = await coordinator._async_update_data()
    assert set(data.meters) == ({"b", "c"} if response == "missing" else {"a", "b", "c"})
    if response != "missing":
        assert data.meters["a"].meter.device.id == "old-a"
    assert data.meters["b"].meter.pds.location == "Updated"
    if response == "unknown":
        assert data.meters["b"].meter.device.id == "old-b"
        assert data.meters["c"].meter.device is None
        assert coordinator.device_coordinator.uncertain_device_pds_ids == {"a", "b", "c"}
    else:
        assert data.meters["b"].meter.device.id == "new-b"
        assert data.meters["c"].meter.device.id == "new-c"
        assert coordinator.device_coordinator.uncertain_device_pds_ids == (
            set() if response == "missing" else {"a"}
        )


async def test_incomplete_pds_inventory_does_not_replace_missing_point_device(
    hass: HomeAssistant,
) -> None:
    """Keep an unreported point's association until the PDS inventory is complete."""
    client = AsyncMock(spec=OCEAApiClient)
    points = [
        OCEAPdsData.from_api({"id": code, "code": code, "fluide": "EauFroide"})
        for code in ("a", "b")
    ]
    client.get_pds.return_value = points
    client.get_appareils.return_value = [
        OCEADeviceData.from_api({
            "id": f"old-{code}", "pdsId": code, "datePose": "2023-01-01",
        })
        for code in ("a", "b")
    ]
    client.get_consumptions.return_value = []
    client.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({})
    coordinator = _coordinator(hass, client)
    await coordinator._async_setup()
    await coordinator._async_update_data()

    incomplete = OCEAPdsList()
    incomplete.append(points[1])
    incomplete.record_invalid({"id": "other", "code": "other"})
    client.get_pds.return_value = incomplete
    client.get_appareils.return_value = [
        OCEADeviceData.from_api({
            "id": f"new-{code}", "pdsId": code, "datePose": "2024-01-01",
        })
        for code in ("a", "b")
    ]
    client.get_appareils.return_value.append(
        OCEADeviceData.from_api({"id": "old-a", "pdsId": "a", "datePose": "2023-01-01"})
    )
    data = await coordinator._async_update_data()
    assert data.meters["a"].meter.device.id == "old-a"
    assert data.meters["b"].meter.device.id == "new-b"
    assert coordinator.device_coordinator.uncertain_device_pds_ids == {"a"}

    client.get_pds.return_value = points
    data = await coordinator._async_update_data()
    assert data.meters["a"].meter.device.id == "new-a"
    assert coordinator.device_coordinator.uncertain_device_pds_ids == set()


@pytest.mark.parametrize(
    "error", [OCEADataError("invalid"), OCEAApiError("unavailable", status=503), TimeoutError()]
)
async def test_dynamic_pds_request_failure_keeps_previous_data(
    hass: HomeAssistant, error: Exception, caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed PDS refresh does not lose meters or refresh their associations."""
    client = AsyncMock(spec=OCEAApiClient)
    client.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "pds", "code": "code", "fluide": "EauFroide"})
    ]
    client.get_appareils.return_value = [
        OCEADeviceData.from_api({"id": "old", "pdsId": "code"})
    ]
    client.get_consumptions.return_value = []
    client.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({})
    coordinator = _coordinator(hass, client)
    await coordinator._async_setup()
    await coordinator._async_update_data()
    client.get_pds.side_effect = error
    data = await coordinator._async_update_data()
    assert data.meters["pds"].meter.device.id == "old"
    assert client.get_appareils.await_count == 2
    assert "retaining the last known points" in caplog.text


async def test_new_pds_is_exposed_when_device_endpoint_is_unavailable(
    hass: HomeAssistant,
) -> None:
    """A failing device endpoint cannot suppress a newly discovered PDS."""
    client = AsyncMock(spec=OCEAApiClient)
    client.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "a", "code": "a", "fluide": "EauFroide"})
    ]
    client.get_appareils.return_value = [OCEADeviceData.from_api({"id": "old", "pdsId": "a"})]
    client.get_consumptions.return_value = []
    client.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({})
    coordinator = _coordinator(hass, client)
    await coordinator._async_setup()
    await coordinator._async_update_data()
    client.get_pds.return_value.append(
        OCEAPdsData.from_api({"id": "b", "code": "b", "fluide": "EauFroide"})
    )
    client.get_appareils.side_effect = TimeoutError()
    data = await coordinator._async_update_data()
    assert data.meters["a"].meter.device.id == "old"
    assert data.meters["b"].meter.device is None
    assert coordinator.device_coordinator.uncertain_device_pds_ids == {"a", "b"}


async def test_changed_pds_code_requires_confirmed_device(
    hass: HomeAssistant,
) -> None:
    """A PDS code change follows the PDS list and waits for a confirmed device."""
    client = AsyncMock(spec=OCEAApiClient)
    client.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "pds", "code": "old-code", "fluide": "EauFroide"})
    ]
    client.get_appareils.return_value = [
        OCEADeviceData.from_api({"id": "old", "pdsId": "old-code", "datePose": "2023-01-01"})
    ]
    client.get_consumptions.return_value = []
    client.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({})
    coordinator = _coordinator(hass, client)
    await coordinator._async_setup()
    await coordinator._async_update_data()
    client.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "pds", "code": "new-code", "fluide": "EauFroide"})
    ]
    client.get_appareils.return_value = []
    data = await coordinator._async_update_data()
    assert data.meters["pds"].meter.pds.code == "new-code"
    assert data.meters["pds"].meter.device is None
    assert coordinator.device_coordinator.uncertain_device_pds_ids == set()
    client.get_appareils.return_value = [
        OCEADeviceData.from_api({"id": "new", "pdsId": "new-code", "datePose": "2024-01-01"})
    ]
    data = await coordinator._async_update_data()
    assert data.meters["pds"].meter.pds.code == "new-code"
    assert data.meters["pds"].meter.device.id == "new"


@pytest.mark.parametrize("uncertainty", ["unavailable", "ambiguous"])
async def test_changed_pds_code_preserves_previous_association_when_uncertain(
    hass: HomeAssistant, uncertainty: str,
) -> None:
    """Do not attach an old device to a changed PDS code without confirmation."""
    client = AsyncMock(spec=OCEAApiClient)
    client.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "pds", "code": "old-code", "fluide": "EauFroide"})
    ]
    client.get_appareils.return_value = [
        OCEADeviceData.from_api({
            "id": "old", "pdsId": "old-code", "datePose": "2023-01-01",
        })
    ]
    client.get_consumptions.return_value = []
    client.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({})
    coordinator = _coordinator(hass, client)
    await coordinator._async_setup()
    await coordinator._async_update_data()

    client.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "pds", "code": "new-code", "fluide": "EauFroide"})
    ]
    if uncertainty == "unavailable":
        client.get_appareils.side_effect = TimeoutError()
    else:
        client.get_appareils.return_value = [
            OCEADeviceData.from_api({
                "id": device_id, "pdsId": "new-code", "datePose": "2024-01-01",
            })
            for device_id in ("new", "other")
        ]

    data = await coordinator._async_update_data()
    meter = data.meters["pds"].meter
    assert meter.pds.code == "old-code"
    assert meter.device is not None and meter.device.id == "old"
    assert coordinator.device_coordinator.uncertain_device_pds_ids == {"pds"}

    client.get_appareils.side_effect = None
    client.get_appareils.return_value = [
        OCEADeviceData.from_api({
            "id": "new", "pdsId": "new-code", "datePose": "2024-01-01",
        })
    ]
    data = await coordinator._async_update_data()
    meter = data.meters["pds"].meter
    assert meter.pds.code == "new-code"
    assert meter.device is not None and meter.device.id == "new"
    assert coordinator.device_coordinator.uncertain_device_pds_ids == set()


@pytest.mark.parametrize("conflict", ["fluid", "metadata", "rejected"])
async def test_conflicting_pds_metadata_is_not_published(
    hass: HomeAssistant, conflict: str, caplog: pytest.LogCaptureFixture,
) -> None:
    """Keep known metadata and defer new PDS until contradictions are resolved."""
    client = AsyncMock(spec=OCEAApiClient)
    def point(pds_id: str) -> OCEAPdsData:
        return OCEAPdsData.from_api(
            {"id": pds_id, "code": pds_id, "fluide": "EauFroide", "emplacement": "Original"}
        )
    client.get_pds.return_value = [point("a")]
    client.get_appareils.return_value = [
        OCEADeviceData.from_api({"id": "old-a", "pdsId": "a", "datePose": "2023-01-01"})
    ]
    client.get_consumptions.return_value = []
    client.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({})
    coordinator = _coordinator(hass, client)
    await coordinator._async_setup()
    await coordinator._async_update_data()

    refreshed = OCEAPdsList()
    refreshed.extend([point("a"), point("new"), point("independent")])
    for pds_id in ("a", "new"):
        if conflict == "rejected":
            refreshed.record_invalid({"id": pds_id, "code": "other", "fluide": 1})
        else:
            data = {"id": pds_id, "code": pds_id, "fluide": "EauFroide", "emplacement": "Original"}
            data["fluide" if conflict == "fluid" else "emplacement"] = (
                "Cetc" if conflict == "fluid" else "Different"
            )
            refreshed.append(OCEAPdsData.from_api(data))
    client.get_pds.return_value = refreshed
    client.get_appareils.return_value = [
        OCEADeviceData.from_api({"id": f"device-{code}", "pdsId": code, "datePose": "2024-01-01"})
        for code in ("a", "new", "independent")
    ]
    client.get_appareils.return_value.append(
        OCEADeviceData.from_api({"id": "old-a", "pdsId": "a", "datePose": "2023-01-01"})
    )
    data = await coordinator._async_update_data()
    assert set(data.meters) == {"a", "independent"}
    assert data.meters["a"].meter.pds.location == "Original"
    assert data.meters["a"].meter.device.id == "old-a"
    assert data.meters["independent"].meter.device.id == "device-independent"
    assert "retaining" in caplog.text

    client.get_pds.return_value = [point("a"), point("new"), point("independent")]
    data = await coordinator._async_update_data()
    assert data.meters["a"].meter.device.id == "device-a"
    assert data.meters["new"].meter.device.id == "device-new"


async def test_dynamic_discovery_starts_reauth_on_partial_authentication_failure(
    hass: HomeAssistant,
) -> None:
    """An authentication failure on a later poll triggers reauthentication."""
    client = AsyncMock(spec=OCEAApiClient)
    client.get_pds.return_value = []
    client.get_consumptions.return_value = []
    coordinator = _coordinator(hass, client)
    await coordinator._async_setup()
    await coordinator._async_update_data()
    client.get_pds.side_effect = OCEAAuthError("rejected")

    with patch.object(coordinator.config_entry, "async_start_reauth_if_available") as reauth:
        await coordinator._async_update_data()
    reauth.assert_called_once_with(hass)
    assert client.get_appareils.await_count == 2


@pytest.mark.parametrize("error", [OCEAApiError("meter unavailable"), TimeoutError()])
async def test_coordinator_keeps_other_meters_when_one_fails(
    hass: HomeAssistant,
    error: Exception,
) -> None:
    """Test one PDS failure does not discard other meter data or totals."""
    client = AsyncMock(spec=OCEAApiClient)
    client.get_dwelling_details.side_effect = dwelling_details
    client.get_consumptions.return_value = [
        OCEADashboardData.from_api({"fluide": "EauFroide", "valeur": "1,14"}),
    ]
    client.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "pds-cold-1", "code": "pds-cold-1", "fluide": "EauFroide"}),
        OCEAPdsData.from_api({"id": "pds-cold-2", "code": "pds-cold-2", "fluide": "EauFroide"}),
    ]
    client.get_appareils.return_value = []
    client.get_pds_consumption.side_effect = [
        OCEAConsumptionSeries.from_api({"consommations": [{"date": "2026-09-15", "valeur": 0.321}]}),
        error,
    ]
    coordinator = _coordinator(hass, client)

    await coordinator._async_setup()
    data = await coordinator._async_update_data()

    assert data.totals["eau_froide"] == Decimal("1.14")
    assert set(data.meters) == {"pds-cold-1", "pds-cold-2"}
    assert data.meters["pds-cold-2"].value is None


async def test_coordinator_does_not_log_meter_details(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test coordinator logs do not contain PDS or serial identifiers."""
    client = AsyncMock(spec=OCEAApiClient)
    client.get_dwelling_details.side_effect = dwelling_details
    client.get_consumptions.return_value = []
    client.get_pds.return_value = [
        OCEAPdsData.from_api({"id": "pds-secret", "code": "pds-secret", "fluide": "EauFroide"}),
    ]
    client.get_appareils.return_value = [
        OCEADeviceData.from_api({"id": "device", "pdsId": "pds-secret", "datePose": "2024-01-01", "numeroSerie": "serial-secret"}),
    ]
    client.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({"consommations": []})
    coordinator = _coordinator(hass, client)

    with caplog.at_level(logging.DEBUG):
        await coordinator._async_setup()
        await coordinator._async_update_data()

    integration_logs = "\n".join(
        record.getMessage() for record in caplog.records
        if record.name.startswith("custom_components.ocea_smart_building")
    )
    assert "pds-secret" not in integration_logs
    assert "serial-secret" not in integration_logs


def test_meter_sensor_uses_pds_id_and_serial_for_identity() -> None:
    """Test individual meters get stable identities and readable names."""
    coordinator = Mock()
    description = next(
        description
        for description in SENSOR_TYPES
        if description.key == "fuite"
    )
    sensor = OCEAMeterSensor(
        coordinator=coordinator,
        description=description,
        local_id="local-123",
        meter=OCEAMeter.from_api(
            {
                "id": "pds-cold-1",
                "code": "pds-cold-1",
                "fluide": "EauFroide",
                "emplacement": "Cuisine",
            },
            {"id": "device", "pdsId": "pds-cold-1", "datePose": "2024-01-01", "numeroSerie": "SERIAL-1"},
        ),
    )

    assert sensor.unique_id == (
        "ocea_smart_building_local-123_pds-cold-1_fuite"
    )
    assert sensor.has_entity_name is True
    assert sensor.entity_description.translation_key == "fuite"
    assert sensor.entity_description.name is UNDEFINED
    assert not hasattr(sensor, "_attr_name")
    assert sensor.device_info["identifiers"] == {
        ("ocea_smart_building", "pds_pds-cold-1")
    }
    assert sensor.device_info["translation_key"] == "pds"
    assert sensor.device_info["translation_placeholders"] == {
        "pds_id": "pds-cold-1"
    }
    assert "suggested_area" not in sensor.device_info


async def test_coordinator_setup_maps_auth_error_to_reauth(
    hass: HomeAssistant,
) -> None:
    """Test a rejected discovery requests reauthentication."""
    client = AsyncMock(spec=OCEAApiClient)
    client.get_dwelling_details.side_effect = dwelling_details
    client.get_pds.side_effect = OCEAAuthError("rejected")
    client.get_appareils.side_effect = TimeoutError()
    coordinator = _coordinator(hass, client)

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_setup()


async def test_coordinator_uses_resolved_dwelling(hass: HomeAssistant) -> None:
    """The coordinator never discovers or reconstructs its dwelling."""
    client = AsyncMock(spec=OCEAApiClient)
    client.get_dwelling_details.side_effect = dwelling_details
    client.get_pds.return_value = []
    client.get_appareils.return_value = []
    client.get_consumptions.return_value = []
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local-123"})
    entry.add_to_hass(hass)
    dwelling = OCEADwelling("local-123", OCEAAddress(city="Paris"), ())
    device_coordinator = DeviceCoordinator(hass, client, entry, dwelling)
    coordinator = OCEADataUpdateCoordinator(
        hass, client, entry, dwelling, device_coordinator
    )
    await coordinator._async_setup()
    await coordinator._async_update_data()

    assert coordinator.dwelling is dwelling
    client.get_dwelling_details.assert_not_awaited()
    runtime = OCEADwellingRuntime("sub", dwelling, coordinator, Mock())
    assert runtime.dwelling is dwelling
