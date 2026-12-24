"""Tests for dated OCEA external statistics."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import partial
from hashlib import sha256
from types import MappingProxyType
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import (
    get_metadata,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigSubentry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, UnitOfEnergy, UnitOfVolume
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_recorder_block_till_done,
)

from custom_components.ocea_smart_building.const import (
    CETC_FLUID,
    CONF_LOCAL_ID,
    DOMAIN,
    PDS_FLUID_METADATA,
    SUBENTRY_TYPE_DWELLING,
)
from custom_components.ocea_smart_building.coordinator import (
    OCEADailyConsumption,
    OCEAData,
    OCEADataUpdateCoordinator,
    OCEAMeterReading,
)
from custom_components.ocea_smart_building.coordinator import (
    _build_meter_data as build_meter_data,
)
from custom_components.ocea_smart_building.history import (
    MeterHistory,
    MeterPeriodHistory,
    OccupationPeriod,
    OCEAHistoryManager,
    _current_daily_readings,
    _daily_statistics,
    _dwelling_history_id,
    _dwelling_metadata,
    _dwelling_statistic_id,
    _history_id,
    _history_start,
    _load_histories,
    _meter_metadata,
    _meter_statistic_id,
    _occupation_period_key,
    _occupation_periods,
    _occupation_retrieval_end,
    _parse_daily_response,
    _period_end,
    _serialize_histories,
    history_storage_key,
    history_store,
)
from custom_components.ocea_smart_building.ocea import (
    OCEAApiClient,
    OCEAApiError,
    OCEAAuthError,
    OCEAMeter,
    OCEAResident,
)
from custom_components.ocea_smart_building.ocea.models import (
    OCEAConsumptionRequest,
    OCEAConsumptionResponse,
    OCEAConsumptionSeries,
    OCEADeviceData,
    OCEAPdsData,
)
from tests.dwelling_helpers import dwelling_details, dwelling_model


@pytest.fixture(autouse=True)
def mock_recorder_restore_without_real_recorder(request: pytest.FixtureRequest):
    """Keep unit synchronizer tests independent of the Recorder database."""
    if "real_recorder" in request.fixturenames:
        yield
        return
    with patch(
        "custom_components.ocea_smart_building.history.get_last_statistics",
        return_value={},
    ):
        yield


def _build_meter_data(
    meter: OCEAMeter, response: OCEAConsumptionResponse
) -> OCEAMeterReading:
    """Build readings from a synthetic API response at the client boundary."""
    return build_meter_data(meter, OCEAConsumptionSeries.from_api(response))


def _meter(
    installation_date: str | None = "2024-01-03T00:00:00Z",
    fluid: str = "EauFroide",
    pds_id: str = "pds-1",
) -> OCEAMeter:
    return OCEAMeter.from_api(
        {"id": pds_id, "fluide": fluid},
        {"pdsId": pds_id, "datePose": installation_date, "numeroSerie": "example"},
    )


def _coordinator(
    hass: HomeAssistant,
    client: AsyncMock,
    entry: MockConfigEntry,
) -> OCEADataUpdateCoordinator:
    return OCEADataUpdateCoordinator(
        hass,
        client,
        entry,
        dwelling=dwelling_model(entry.data[CONF_LOCAL_ID]),
    )


def _history_manager(hass: HomeAssistant) -> OCEAHistoryManager:
    """Create a manager for worker lifecycle tests."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    client = AsyncMock(spec=OCEAApiClient)
    coordinator = _coordinator(hass, client, entry)
    return OCEAHistoryManager(
        hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
    )


def _only_period(history: MeterHistory) -> MeterPeriodHistory:
    assert len(history.periods) == 1
    return next(iter(history.periods.values()))


async def test_history_manager_start_is_idempotent_and_stop_waits_for_worker(
    hass: HomeAssistant,
) -> None:
    """A repeated start creates one worker, and stop waits for its cancellation."""
    manager = _history_manager(hass)
    started = asyncio.Event()
    cleaned_up = asyncio.Event()

    async def run() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned_up.set()

    with (
        patch.object(manager, "_async_run", side_effect=run),
        patch.object(
            manager.hass,
            "async_create_background_task",
            wraps=manager.hass.async_create_background_task,
        ) as create_background_task,
    ):
        manager.async_start()
        task = manager._task
        assert task is not None
        manager.async_start()
        assert manager._task is task
        create_background_task.assert_called_once()
        await asyncio.wait_for(started.wait(), timeout=1)

        await manager.async_stop()
        await manager.async_stop()

    assert cleaned_up.is_set()
    assert task.done()
    assert task.cancelled()


async def test_history_manager_stop_without_worker_is_terminal(
    hass: HomeAssistant,
) -> None:
    """Stopping before start is safe and prevents a later worker from starting."""
    manager = _history_manager(hass)

    await manager.async_stop()
    await manager.async_stop()
    manager.async_start()

    assert manager._task is None


async def test_history_manager_stop_after_worker_finished(hass: HomeAssistant) -> None:
    """Stopping a normally finished worker does not fail."""
    manager = _history_manager(hass)

    with patch.object(manager, "_async_run", new_callable=AsyncMock):
        manager.async_start()
        task = manager._task
        assert task is not None
        await task
        await manager.async_stop()

    assert task.done()
    assert not task.cancelled()


async def test_history_manager_stop_surfaces_worker_error(hass: HomeAssistant) -> None:
    """Unexpected worker errors remain visible when the worker is stopped."""
    manager = _history_manager(hass)
    finished = asyncio.Event()

    async def run() -> None:
        try:
            await asyncio.sleep(0)
            raise RuntimeError("history worker failed")
        finally:
            finished.set()

    with patch.object(manager, "_async_run", side_effect=run):
        manager.async_start()
        task = manager._task
        assert task is not None
        await asyncio.wait_for(finished.wait(), timeout=1)

        with pytest.raises(RuntimeError, match="history worker failed"):
            await manager.async_stop()
        await manager.async_stop()

    assert task.done()


@pytest.mark.parametrize(
    ("global_delay", "backfill_delay", "expected_delay"),
    [(None, 0, 60), (None, 180, 180), (300, 0, 300)],
)
async def test_history_worker_recovers_after_unexpected_error(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    global_delay: int | None,
    backfill_delay: int,
    expected_delay: int,
) -> None:
    """Wait for the appropriate retry delay before resuming after an error."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    client = AsyncMock(spec=OCEAApiClient)
    coordinator = _coordinator(hass, client, entry)
    synchronizer = OCEAHistoryManager(
        hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
    )
    client.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({
    "unite": "m3",
    "consommations": [{"date": "2024-03-10", "valeur": 0.3}],
    })
    now = datetime(2024, 2, 1, tzinfo=UTC)
    if global_delay is not None:
        synchronizer._global_next_request = now + timedelta(seconds=global_delay)
    waiting = asyncio.Event()
    release = asyncio.Event()
    resumed = asyncio.Event()

    async def sync() -> None:
        if not waiting.is_set():
            raise RuntimeError("sensitive-placeholder")
        resumed.set()

    async def sleep(delay: float) -> None:
        if not waiting.is_set():
            waiting.set()
            await release.wait()
            return
        await asyncio.Event().wait()

    with (
        patch.object(synchronizer, "_async_sync", side_effect=sync) as sync_mock,
        patch.object(synchronizer, "_backfill_delay", return_value=backfill_delay),
        patch("custom_components.ocea_smart_building.history.dt_util.utcnow", return_value=now),
        patch("custom_components.ocea_smart_building.history.asyncio.sleep", side_effect=sleep)
        as sleep_mock,
    ):
        task = asyncio.create_task(synchronizer._async_run())
        try:
            await asyncio.wait_for(waiting.wait(), timeout=1)
            assert sync_mock.await_count == 1
            sleep_mock.assert_awaited_once_with(expected_delay)
            assert "Unexpected error synchronizing OCEA consumption history" in caplog.text
            assert "RuntimeError" in caplog.text
            assert "sensitive-placeholder" not in caplog.text
            release.set()
            await asyncio.wait_for(resumed.wait(), timeout=1)
            assert sync_mock.await_count == 2
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


async def test_history_worker_cancellation_during_sync(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Cancellation during synchronization propagates without an error log."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    client = AsyncMock(spec=OCEAApiClient)
    coordinator = _coordinator(hass, client, entry)
    synchronizer = OCEAHistoryManager(
        hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
    )
    started = asyncio.Event()

    async def sync() -> None:
        started.set()
        await asyncio.Event().wait()

    with patch.object(synchronizer, "_async_sync", side_effect=sync):
        task = asyncio.create_task(synchronizer._async_run())
        try:
            await asyncio.wait_for(started.wait(), timeout=1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    assert "Unexpected error synchronizing OCEA consumption history" not in caplog.text


async def test_history_worker_cancels_other_series_after_unexpected_error(
    hass: HomeAssistant,
) -> None:
    """Keep concurrent series attached to the worker until they finish or are cancelled."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{
            "logementId": "local", "dateDebut": "2024-01-01T00:00:00Z", "dateFin": None
        }]
    })
    client.get_dwelling_fluids.return_value = []
    meters = [_meter(pds_id=f"pds-{index}") for index in range(2)]
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(OCEAData(
        totals={},
        meters={
            meter.identifier: OCEAMeterReading(meter=meter, value=None, latest_date=None)
            for meter in meters
        },
    ))
    synchronizer = OCEAHistoryManager(
        hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
    )
    second_started = asyncio.Event()
    first_failed = asyncio.Event()
    second_finished = asyncio.Event()
    release = asyncio.Event()

    async def sync_meter(
        reading: OCEAMeterReading, occupation_start: date, today: date, now: datetime
    ) -> None:
        if reading.meter.identifier == meters[0].identifier:
            await second_started.wait()
            first_failed.set()
            raise RuntimeError("sensitive-placeholder")
        second_started.set()
        try:
            await release.wait()
        finally:
            second_finished.set()

    with patch.object(synchronizer, "_async_sync_meter", side_effect=sync_meter):
        task = asyncio.create_task(synchronizer._async_run())
        try:
            await asyncio.wait_for(first_failed.wait(), timeout=1)
            for _ in range(3):
                await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert second_finished.is_set()
        finally:
            release.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


async def test_history_worker_recovers_after_scheduling_error(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """An unexpected scheduling error also waits before the next iteration."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    client = AsyncMock(spec=OCEAApiClient)
    coordinator = _coordinator(hass, client, entry)
    synchronizer = OCEAHistoryManager(
        hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
    )
    waiting = asyncio.Event()
    release = asyncio.Event()
    resumed = asyncio.Event()

    async def sync() -> None:
        if waiting.is_set():
            resumed.set()

    async def sleep(delay: float) -> None:
        if not waiting.is_set():
            waiting.set()
            await release.wait()
            return
        await asyncio.Event().wait()

    with (
        patch.object(synchronizer, "_async_sync", side_effect=sync) as sync_mock,
        patch.object(
            synchronizer, "_backfill_delay", side_effect=[RuntimeError("sensitive-placeholder"), 0]
        ),
        patch("custom_components.ocea_smart_building.history.asyncio.sleep", side_effect=sleep)
        as sleep_mock,
    ):
        task = asyncio.create_task(synchronizer._async_run())
        try:
            await asyncio.wait_for(waiting.wait(), timeout=1)
            assert sync_mock.await_count == 1
            sleep_mock.assert_awaited_once_with(60)
            assert "Unable to schedule OCEA consumption history synchronization" in caplog.text
            assert "RuntimeError" in caplog.text
            assert "sensitive-placeholder" not in caplog.text
            release.set()
            await asyncio.wait_for(resumed.wait(), timeout=1)
            assert sync_mock.await_count == 2
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("logement_id", [None, "", "   ", 123])
def test_resident_ignores_individual_occupation_with_invalid_dwelling_id(
    logement_id: object,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An invalid occupation does not reject other valid occupations."""
    resident = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [
                {"logementId": logement_id},
                {
                    "logementId": "local",
                    "dateDebut": "2024-01-01T00:00:00Z",
                    "dateFin": None,
                },
        ],
    })

    assert [dwelling.id for dwelling in resident.dwellings] == ["local"]
    assert "Ignoring invalid OCEA occupation" in caplog.text


def test_occupation_and_meter_dates_are_distinct() -> None:
    resident = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [
            {"logementId": "other", "dateDebut": "2022-01-01T00:00:00Z", "dateFin": None},
            {"logementId": "local", "dateDebut": "2024-01-01T00:00:00Z", "dateFin": None},
        ]
    })
    (period,) = _occupation_periods(resident, "local", date(2024, 3, 1))
    start = period.start
    assert start == date(2024, 1, 1)
    assert _history_start(start, _meter()) == date(2024, 1, 3)
    assert _history_start(date(2024, 1, 4), _meter()) == date(2024, 1, 4)
    with pytest.raises(OCEAApiError):
        _history_start(start, _meter(None))


@pytest.mark.parametrize(
    ("start", "expected_end"),
    [
        (date(2024, 1, 1), date(2024, 12, 31)),
        (date(2024, 3, 15), date(2024, 12, 31)),
        (date(2024, 12, 31), date(2024, 12, 31)),
        (date(2025, 1, 1), date(2025, 12, 31)),
    ],
)
def test_history_period_end_uses_calendar_year(start: date, expected_end: date) -> None:
    """Return the end of the calendar year."""
    assert _period_end(start, date(2027, 12, 31), None) == expected_end


def test_history_period_end_applies_limit_and_adaptive_cap() -> None:
    """Bound calendar periods by the available date or technical HTTP 413 cap."""
    start = date(2026, 3, 20)
    assert _period_end(start, date(2026, 4, 15), None) == date(2026, 4, 15)
    assert _period_end(start, date(2026, 12, 31), 10) == date(2026, 3, 29)


def test_history_restores_legacy_chunk_days() -> None:
    """Treat the old default as uncapped and preserve an adaptive 413 cap."""
    generation, histories = _load_histories({
        "generation": "generation",
        "meters": {
            "legacy-default": {
                "start": "2024-01-01",
                "days": {},
                "periods": {
                    "legacy": {
                        "start": "2024-01-01",
                        "end": None,
                        "cursor": "2024-01-01",
                        "chunk_days": 90,
                    }
                },
            },
            "adaptive": {
                "start": "2024-01-01",
                "days": {},
                "periods": {
                    "adaptive": {
                        "start": "2024-01-01",
                        "end": None,
                        "cursor": "2024-01-01",
                        "chunk_days": 45,
                    }
                },
            },
            "no-field": {
                "start": "2024-01-01",
                "days": {},
                "periods": {
                    "no-field": {
                        "start": "2024-01-01",
                        "end": None,
                        "cursor": "2024-01-01",
                    }
                },
            },
        },
    })
    assert next(iter(histories["legacy-default"].periods.values())).chunk_days is None
    assert next(iter(histories["adaptive"].periods.values())).chunk_days == 45
    assert next(iter(histories["no-field"].periods.values())).chunk_days is None
    serialized = _serialize_histories(generation, histories)
    meters = serialized["meters"]
    assert isinstance(meters, dict)
    assert next(iter(meters["legacy-default"]["periods"].values()))["chunk_days"] is None
    assert next(iter(meters["adaptive"]["periods"].values()))["chunk_days"] == 45


def test_current_history_cache_load_is_idempotent() -> None:
    """Repeated current-format loads preserve days and synchronization cursors."""
    period = MeterPeriodHistory(
        start=date(2024, 1, 1),
        end=date(2024, 3, 31),
        cursor=date(2024, 4, 1),
        next_request=datetime(2024, 4, 2, 12, tzinfo=UTC),
        recheck_cursor=date(2024, 3, 28),
        retry_count=2,
        chunk_days=45,
        last_old_recheck=date(2024, 3, 29),
        last_recent_recheck=date(2024, 3, 28),
        request_floor=date(2024, 1, 1),
    )
    source = _serialize_histories(
        "generation",
        {"meter": MeterHistory(
            start=date(2024, 1, 1),
            days={
                date(2024, 1, 15): Decimal("1.25"),
                date(2024, 3, 31): Decimal("2.50"),
            },
            periods={"period": period},
        )},
    )
    _, first = _load_histories(source)
    _, second = _load_histories(_serialize_histories("generation", first))
    assert first == second
    assert first["meter"].days == {
        date(2024, 1, 15): Decimal("1.25"),
        date(2024, 3, 31): Decimal("2.50"),
    }
    loaded_period = next(iter(first["meter"].periods.values()))
    assert loaded_period.cursor == date(2024, 4, 1)
    assert loaded_period.recheck_cursor == date(2024, 3, 28)
    assert loaded_period.next_request == datetime(2024, 4, 2, 12, tzinfo=UTC)
    assert loaded_period.retry_count == 2
    assert loaded_period.last_recent_recheck == date(2024, 3, 28)
    assert loaded_period.request_floor == date(2024, 1, 1)
    assert _serialize_histories("generation", second) == _serialize_histories("generation", first)


@pytest.mark.parametrize(("chunk_days", "valid"), [(183, True), (366, True), (367, False)])
def test_history_restores_annual_chunk_limit(chunk_days: int, valid: bool) -> None:
    """Accept persisted annual limits and reject values beyond one year."""
    period = MeterPeriodHistory(
        start=date(2024, 1, 1),
        end=None,
        cursor=date(2024, 1, 1),
        chunk_days=chunk_days,
    )
    data = _serialize_histories(
        "generation",
        {"meter": MeterHistory(
            start=date(2024, 1, 1),
            days={},
            periods={"period": period},
        )},
    )
    if not valid:
        with pytest.raises(OCEAApiError, match="Invalid persisted consumption history"):
            _load_histories(data)
        return
    _, histories = _load_histories(data)
    assert next(iter(histories["meter"].periods.values())).chunk_days == chunk_days


@pytest.mark.parametrize(
    ("start", "end", "today", "expected_start"),
    [
        ("2024-01-01T00:00:00+01:00", None, date(2024, 1, 1), date(2024, 1, 1)),
        (
            "2024-03-31T00:00:00+01:00",
            "2024-10-27T00:00:00+02:00",
            date(2024, 10, 27),
            date(2024, 3, 31),
        ),
        ("2024-12-31T23:30:00-03:00", None, date(2024, 12, 31), date(2024, 12, 31)),
    ],
)
def test_occupation_dates_use_api_calendar_days(
    start: str, end: str | None, today: date, expected_start: date
) -> None:
    """Keep the supplied calendar days despite crossing midnight in UTC."""
    resident = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{"logementId": "local", "dateDebut": start, "dateFin": end}]
    })
    (period,) = _occupation_periods(resident, "local", today)
    assert period.start == expected_start


def test_occupation_periods_cover_closed_open_and_vacant_periods() -> None:
    """Sort all valid periods and preserve gaps without merging them."""
    resident = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [
            {"logementId": "local", "dateDebut": "2024-06-01T00:00:00Z", "dateFin": "2024-06-30T00:00:00Z"},
            {"logementId": "local", "dateDebut": "2023-01-01T00:00:00Z", "dateFin": "2023-12-31T00:00:00Z"},
            {"logementId": "local", "dateDebut": "2024-08-01T00:00:00Z", "dateFin": None},
        ],
    })
    periods = _occupation_periods(resident, "local", date(2024, 9, 15))
    assert [(period.start, period.end) for period in periods] == [
        (date(2023, 1, 1), date(2023, 12, 31)),
        (date(2024, 6, 1), date(2024, 6, 30)),
        (date(2024, 8, 1), None),
    ]


def test_occupation_periods_reject_invalid_or_overlapping_data() -> None:
    """Refuse ambiguous overlap and invalid date combinations."""
    overlapping = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [
            {"logementId": "local", "dateDebut": "2024-01-01T00:00:00Z", "dateFin": "2024-06-30T00:00:00Z"},
            {"logementId": "local", "dateDebut": "2024-06-15T00:00:00Z", "dateFin": None},
        ],
    })
    with pytest.raises(OCEAApiError, match="Overlapping"):
        _occupation_periods(overlapping, "local", date(2024, 9, 1))

    invalid = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [
            {"logementId": "local", "dateDebut": "2024-06-30T00:00:00Z", "dateFin": "2024-06-01T00:00:00Z"},
        ],
    })
    with pytest.raises(OCEAApiError, match="Invalid OCEA occupation period"):
        _occupation_periods(invalid, "local", date(2024, 9, 1))


@pytest.mark.parametrize("first_start", ["2024-01-01", "2024-10-01"])
def test_future_occupation_is_checked_for_overlap_before_filtering(
    first_start: str,
) -> None:
    """Reject overlaps involving a future occupation, even if both are future."""
    resident = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [
            {"logementId": "local", "dateDebut": "2025-01-01T00:00:00Z", "dateFin": None},
            {"logementId": "local", "dateDebut": f"{first_start}T00:00:00Z", "dateFin": None},
        ],
    })
    with pytest.raises(OCEAApiError, match="Overlapping"):
        _occupation_periods(resident, "local", date(2024, 9, 1))


def test_valid_future_occupation_is_ignored() -> None:
    resident = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [
            {"logementId": "local", "dateDebut": "2024-01-01T00:00:00Z",
             "dateFin": "2024-12-31T00:00:00Z"},
            {"logementId": "local", "dateDebut": "2025-01-01T00:00:00Z", "dateFin": None},
        ],
    })
    assert _occupation_periods(resident, "local", date(2024, 9, 1)) == (
        OccupationPeriod(date(2024, 1, 1), date(2024, 12, 31)),
    )


def test_future_occupation_end_key_is_stable_and_retrieval_bound_moves() -> None:
    """Keep the OCEA period identity stable while limiting requests to elapsed days."""
    resident = OCEAResident.from_api(
        {
            "resident": {"id": "resident-id"},
            "occupations": [
                {
                    "logementId": "local",
                    "dateDebut": "2024-01-01T00:00:00Z",
                    "dateFin": "2024-12-31T00:00:00Z",
                }
            ],
        }
    )
    (first,) = _occupation_periods(resident, "local", date(2024, 4, 1))
    (later,) = _occupation_periods(resident, "local", date(2024, 7, 1))

    assert first.end == later.end == date(2024, 12, 31)
    assert _occupation_period_key(first) == _occupation_period_key(later)
    assert _occupation_retrieval_end(first, date(2024, 3, 31)) == date(2024, 3, 31)
    assert _occupation_retrieval_end(later, date(2024, 6, 30)) == date(2024, 6, 30)
    assert _occupation_retrieval_end(
        later,
        date(2025, 1, 1),
    ) == date(2024, 12, 31)


def test_occupation_key_depends_on_original_start_not_end() -> None:
    start = date(2024, 1, 1)
    key = _occupation_period_key(OccupationPeriod(start, None))
    assert key == _occupation_period_key(OccupationPeriod(start, date(2024, 6, 30)))
    assert key == _occupation_period_key(OccupationPeriod(start, date(2024, 12, 31)))
    assert key != _occupation_period_key(OccupationPeriod(date(2024, 1, 2), None))


def test_closed_occupation_end_is_inclusive_and_open_period_has_no_end() -> None:
    """Retain the actual end date without issuing requests beyond it."""
    closed = OccupationPeriod(date(2024, 1, 1), date(2024, 3, 31))
    open_ended = OccupationPeriod(date(2024, 7, 1), None)
    assert _occupation_retrieval_end(closed, date(2024, 9, 30)) == date(2024, 3, 31)
    assert _occupation_retrieval_end(open_ended, date(2024, 9, 30)) == date(2024, 9, 30)


async def test_empty_occupation_response_preserves_cached_history(
    hass: HomeAssistant,
) -> None:
    """An empty occupation response is retryable and never clears the cache."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    meter = _meter()
    key = _meter_statistic_id("local", meter)
    store = history_store(hass, entry.entry_id)
    await store.async_save({
        "generation": "generation",
        "meters": {
            key: {
                "start": "2024-01-01",
                "cursor": "2024-01-02",
                "days": {"2024-01-01": "1"},
                "recheck_cursor": "2024-01-01",
                "next_request": None,
            }
        },
    })
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [],
    })
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(OCEAData(
        totals={},
        meters={
            meter.identifier: OCEAMeterReading(
                meter=meter, value=None, latest_date=None
            )
        },
    ))
    synchronizer = OCEAHistoryManager(
        hass, client, coordinator, "local", entry.entry_id
    )
    with patch(
        "custom_components.ocea_smart_building.history.dt_util.now",
        return_value=datetime(2024, 2, 1, tzinfo=UTC),
    ):
        await synchronizer._async_sync()

    assert await store.async_load() is not None
    assert synchronizer._global_retry_count > 0


@pytest.mark.parametrize(
    "occupations",
    [
        [{"logementId": "local", "dateFin": None}],
        [
            {"logementId": "local", "dateDebut": "2024-01-01T00:00:00Z", "dateFin": None},
            {"logementId": "local", "dateDebut": "2024-01-02T00:00:00Z", "dateFin": None},
        ],
    ],
)
async def test_history_does_not_fetch_without_unique_occupation(
    hass: HomeAssistant, occupations: list[dict[str, object]], caplog: pytest.LogCaptureFixture
) -> None:
    """Missing or ambiguous occupation dates prevent historical requests."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({"resident": {"id": "resident-id"}, "occupations": occupations})
    meter = _meter()
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(OCEAData(
        totals={},
        meters={meter.identifier: OCEAMeterReading(meter=meter, value=None, latest_date=None)},
    ))
    with patch(
        "custom_components.ocea_smart_building.history.dt_util.now",
        return_value=datetime(2024, 2, 1, tzinfo=UTC),
    ):
        await OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )._async_sync()
    client.get_dwelling_fluids.assert_not_awaited()
    client.get_dwelling_consumption.assert_not_awaited()
    client.get_pds_consumption.assert_not_awaited()
    assert "Unable to synchronize OCEA consumption history" in caplog.text


@pytest.mark.parametrize(
    ("occupation", "installations", "expected", "warning"),
    [
        ("2024-01-01", ["2024-01-12", "2024-01-05"], "2024-01-05", None),
        ("2024-01-10", ["2024-01-05", "2024-01-12"], "2024-01-10", None),
        ("2024-01-05", ["2024-01-05"], "2024-01-05", None),
        ("2024-01-01", [None, "2024-01-12", "private-installation"], "2024-01-12",
         "using the earliest valid date"),
        ("2024-01-01", [None, "private-installation"], "2024-01-01", "using occupation start"),
        ("2024-01-01", [], "2024-01-01", "No meter found"),
    ],
)
async def test_dwelling_history_start_uses_selected_meters(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    occupation: str,
    installations: list[str | None],
    expected: str,
    warning: str | None,
) -> None:
    """Request from the earliest usable installation, bounded by occupation."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{
            "logementId": "local", "dateDebut": f"{occupation}T00:00:00Z", "dateFin": None
        }]
    })
    client.get_dwelling_fluids.return_value = ["EauFroide"]
    empty = OCEAConsumptionSeries.from_api({"unite": "m3", "consommations": []})
    client.get_dwelling_consumption.return_value = empty
    client.get_pds_consumption.return_value = empty
    meters = [
        _meter(installation, pds_id=f"pds-{index}")
        for index, installation in enumerate(installations)
    ]
    meters.append(_meter("2023-01-01", fluid="EauChaude", pds_id="other"))
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(OCEAData(
        totals={},
        meters={
            meter.identifier: _build_meter_data(meter, {"unite": "m3", "consommations": []})
            for meter in meters
        },
    ))
    with patch(
        "custom_components.ocea_smart_building.history.dt_util.now",
        return_value=datetime(2024, 2, 1, tzinfo=UTC),
    ):
        await OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )._async_sync()
    assert client.get_dwelling_consumption.call_args.args[2] == {
        "debut": f"{expected}T00:00:00.000Z",
        "fin": "2024-01-31T23:59:59.999Z",
        "granularity": "Day",
    }
    if warning:
        assert warning in caplog.text
        assert "private-installation" not in caplog.text


@pytest.mark.parametrize("hot_installation", ["2024-01-20", "2024-03-01"])
async def test_dwelling_fluids_have_independent_installation_bounds(
    hass: HomeAssistant, hot_installation: str,
) -> None:
    """Each fluid has its own bound, and a future fluid cannot block another."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{
            "logementId": "local", "dateDebut": "2024-01-01T00:00:00Z", "dateFin": None
        }]
    })
    client.get_dwelling_fluids.return_value = ["EauFroide", "EauChaude"]
    empty = OCEAConsumptionSeries.from_api({"unite": "m3", "consommations": []})
    client.get_dwelling_consumption.return_value = empty
    client.get_pds_consumption.return_value = empty
    cold = _meter("2024-01-10", pds_id="cold")
    hot = _meter(hot_installation, fluid="EauChaude", pds_id="hot")
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(OCEAData(
        totals={},
        meters={
            meter.identifier: _build_meter_data(meter, {"unite": "m3", "consommations": []})
            for meter in (cold, hot)
        },
    ))
    with patch(
        "custom_components.ocea_smart_building.history.dt_util.now",
        return_value=datetime(2024, 2, 1, tzinfo=UTC),
    ):
        synchronizer = OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )
        await synchronizer._async_sync()
    payloads = {
        call.args[1]: call.args[2] for call in client.get_dwelling_consumption.call_args_list
    }
    assert payloads["EauFroide"] == {
        "debut": "2024-01-10T00:00:00.000Z",
        "fin": "2024-01-31T23:59:59.999Z",
        "granularity": "Day",
    }
    if hot_installation == "2024-01-20":
        assert payloads["EauChaude"]["debut"] == "2024-01-20T00:00:00.000Z"
        assert len(payloads) == 2
    else:
        assert set(payloads) == {"EauFroide"}
    assert synchronizer._histories is not None
    cold_history = synchronizer._histories[_meter_statistic_id("local", cold)]
    assert _only_period(cold_history).cursor == date(2024, 2, 1)


def test_history_and_statistic_ids_are_stable_per_pds() -> None:
    """Keep PDS IDs fluid-independent and dwelling IDs fluid-specific."""
    meter = _meter()
    key = sha256(b"local\0pds-1").hexdigest()
    assert _history_id("local", meter) == key
    assert _history_id("local", _meter(fluid="EauChaude")) == key
    assert _history_id("other", meter) != key
    assert _history_id("local", _meter(pds_id="pds-2")) != key
    individual_id = f"{DOMAIN}:{key}_consumption"
    assert _meter_statistic_id("local", meter) == individual_id
    assert _meter_statistic_id("local", _meter("2025-01-01", pds_id="pds-1")) == (
        _meter_statistic_id("local", meter)
    )
    assert _meter_statistic_id("other", meter) != individual_id
    assert _meter_statistic_id("local", _meter(pds_id="pds-2")) != individual_id
    dwelling_key = sha256(b"local").hexdigest()
    assert _dwelling_history_id("local") == dwelling_key
    assert _dwelling_history_id("other") != dwelling_key
    assert _dwelling_statistic_id("local", "EauFroide") == (
        f"{DOMAIN}:{dwelling_key}_water_consumption"
    )
    assert _dwelling_statistic_id("local", "EauChaude") == (
        f"{DOMAIN}:{dwelling_key}_warm_water_consumption"
    )
    assert _meter_statistic_id("local", _meter(fluid="EauChaude")) == individual_id
    assert _meter_statistic_id("local", _meter(fluid=CETC_FLUID)) == individual_id
    dwelling_ids = {
        _dwelling_statistic_id("local", fluid)
        for fluid in ("EauFroide", "EauChaude", CETC_FLUID)
    }
    assert len(dwelling_ids) == 3
    assert individual_id not in dwelling_ids


def test_statistic_names_put_serial_after_local_id() -> None:
    """Name dwelling and PDS statistics with readable fluid labels."""
    assert _dwelling_metadata(
        "local", "EauFroide", _dwelling_statistic_id("local", "EauFroide")
    )["name"] == (
        "OCEA - local - Cold water consumption"
    )
    cold_meter = _meter(fluid="EauFroide")
    assert _meter_metadata(
        "local", cold_meter, _meter_statistic_id("local", cold_meter)
    )["name"] == (
        f"OCEA - local - {cold_meter.serial_number} - Cold water consumption"
    )
    assert _dwelling_metadata(
        "local", "EauChaude", _dwelling_statistic_id("local", "EauChaude")
    )["name"] == (
        "OCEA - local - Warm water consumption"
    )
    meter = _meter(fluid="EauChaude")
    assert _meter_metadata(
        "local", meter, _meter_statistic_id("local", meter)
    )["name"] == (
        f"OCEA - local - {meter.serial_number} - Warm water consumption"
    )
    assert meter.serial_number not in _dwelling_metadata(
        "local", "EauChaude", _dwelling_statistic_id("local", "EauChaude")
    )["name"]


@pytest.mark.usefixtures("real_recorder")
async def test_dwelling_history_backfill_correction_and_restore(
    hass: HomeAssistant,
) -> None:
    """Keep water and heating aggregates correct across restart and cache loss."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{"logementId": "local", "dateDebut": "2024-03-01T00:00:00Z", "dateFin": None}]
    })
    client.get_dwelling_fluids.return_value = ["EauFroide", "EauChaude", CETC_FLUID, "Other"]
    calls: dict[str, int] = {}

    def series(local_id, fluid, payload):
        assert local_id == "local"
        count = calls.get(fluid, 0)
        calls[fluid] = count + 1
        values = [1, 2] if count == 0 else [1.5, 2] if count == 1 else [1.5]
        return OCEAConsumptionSeries.from_api({
            "unite": "kWh" if fluid == CETC_FLUID else "m3",
            "consommations": [
                {"date": f"2024-03-0{index + 1}T00:00:00", "valeur": value,
                 "consentement": True,
                 "type": "ConsommationResponse" if fluid == CETC_FLUID
                 else "ConsommationEauResponse"}
                for index, value in enumerate(values)
            ],
        })

    client.get_dwelling_consumption.side_effect = series
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(OCEAData(totals={}, meters={}))
    with patch(
        "custom_components.ocea_smart_building.history.dt_util.now",
        side_effect=[
            datetime(2024, 3, 3, hour, tzinfo=UTC) for hour in (0, 4, 5, 10)
        ],
    ):
        await OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )._async_sync()
        await async_recorder_block_till_done(hass)
        await OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )._async_sync()
        assert client.get_dwelling_consumption.await_count == 6
        await OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )._async_sync()
        await async_recorder_block_till_done(hass)
        await history_store(hass, entry.entry_id).async_remove()
        await OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )._async_sync()
        await async_recorder_block_till_done(hass)

    assert calls == {"EauFroide": 3, "EauChaude": 3, CETC_FLUID: 3}
    for call in client.get_dwelling_consumption.call_args_list:
        assert call.args[2]["debut"].startswith("2024-03-01")
        assert call.args[2]["granularity"] == "Day"
    ids = {_dwelling_statistic_id("local", fluid) for fluid in calls}
    metadata = await get_instance(hass).async_add_executor_job(
        partial(get_metadata, hass, statistic_ids=ids)
    )
    rows = await get_instance(hass).async_add_executor_job(
        statistics_during_period, hass, datetime(2024, 3, 1, tzinfo=UTC),
        None, ids, "hour", None, {"sum", "state"},
    )
    assert set(metadata) == ids
    for fluid in calls:
        statistic_id = _dwelling_statistic_id("local", fluid)
        assert metadata[statistic_id][1]["unit_of_measurement"] == (
            UnitOfEnergy.KILO_WATT_HOUR if fluid == CETC_FLUID else UnitOfVolume.CUBIC_METERS
        )
        assert metadata[statistic_id][1]["unit_class"] == (
            "energy" if fluid == CETC_FLUID else "volume"
        )
        label = {
            "EauFroide": "Cold water",
            "EauChaude": "Warm water",
            CETC_FLUID: "Heating energy",
        }[fluid]
        assert metadata[statistic_id][1]["name"] == f"OCEA - local - {label} consumption"
        assert [row["sum"] for row in rows[statistic_id]] == pytest.approx([0, 1.5, 3.5])


@pytest.mark.usefixtures("real_recorder")
async def test_dwelling_changed_bound_limits_rechecks_and_preserves_recorded_values(
    hass: HomeAssistant,
) -> None:
    """Constrain requests after the bound changes without deleting old data."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    key = _dwelling_statistic_id("local", "EauFroide")
    await history_store(hass, entry.entry_id).async_save({
        "generation": "generation",
        "meters": {key: {
            "start": "2024-01-01",
            "cursor": "2024-01-02",
            "days": {"2024-01-01": "1"},
            "recheck_cursor": "2024-01-01",
            "next_request": None,
        }},
    })
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{
            "logementId": "local", "dateDebut": "2024-01-01T00:00:00Z", "dateFin": None
        }]
    })
    client.get_dwelling_fluids.return_value = ["EauFroide"]
    empty = OCEAConsumptionSeries.from_api({"unite": "m3", "consommations": []})
    client.get_pds_consumption.return_value = empty
    client.get_dwelling_consumption.side_effect = [
        OCEAConsumptionSeries.from_api({
            "unite": "m3",
            "consommations": [
                {"date": "2024-01-05", "valeur": 2},
                {"date": "2024-01-09", "valeur": 3},
            ],
        }),
        empty, empty, empty, empty, empty,
    ]
    coordinator = _coordinator(hass, client, entry)

    def set_meter(installation: str) -> None:
        meter = _meter(installation)
        coordinator.async_set_updated_data(OCEAData(
            totals={},
            meters={meter.identifier: _build_meter_data(
                meter, {"unite": "m3", "consommations": []}
            )},
        ))

    set_meter("2024-01-05")
    with patch(
        "custom_components.ocea_smart_building.history.dt_util.now",
        side_effect=[
            datetime(2024, 1, 10, tzinfo=UTC),
            datetime(2024, 1, 10, tzinfo=UTC),
            datetime(2024, 1, 17, tzinfo=UTC),
            datetime(2024, 1, 17, tzinfo=UTC),
            datetime(2024, 1, 18, tzinfo=UTC),
            datetime(2024, 1, 18, tzinfo=UTC),
        ],
    ):
        for _ in range(4):
            await OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )._async_sync()
            await async_recorder_block_till_done(hass)
        set_meter("2024-01-03")
        restored = OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )
        await restored._async_sync()
        await async_recorder_block_till_done(hass)
        await history_store(hass, entry.entry_id).async_remove()
        restored = OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )
        await restored._async_sync()
        await async_recorder_block_till_done(hass)

    payloads = [call.args[2] for call in client.get_dwelling_consumption.call_args_list]
    assert [(payload["debut"][:10], payload["fin"][:10]) for payload in payloads] == [
        ("2024-01-05", "2024-01-09"),
        ("2024-01-07", "2024-01-09"),
        ("2024-01-10", "2024-01-16"),
        ("2024-01-05", "2024-01-13"),
        ("2024-01-03", "2024-01-17"),
        ("2024-01-03", "2024-01-17"),
    ]
    assert restored._histories is not None
    history = restored._histories[key]
    assert history.start == date(2024, 1, 1)
    assert _only_period(history).request_floor == date(2024, 1, 3)
    assert history.days == {
        date(2024, 1, 1): Decimal(1),
        date(2024, 1, 5): Decimal(2),
        date(2024, 1, 9): Decimal(3),
    }
    statistic_id = _dwelling_statistic_id("local", "EauFroide")
    rows = await get_instance(hass).async_add_executor_job(
        statistics_during_period, hass, datetime(2024, 1, 1, tzinfo=UTC),
        None, {statistic_id}, "hour", None, {"sum", "state"},
    )
    assert [row["sum"] for row in rows[statistic_id]] == pytest.approx([0, 1, 3, 6])


@pytest.mark.parametrize("cursor", [date(2024, 1, 5), date(2024, 1, 20)])
async def test_meter_installation_correction_preserves_earlier_cached_days(
    hass: HomeAssistant, cursor: date,
) -> None:
    """Keep earlier values and resume from a corrected installation date."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api(
        {"unite": "m3", "consommations": []}
    )
    manager = OCEAHistoryManager(
        hass, client, _coordinator(hass, client, entry), "local", entry.entry_id
    )
    occupation = OccupationPeriod(date(2024, 1, 1), None)
    meter = _meter("2024-01-10")
    key = _meter_statistic_id("local", meter)
    manager._generation = "generation"
    manager._histories = {
        key: MeterHistory(
            start=date(2024, 1, 1),
            days={
                date(2024, 1, 3): Decimal(1),
                date(2024, 1, 10): Decimal(2),
                date(2024, 1, 15): Decimal(3),
            },
            periods={
                _occupation_period_key(occupation): MeterPeriodHistory(
                    start=date(2024, 1, 1),
                    end=None,
                    cursor=cursor,
                    recheck_cursor=date(2024, 1, 1),
                    request_floor=date(2024, 1, 1),
                )
            },
        )
    }

    with patch(
        "custom_components.ocea_smart_building.history.async_add_external_statistics"
    ):
        await manager._async_sync_series(
            "EauFroide",
            (occupation,),
            date(2024, 1, 19),
            datetime(2024, 1, 20, tzinfo=UTC),
            OCEAMeterReading(meter, None, None),
            _meter_statistic_id("local", meter),
        )

    history = manager._histories[key]
    assert history.days == {
        date(2024, 1, 3): Decimal(1),
        date(2024, 1, 10): Decimal(2),
        date(2024, 1, 15): Decimal(3),
    }
    assert history.start == date(2024, 1, 1)
    period = _only_period(history)
    assert period.start == date(2024, 1, 10)
    assert period.cursor >= date(2024, 1, 10)
    assert period.recheck_cursor >= date(2024, 1, 10)
    assert period.request_floor >= date(2024, 1, 10)
    assert client.get_pds_consumption.call_args.args[2]["debut"][:10] >= "2024-01-10"
    _, saved = _load_histories(await manager.store.async_load())
    assert saved[key] == history


@pytest.mark.usefixtures("real_recorder")
async def test_replaced_meter_bounds_requests_and_retains_recorder_rows(
    hass: HomeAssistant,
) -> None:
    """Bound requests while existing Recorder rows remain outside cache reconciliation."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    old_meter = _meter("2024-01-01")
    key = _meter_statistic_id("local", old_meter)
    await history_store(hass, entry.entry_id).async_save({
        "generation": "generation",
        "meters": {key: {
            "start": "2024-01-01",
            "cursor": "2024-01-04",
            "days": {"2024-01-03": "1"},
            "recheck_cursor": "2024-01-01",
            "next_request": None,
        }},
    })
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{
            "logementId": "local", "dateDebut": "2024-01-01T00:00:00Z", "dateFin": None
        }]
    })
    client.get_dwelling_fluids.return_value = []

    def response(local_id, pds_id, payload):
        values = (
            [("2024-01-06", 0.5), ("2024-01-10", 2)]
            if pds_id == "pds-1" else [("2024-01-15", 4)]
        )
        readings = [
            {"date": day, "valeur": value}
            for day, value in values
            if payload["debut"][:10] <= day <= payload["fin"][:10]
        ]
        return OCEAConsumptionSeries.from_api({"unite": "m3", "consommations": readings})

    client.get_pds_consumption.side_effect = response
    coordinator = _coordinator(hass, client, entry)
    replacement = _meter("2024-01-10")
    new_pds = _meter("2024-01-15", pds_id="pds-2")

    def set_meters(*meters: OCEAMeter) -> None:
        coordinator.async_set_updated_data(OCEAData(
            totals={},
            meters={
                meter.identifier: OCEAMeterReading(meter=meter, value=None, latest_date=None)
                for meter in meters
            },
        ))

    set_meters(replacement)
    with patch(
        "custom_components.ocea_smart_building.history.dt_util.now",
        side_effect=[
            datetime(2024, 1, day, tzinfo=UTC) for day in (20, 22, 24)
        ],
    ):
        await OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )._async_sync()
        await async_recorder_block_till_done(hass)
        set_meters(replacement, new_pds)
        await OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )._async_sync()
        await async_recorder_block_till_done(hass)
        set_meters(_meter("2024-01-05"), new_pds)
        await OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )._async_sync()
        await async_recorder_block_till_done(hass)

    calls = client.get_pds_consumption.call_args_list
    assert calls[0].args[2]["debut"].startswith("2024-01-10")
    assert next(call for call in calls if call.args[1] == "pds-2").args[2]["debut"].startswith(
        "2024-01-15"
    )
    assert any(
        call.args[1] == "pds-1" and call.args[2]["debut"].startswith("2024-01-05")
        for call in calls
    )
    old_id = _meter_statistic_id("local", old_meter)
    new_id = _meter_statistic_id("local", new_pds)
    assert old_id == _meter_statistic_id("local", replacement)
    assert old_id != new_id
    rows = await get_instance(hass).async_add_executor_job(
        statistics_during_period, hass, datetime(2024, 1, 1, tzinfo=UTC),
        None, {old_id, new_id}, "hour", None, {"sum", "state"},
    )
    assert [row["sum"] for row in rows[old_id]] == [0, 1, 1.5, 3.5]
    assert [row["sum"] for row in rows[new_id]] == [0, 4]


@pytest.mark.parametrize("kind", ["dwelling", "meter"])
async def test_history_rejects_response_before_requested_floor(
    hass: HomeAssistant, kind: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Reject an out-of-range response without advancing or publishing it."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{
            "logementId": "local", "dateDebut": "2024-01-01T00:00:00Z", "dateFin": None
        }]
    })
    client.get_dwelling_fluids.return_value = ["EauFroide"] if kind == "dwelling" else []
    response = OCEAConsumptionSeries.from_api({
        "unite": "m3", "consommations": [{"date": "2024-01-04", "valeur": 1}]
    })
    client.get_dwelling_consumption.return_value = response
    client.get_pds_consumption.return_value = response
    meter = _meter("2024-01-05")
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(OCEAData(
        totals={},
        meters={meter.identifier: OCEAMeterReading(meter=meter, value=None, latest_date=None)},
    ))
    synchronizer = OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )
    client.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({
        "unite": "m3",
        "consommations": [{"date": "2024-03-10", "valeur": 0.3}],
    })
    with (
        patch(
            "custom_components.ocea_smart_building.history.dt_util.now",
            return_value=datetime(2024, 2, 1, tzinfo=UTC),
        ),
        patch("custom_components.ocea_smart_building.history.async_add_external_statistics") as add,
    ):
        await synchronizer._async_sync()
    key = _meter_statistic_id("local", meter) if kind == "meter" else _dwelling_statistic_id(
        "local", "EauFroide"
    )
    assert synchronizer._histories is not None
    period = _only_period(synchronizer._histories[key])
    assert period.cursor == date(2024, 1, 5)
    assert period.retry_count == 1
    assert not synchronizer._histories[key].days
    assert "outside the requested period" in caplog.text
    add.assert_not_called()


async def test_dwelling_cetc_rejects_non_energy_unit(hass: HomeAssistant) -> None:
    """Do not publish heating values with an incompatible unit."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{"logementId": "local", "dateDebut": "2024-03-01T00:00:00Z", "dateFin": None}]
    })
    client.get_dwelling_fluids.return_value = [CETC_FLUID]
    client.get_dwelling_consumption.return_value = OCEAConsumptionSeries.from_api({
        "unite": "m3", "consommations": [{"date": "2024-03-01", "valeur": 1}]
    })
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(OCEAData(totals={}, meters={}))
    synchronizer = OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )
    with (
        patch(
            "custom_components.ocea_smart_building.history.dt_util.now",
            return_value=datetime(2024, 3, 2, tzinfo=UTC),
        ),
        patch("custom_components.ocea_smart_building.history.async_add_external_statistics") as add,
    ):
        await synchronizer._async_sync()
    client.get_dwelling_consumption.assert_awaited_once()
    add.assert_not_called()
    assert synchronizer._histories is not None
    cetc_history = synchronizer._histories[_dwelling_statistic_id("local", CETC_FLUID)]
    assert _only_period(cetc_history).cursor == date(2024, 3, 1)


async def test_dwelling_uses_supported_pds_fluids(hass: HomeAssistant) -> None:
    """A newly supported PDS fluid is also discovered for dwelling statistics."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{"logementId": "local", "dateDebut": "2024-03-01T00:00:00Z", "dateFin": None}]
    })
    client.get_dwelling_fluids.return_value = ["FutureWater"]
    client.get_dwelling_consumption.return_value = OCEAConsumptionSeries.from_api({
        "unite": "m3", "consommations": [{"date": "2024-03-01", "valeur": 1}]
    })
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(OCEAData(totals={}, meters={}))
    with (
        patch.dict(PDS_FLUID_METADATA, {"FutureWater": PDS_FLUID_METADATA["EauFroide"]}),
        patch(
            "custom_components.ocea_smart_building.history.dt_util.now",
            return_value=datetime(2024, 3, 2, tzinfo=UTC),
        ),
        patch("custom_components.ocea_smart_building.history.async_add_external_statistics") as add,
    ):
        await OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )._async_sync()
        assert add.call_args.args[1]["statistic_id"] == _dwelling_statistic_id(
            "local", "FutureWater"
        )
    client.get_dwelling_consumption.assert_awaited_once()


@pytest.mark.parametrize(
    "bad_response",
    [
        {"unite": "kWh", "consommations": []},
        {"unite": "m3", "consommations": [
            {"date": "2024-03-01", "valeur": 1, "consentement": False}
        ]},
        {"unite": "m3", "consommations": [
            {"date": "2024-02-29", "valeur": 1}
        ]},
    ],
)
async def test_invalid_dwelling_period_does_not_block_other_fluid(
    hass: HomeAssistant, bad_response: dict[str, object]
) -> None:
    """Reject invalid periods without advancing their cursor or blocking another series."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{"logementId": "local", "dateDebut": "2024-03-01T00:00:00Z", "dateFin": None}]
    })
    client.get_dwelling_fluids.return_value = ["EauChaude", "EauFroide"]
    client.get_dwelling_consumption.side_effect = [
        OCEAConsumptionSeries.from_api(bad_response),
        OCEAConsumptionSeries.from_api({
            "unite": "m3", "consommations": [{"date": "2024-03-01", "valeur": 2}]
        }),
    ]
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(OCEAData(totals={}, meters={}))
    synchronizer = OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )
    with (
        patch(
            "custom_components.ocea_smart_building.history.dt_util.now",
            return_value=datetime(2024, 3, 2, tzinfo=UTC),
        ),
        patch("custom_components.ocea_smart_building.history.async_add_external_statistics") as add,
    ):
        await synchronizer._async_sync()
    assert synchronizer._histories is not None
    hot_history = synchronizer._histories[_dwelling_statistic_id("local", "EauChaude")]
    assert _only_period(hot_history).cursor == date(2024, 3, 1)
    add.assert_called_once()
    assert add.call_args.args[1]["statistic_id"] == _dwelling_statistic_id("local", "EauFroide")


async def test_dwelling_backfill_requests_calendar_years_across_restarts(
    hass: HomeAssistant,
) -> None:
    """Continue annual backfill at the next calendar boundary after restart."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{"logementId": "local", "dateDebut": "2023-10-01T00:00:00Z", "dateFin": None}]
    })
    client.get_dwelling_fluids.return_value = ["EauFroide"]
    client.get_dwelling_consumption.return_value = OCEAConsumptionSeries.from_api({
        "unite": "m3", "consommations": []
    })
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(OCEAData(totals={}, meters={}))
    with (
        patch(
            "custom_components.ocea_smart_building.history.dt_util.now",
            side_effect=[
                datetime(2024, 12, 31, tzinfo=UTC),
                datetime(2025, 1, 3, tzinfo=UTC),
                datetime(2025, 1, 4, tzinfo=UTC),
            ],
        ),
        patch("custom_components.ocea_smart_building.history.async_add_external_statistics"),
    ):
        for _ in range(3):
            await OCEAHistoryManager(
                hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
            )._async_sync()
    payloads = [call.args[2] for call in client.get_dwelling_consumption.call_args_list]
    assert [(payload["debut"][:10], payload["fin"][:10]) for payload in payloads] == [
        ("2023-10-01", "2023-12-31"),
        ("2024-01-01", "2024-12-31"),
        ("2025-01-01", "2025-01-03"),
    ]


async def test_old_history_recheck_uses_calendar_periods(hass: HomeAssistant) -> None:
    """Recheck old data using the same calendar boundaries as the backfill."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    meter = _meter("2024-01-01")
    key = _meter_statistic_id("local", meter)
    period_key = _occupation_period_key(OccupationPeriod(date(2024, 1, 1), None))
    await history_store(hass, entry.entry_id).async_save({
        "generation": "generation",
        "meters": {
            key: {
                "start": "2024-01-01",
                "days": {},
                "periods": {
                    period_key: {
                        "start": "2024-01-01",
                        "end": None,
                        "cursor": "2025-06-14",
                        "recheck_cursor": "2024-01-01",
                        "last_old_recheck": "2025-06-01",
                        "request_floor": "2024-01-01",
                    },
                },
            }
        },
    })
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{
            "logementId": "local",
            "dateDebut": "2024-01-01T00:00:00Z",
            "dateFin": None,
        }]
    })
    client.get_dwelling_fluids.return_value = []
    client.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({
        "unite": "m3",
        "consommations": [],
    })
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(
        OCEAData(
            totals={},
            meters={
                meter.identifier: _build_meter_data(
                    meter, {"unite": "m3", "consommations": []}
                )
            },
        )
    )
    with (
        patch(
            "custom_components.ocea_smart_building.history.dt_util.now",
            return_value=datetime(2025, 6, 15, tzinfo=UTC),
        ),
        patch("custom_components.ocea_smart_building.history.async_add_external_statistics"),
    ):
        synchronizer = OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )
        await synchronizer._async_sync()

    payload = client.get_pds_consumption.call_args.args[2]
    assert (payload["debut"][:10], payload["fin"][:10]) == (
        "2024-01-01",
        "2024-12-31",
    )
    assert synchronizer._histories is not None
    period = _only_period(synchronizer._histories[key])
    assert period.cursor == date(2025, 6, 14)
    assert period.last_old_recheck == date(2025, 6, 14)


@pytest.mark.parametrize(
    ("installation", "now", "expected_ranges", "expected_cursor", "expected_chunk"),
    [
        (
            "2024-01-03",
            datetime(2024, 4, 15, tzinfo=UTC),
            [
                ("2024-01-03", "2024-04-14"),
                ("2024-01-03", "2024-02-22"),
                ("2024-02-23", "2024-04-13"),
            ],
            date(2024, 4, 14),
            51,
        ),
        (
            "2024-01-01",
            datetime(2025, 6, 15, tzinfo=UTC),
            [
                ("2024-01-01", "2024-12-31"),
                ("2024-01-01", "2024-07-01"),
                ("2024-07-02", "2024-12-31"),
            ],
            date(2025, 1, 1),
            183,
        ),
    ],
)
async def test_backfill_splits_a_range_rejected_for_size(
    hass: HomeAssistant,
    installation: str,
    now: datetime,
    expected_ranges: list[tuple[str, str]],
    expected_cursor: date,
    expected_chunk: int,
) -> None:
    """Retry a 413 period with a smaller persisted range."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{
            "logementId": "local",
            "dateDebut": "2024-01-01T00:00:00Z",
            "dateFin": None,
        }]
    })
    client.get_pds_consumption.side_effect = [
        OCEAApiError("request too large", status=413),
        OCEAConsumptionSeries.from_api({
            "unite": "m3",
            "consommations": [{"date": "2024-01-03", "valeur": 0.1}],
        }),
        OCEAConsumptionSeries.from_api({"unite": "m3", "consommations": []}),
    ]
    meter = _meter(installation)
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(
        OCEAData(
            totals={},
            meters={
                meter.identifier: _build_meter_data(
                    meter, {"unite": "m3", "consommations": []}
                )
            },
        )
    )
    with (
        patch(
            "custom_components.ocea_smart_building.history.dt_util.now",
            return_value=now,
        ),
        patch("custom_components.ocea_smart_building.history.async_add_external_statistics"),
    ):
        synchronizer = OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )
        await synchronizer._async_sync()
        restarted = OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )
        await restarted._async_sync()

    requests = [call.args[2] for call in client.get_pds_consumption.call_args_list]
    assert [(request["debut"][:10], request["fin"][:10]) for request in requests] == (
        expected_ranges
    )
    assert restarted._histories is not None
    history = restarted._histories[_meter_statistic_id("local", meter)]
    period = _only_period(history)
    assert period.cursor == expected_cursor
    assert period.chunk_days == expected_chunk
    assert history.days[date(2024, 1, 3)] == Decimal("0.1")


async def test_history_requests_respect_concurrency_limit(hass: HomeAssistant) -> None:
    """Run no more than the configured number of history requests at once."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{
            "logementId": "local",
            "dateDebut": "2024-01-01T00:00:00Z",
            "dateFin": None,
        }]
    })
    client.get_dwelling_fluids.return_value = ["EauFroide"]
    active = 0
    maximum_active = 0
    first_batch_started = asyncio.Event()
    release_requests = asyncio.Event()

    async def request(*args: object) -> OCEAConsumptionSeries:
        nonlocal active, maximum_active
        active += 1
        maximum_active = max(maximum_active, active)
        if active == 3:
            first_batch_started.set()
        await release_requests.wait()
        active -= 1
        return OCEAConsumptionSeries.from_api({"unite": "m3", "consommations": []})

    client.get_pds_consumption.side_effect = request
    client.get_dwelling_consumption.side_effect = request
    meters = [_meter(pds_id=f"pds-{index}") for index in range(4)]
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(
        OCEAData(
            totals={},
            meters={
                meter.identifier: _build_meter_data(
                    meter, {"unite": "m3", "consommations": []}
                )
                for meter in meters
            },
        )
    )
    synchronizer = OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )
    with patch(
        "custom_components.ocea_smart_building.history.dt_util.now",
        return_value=datetime(2024, 3, 2, tzinfo=UTC),
    ):
        sync_task = asyncio.create_task(synchronizer._async_sync())
        try:
            await asyncio.wait_for(first_batch_started.wait(), timeout=1)
            assert active == maximum_active == 3
        finally:
            release_requests.set()
        await sync_task

    assert maximum_active == 3


@pytest.mark.parametrize(
    "response",
    [
        {"unite": "litres", "consommations": []},
        {"unite": "m3"},
        {
            "unite": "m3",
            "consommations": [
                {"date": "2024-01-03", "valeur": 1},
                {"date": "2024-01-03", "valeur": 1, "type": 123},
            ],
        },
        {
            "unite": "m3",
            "consommations": [
                {"date": "2024-01-03", "valeur": 1},
                {"date": "2024-01-04", "valeur": 1, "consentement": False, "type": 123},
            ],
        },
    ],
)
def test_reject_invalid_history_response(response: dict[str, object]) -> None:
    with pytest.raises(OCEAApiError):
        _parse_daily_response(OCEAConsumptionSeries.from_api(response), "m3")


def test_history_uses_paris_day_for_typed_timestamps() -> None:
    """A timestamp crossing midnight is assigned to its OCEA calendar day."""
    series = OCEAConsumptionSeries.from_api({
        "unite": "m3",
        "consommations": [{"date": "2024-03-01T23:30:00Z", "valeur": "0,2"}],
    })
    assert _parse_daily_response(series, "m3") == (
        (OCEADailyConsumption(date(2024, 3, 2), Decimal("0.2")),),
        True,
    )


@pytest.mark.parametrize(
    "invalid",
    [
        {"date": "2024-01-04"},
        {"date": "invalid", "valeur": 1},
        {"date": "2024-01-04", "valeur": -1},
        {"date": "2024-01-04", "valeur": "NaN"},
        {"date": "2024-01-04", "valeur": 1, "consentement": "invalid"},
    ],
)
def test_history_isolates_invalid_readings(invalid: dict[str, object]) -> None:
    series = OCEAConsumptionSeries.from_api({
        "unite": "m3",
        "consommations": [{"date": "2024-01-03", "valeur": 0.2}, invalid],
    })
    assert _parse_daily_response(series, "m3") == (
        (OCEADailyConsumption(date(2024, 1, 3), Decimal("0.2")),),
        False,
    )


def test_invalid_reading_outside_period_rejects_response() -> None:
    series = OCEAConsumptionSeries.from_api({
        "unite": "m3",
        "consommations": [
            {"date": "2024-01-03", "valeur": 0.2},
            {"date": "2024-01-02", "valeur": "invalid"},
        ],
    })
    with pytest.raises(OCEAApiError, match="outside the requested period"):
        _parse_daily_response(series, "m3", (date(2024, 1, 3), date(2024, 1, 5)))


def test_invalid_partial_series_is_not_reused_for_history() -> None:
    """Partial totals remain available but cannot advance the history cursor."""
    reading = _build_meter_data(_meter(), {
        "unite": "m3",
        "consommations": [
            {"date": "2024-03-01", "valeur": "0,2"},
            {"date": "2024-03-02", "valeur": "invalid"},
        ],
    })
    assert reading.value == Decimal("0.2")
    assert reading.daily_consumptions is None


@pytest.mark.parametrize("stage", ["discovery", "reading"])
async def test_history_authentication_failure_starts_account_reauth(
    hass: HomeAssistant, stage: str
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{
            "logementId": "local", "dateDebut": "2024-01-01T00:00:00Z", "dateFin": None
        }],
    })
    client.get_dwelling_fluids.return_value = []
    meter = _meter()
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(OCEAData(
        totals={}, meters={meter.identifier: OCEAMeterReading(meter, None, None)}
    ))
    if stage == "discovery":
        client.get_resident.side_effect = OCEAAuthError("authentication failed")
    else:
        client.get_pds_consumption.side_effect = OCEAAuthError("authentication failed")
    manager = OCEAHistoryManager(hass, client, coordinator, "local", entry.entry_id)
    with (
        patch.object(type(entry), "async_start_reauth_if_available") as reauth,
        patch(
            "custom_components.ocea_smart_building.history.dt_util.now",
            return_value=datetime(2024, 3, 12, tzinfo=UTC),
        ),
    ):
        await manager._async_sync()
    reauth.assert_called_once_with(hass)


async def test_partial_history_response_does_not_advance_cursor(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{
            "logementId": "local", "dateDebut": "2024-01-01T00:00:00Z", "dateFin": None
        }],
    })
    client.get_dwelling_fluids.return_value = []
    series = OCEAConsumptionSeries.from_api({
        "unite": "m3",
        "consommations": [
            {"date": "2024-01-03", "valeur": 0.2},
            {"date": "2024-01-04", "valeur": 0.3, "consentement": "invalid"},
        ],
    })
    assert not series.complete and len(series.items) == 1
    client.get_pds_consumption.return_value = series
    meter = _meter()
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(OCEAData(
        totals={}, meters={meter.identifier: OCEAMeterReading(meter, None, None)}
    ))
    manager = OCEAHistoryManager(hass, client, coordinator, "local", entry.entry_id)
    with (
        patch(
            "custom_components.ocea_smart_building.history.dt_util.now",
            return_value=datetime(2024, 3, 12, tzinfo=UTC),
        ),
        patch("custom_components.ocea_smart_building.history.async_add_external_statistics") as add,
    ):
        await manager._async_sync()
    history = manager._histories[_meter_statistic_id("local", meter)]
    period = _only_period(history)
    assert period.cursor == date(2024, 1, 3)
    assert history.days == {date(2024, 1, 3): Decimal("0.2")}
    assert period.retry_count == 1
    assert period.next_request == datetime(2024, 3, 12, 0, 1, tzinfo=UTC)
    saved = await manager.store.async_load()
    assert saved is not None
    statistic_id = _meter_statistic_id("local", meter)
    assert set(saved["meters"]) == {statistic_id}
    assert set(manager._histories) == {statistic_id}
    assert saved["meters"][statistic_id]["days"] == {
        "2024-01-03": "0.2"
    }
    assert add.call_args.args[1]["statistic_id"] == statistic_id
    add.assert_called_once()


async def test_partial_old_history_does_not_advance_recheck_cursor(
    hass: HomeAssistant,
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({
        "unite": "m3",
        "consommations": [
            {"date": "2024-01-03", "valeur": 0.2},
            {"date": "2024-01-04", "valeur": "invalid"},
        ],
    })
    meter = _meter()
    coordinator = _coordinator(hass, client, entry)
    manager = OCEAHistoryManager(hass, client, coordinator, "local", entry.entry_id)
    key = _meter_statistic_id("local", meter)
    occupation = OccupationPeriod(date(2024, 1, 1), None)
    period_key = _occupation_period_key(occupation)
    manager._generation = "generation"
    manager._histories = {
        key: MeterHistory(
            start=date(2024, 1, 3),
            days={date(2024, 1, 3): Decimal("0.2")},
            periods={
                period_key: MeterPeriodHistory(
                    start=date(2024, 1, 3),
                    end=None,
                    cursor=date(2024, 3, 12),
                    recheck_cursor=date(2024, 1, 3),
                    last_old_recheck=date(2024, 3, 1),
                )
            },
        )
    }
    now = datetime(2024, 3, 12, tzinfo=UTC)
    with patch("custom_components.ocea_smart_building.history.async_add_external_statistics"):
        await manager._async_sync_series(
            "EauFroide", (occupation,), date(2024, 3, 11), now,
            OCEAMeterReading(meter, None, None),
            _meter_statistic_id("local", meter),
        )
    history = manager._histories[key]
    assert history.days == {date(2024, 1, 3): Decimal("0.2")}


@pytest.mark.parametrize("anomaly", ["consent", "duplicate"])
async def test_history_global_validation_rejects_all_readings(
    hass: HomeAssistant, anomaly: str
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{
            "logementId": "local", "dateDebut": "2024-01-01T00:00:00Z", "dateFin": None
        }],
    })
    client.get_dwelling_fluids.return_value = []
    second = (
        {"date": "2024-01-04", "valeur": 0.3, "consentement": False, "type": 123}
        if anomaly == "consent"
        else {"date": "2024-01-03", "valeur": 0.3, "type": 123}
    )
    client.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({
        "unite": "m3",
        "consommations": [{"date": "2024-01-03", "valeur": 0.2}, second],
    })
    meter = _meter()
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(OCEAData(
        totals={}, meters={meter.identifier: OCEAMeterReading(meter, None, None)}
    ))
    manager = OCEAHistoryManager(hass, client, coordinator, "local", entry.entry_id)
    with (
        patch(
            "custom_components.ocea_smart_building.history.dt_util.now",
            return_value=datetime(2024, 3, 12, tzinfo=UTC),
        ),
        patch("custom_components.ocea_smart_building.history.async_add_external_statistics") as add,
    ):
        await manager._async_sync()
    history = manager._histories[_meter_statistic_id("local", meter)]
    assert history.days == {}
    period = _only_period(history)
    assert period.cursor == date(2024, 1, 3)
    assert period.next_request is not None
    add.assert_not_called()


@pytest.mark.usefixtures("real_recorder")
async def test_partial_history_retry_is_idempotent_and_series_are_independent(
    hass: HomeAssistant,
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{
            "logementId": "local", "dateDebut": "2024-01-01T00:00:00Z", "dateFin": None
        }],
    })
    client.get_dwelling_fluids.return_value = []
    partial = OCEAConsumptionSeries.from_api({
        "unite": "m3",
        "consommations": [
            {"date": "2024-01-03", "valeur": 0.2},
            {"date": "2024-01-04", "valeur": "invalid"},
            {"date": "2024-01-05", "valeur": 0.4},
        ],
    })
    complete = OCEAConsumptionSeries.from_api({
        "unite": "m3",
        "consommations": [
            {"date": "2024-01-03", "valeur": 0.2},
            {"date": "2024-01-04", "valeur": 0.3},
            {"date": "2024-01-05", "valeur": 0.4},
        ],
    })
    partial_responses = iter((partial, partial, complete))
    first, second = _meter(), _meter(pds_id="pds-2")

    async def get_consumption(local_id: str, pds_id: str, payload: object) -> OCEAConsumptionSeries:
        if pds_id == first.identifier:
            return next(partial_responses)
        return OCEAConsumptionSeries.from_api({"unite": "m3", "consommations": []})

    client.get_pds_consumption.side_effect = get_consumption
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(OCEAData(
        totals={},
        meters={meter.identifier: OCEAMeterReading(meter, None, None) for meter in (first, second)},
    ))
    manager = OCEAHistoryManager(hass, client, coordinator, "local", entry.entry_id)
    now = datetime(2024, 3, 12, tzinfo=UTC)
    with patch(
        "custom_components.ocea_smart_building.history.dt_util.now",
        side_effect=[now, now + timedelta(minutes=1), now + timedelta(minutes=3)],
    ):
        await manager._async_sync()
        await async_recorder_block_till_done(hass)
        first_history = manager._histories[_meter_statistic_id("local", first)]
        second_history = manager._histories[_meter_statistic_id("local", second)]
        assert first_history.days == {
            date(2024, 1, 3): Decimal("0.2"), date(2024, 1, 5): Decimal("0.4")
        }
        assert _only_period(first_history).cursor == date(2024, 1, 3)
        assert _only_period(second_history).cursor == date(2024, 3, 12)
        await manager._async_sync()
        await async_recorder_block_till_done(hass)
        assert manager._histories[_meter_statistic_id("local", first)].days == first_history.days
        assert (
            _only_period(manager._histories[_meter_statistic_id("local", first)]).cursor
            == _only_period(first_history).cursor
        )
        await manager._async_sync()
        await async_recorder_block_till_done(hass)

    first_history = manager._histories[_meter_statistic_id("local", first)]
    assert first_history.days == {
        date(2024, 1, 3): Decimal("0.2"),
        date(2024, 1, 4): Decimal("0.3"),
        date(2024, 1, 5): Decimal("0.4"),
    }
    first_period = _only_period(first_history)
    assert first_period.cursor == date(2024, 3, 12)
    assert first_period.retry_count == 0
    assert first_period.next_request is None
    requests = [call.args[2] for call in client.get_pds_consumption.call_args_list
                if call.args[1] == first.identifier]
    assert len(requests) == 3 and requests[0] == requests[1] == requests[2]
    statistic_id = _meter_statistic_id("local", first)
    rows = await get_instance(hass).async_add_executor_job(
        statistics_during_period, hass, datetime(2024, 1, 2, tzinfo=UTC),
        None, {statistic_id}, "hour", None, {"sum", "state"},
    )
    records = rows[statistic_id]
    assert [row["state"] for row in records] == pytest.approx([0, 0.2, 0.3, 0.4])
    assert [row["sum"] for row in records] == pytest.approx([0, 0.2, 0.5, 0.9])


def test_daily_statistics_use_ocea_time_zone_across_dst() -> None:
    records = _daily_statistics(
        date(2024, 3, 30),
        {date(2024, 3, 30): Decimal("0.1"), date(2024, 3, 31): Decimal("0.2")},
    )
    assert records[1]["start"] == datetime(2024, 3, 30, 22, tzinfo=UTC)
    assert records[2]["start"] == datetime(2024, 3, 31, 21, tzinfo=UTC)
    assert records[2]["sum"] == pytest.approx(0.3)


def test_daily_statistics_use_last_hour_across_winter_time_change() -> None:
    records = _daily_statistics(
        date(2024, 10, 26),
        {date(2024, 10, 26): Decimal("0.1"), date(2024, 10, 27): Decimal("0.2")},
    )
    assert records[1]["start"] == datetime(2024, 10, 26, 21, tzinfo=UTC)
    assert records[2]["start"] == datetime(2024, 10, 27, 22, tzinfo=UTC)
    assert (records[2]["start"] - records[1]["start"]).total_seconds() == 25 * 3600


@pytest.mark.usefixtures("real_recorder")
@pytest.mark.parametrize(
    ("first_day", "expected_hours"),
    [
        (
            date(2024, 3, 30),
            [datetime(2024, 3, 30, 22, tzinfo=UTC),
             datetime(2024, 3, 31, 21, tzinfo=UTC),
             datetime(2024, 4, 1, 21, tzinfo=UTC)],
        ),
        (
            date(2024, 10, 26),
            [datetime(2024, 10, 26, 21, tzinfo=UTC),
             datetime(2024, 10, 27, 22, tzinfo=UTC),
             datetime(2024, 10, 28, 22, tzinfo=UTC)],
        ),
        (
            date(2024, 12, 31),
            [datetime(2024, 12, 31, 22, tzinfo=UTC),
             datetime(2025, 1, 1, 22, tzinfo=UTC),
             datetime(2025, 1, 2, 22, tzinfo=UTC)],
        ),
    ],
)
async def test_calendar_boundaries_recorder_correction_and_cache_restore(
    hass: HomeAssistant, first_day: date, expected_hours: list[datetime]
) -> None:
    """Keep Paris daily statistics and corrected sums through cache loss."""
    await hass.config.async_set_time_zone("America/Los_Angeles")
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{
            "logementId": "local",
            "dateDebut": f"{first_day.isoformat()}T00:00:00+01:00",
            "dateFin": None,
        }]
    })
    client.get_dwelling_fluids.return_value = ["EauFroide"]
    days = [first_day + timedelta(days=index) for index in range(3)]
    response_count = 0

    def response(local_id, fluid, payload) -> OCEAConsumptionSeries:
        nonlocal response_count
        values = [1, 2, 3] if response_count == 0 else [1.5, 2, 3]
        response_count += 1
        request_start = date.fromisoformat(payload["debut"][:10])
        request_end = date.fromisoformat(payload["fin"][:10])
        return OCEAConsumptionSeries.from_api({
            "unite": "m3",
            "consommations": [
                {"date": day.isoformat(), "valeur": value}
                for day, value in zip(days, values, strict=True)
                if request_start <= day <= request_end
            ],
        })

    client.get_dwelling_consumption.side_effect = response
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(OCEAData(totals={}, meters={}))
    current_day = first_day + timedelta(days=3)
    now = datetime.combine(current_day, datetime.min.time(), tzinfo=UTC)
    synchronizer = OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )
    with patch(
        "custom_components.ocea_smart_building.history.dt_util.now",
        side_effect=[now, now + timedelta(hours=5), now + timedelta(hours=10)],
    ):
        await synchronizer._async_sync()
        await async_recorder_block_till_done(hass)
        await synchronizer._async_sync()
        await async_recorder_block_till_done(hass)
        await history_store(hass, entry.entry_id).async_remove()
        restored = OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )
        await restored._async_sync()
        await async_recorder_block_till_done(hass)

    payloads = [call.args[2] for call in client.get_dwelling_consumption.call_args_list]
    requested_ranges = [
        (date.fromisoformat(payload["debut"][:10]), date.fromisoformat(payload["fin"][:10]))
        for payload in payloads
    ]
    expected_ranges = (
        [(days[0], days[0]), (days[0], days[2]), (days[0], days[2])]
        if first_day == date(2024, 12, 31)
        else [(days[0], days[2])] * 3
    )
    assert requested_ranges == expected_ranges
    statistic_id = _dwelling_statistic_id("local", "EauFroide")
    assert restored._histories is not None
    history = restored._histories[_dwelling_statistic_id("local", "EauFroide")]
    assert history.days == dict(zip(days, map(Decimal, ("1.5", "2", "3")), strict=True))
    rows = await get_instance(hass).async_add_executor_job(
        statistics_during_period, hass, expected_hours[0] - timedelta(hours=2),
        None, {statistic_id}, "hour", None, {"sum", "state"},
    )
    assert set(rows) == {statistic_id}
    records = rows[statistic_id]
    assert [row["start"] for row in records] == [
        (expected_hours[0] - timedelta(hours=1)).timestamp(),
        *(hour.timestamp() for hour in expected_hours),
    ]
    assert [row["state"] for row in records] == pytest.approx([0, 1.5, 2, 3])
    assert [row["sum"] for row in records] == pytest.approx([0, 1.5, 3.5, 6.5])


@pytest.mark.usefixtures("real_recorder")
async def test_earlier_occupation_keeps_initial_statistics_consistent(
    hass: HomeAssistant,
) -> None:
    """Recalculate previously published initial rows through multiple backfill passes."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_dwelling_fluids.return_value = ["EauFroide"]
    current = {
        "logementId": "local",
        "dateDebut": "2025-01-01T00:00:00Z",
        "dateFin": None,
    }
    older = {
        "logementId": "local",
        "dateDebut": "2023-01-01T00:00:00Z",
        "dateFin": "2024-12-30T00:00:00Z",
    }

    def resident(*occupations: dict[str, object]) -> OCEAResident:
        return OCEAResident.from_api({
            "resident": {"id": "resident-id"},
            "occupations": list(occupations),
        })

    client.get_resident.return_value = resident(current)
    values = {
        date(2023, 6, 1): 1,
        date(2024, 6, 1): 1,
        date(2025, 1, 2): 1,
    }

    def response(local_id: str, fluid: str, payload: OCEAConsumptionRequest):
        start = date.fromisoformat(payload["debut"][:10])
        end = date.fromisoformat(payload["fin"][:10])
        return OCEAConsumptionSeries.from_api({
            "unite": "m3",
            "consommations": [
                {"date": day.isoformat(), "valeur": value}
                for day, value in values.items()
                if start <= day <= end
            ],
        })

    client.get_dwelling_consumption.side_effect = response
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(OCEAData(totals={}, meters={}))
    statistic_id = _dwelling_statistic_id("local", "EauFroide")
    manager = OCEAHistoryManager(hass, client, coordinator, "local", entry.entry_id)

    async def sums() -> list[float]:
        await async_recorder_block_till_done(hass)
        rows = await get_instance(hass).async_add_executor_job(
            statistics_during_period, hass, datetime(2023, 1, 1, tzinfo=UTC),
            None, {statistic_id}, "hour", None, {"sum", "state"},
        )
        return [row["sum"] for row in rows[statistic_id]]

    with patch(
        "custom_components.ocea_smart_building.history.dt_util.now",
        return_value=datetime(2025, 1, 4, tzinfo=UTC),
    ):
        await manager._async_sync()
        assert await sums() == [0, 1]

        client.get_resident.return_value = resident(older, current)
        manager = OCEAHistoryManager(hass, client, coordinator, "local", entry.entry_id)
        await manager._async_sync()
        assert await sums() == [1, 1, 2]

        manager = OCEAHistoryManager(hass, client, coordinator, "local", entry.entry_id)
        await manager._async_sync()
        assert await sums() == [1, 2, 2, 3]

    values[date(2023, 6, 1)] = 2
    with patch(
        "custom_components.ocea_smart_building.history.dt_util.now",
        return_value=datetime(2025, 1, 12, tzinfo=UTC),
    ):
        await manager._async_sync()
        assert await sums() == [2, 3, 3, 4]
        await history_store(hass, entry.entry_id).async_remove()
        manager = OCEAHistoryManager(hass, client, coordinator, "local", entry.entry_id)
        await manager._async_sync()
        await manager._async_sync()
        assert await sums() == [2, 3, 3, 4]


@pytest.mark.parametrize("end", [None, date(2024, 12, 31), date(2024, 1, 5)])
async def test_daily_sync_rechecks_old_values_for_each_occupation(
    hass: HomeAssistant, end: date | None,
) -> None:
    """Weekly rechecks reach old readings for open, active and ended periods."""
    manager = _history_manager(hass)
    manager._generation = "generation"
    period = OccupationPeriod(date(2024, 1, 1), end)
    statistic_id = _dwelling_statistic_id("local", "EauFroide")
    manager._histories = {statistic_id: MeterHistory(period.start)}
    value = 1

    def response(local_id: str, fluid: str, payload: OCEAConsumptionRequest):
        start = date.fromisoformat(payload["debut"][:10])
        finish = date.fromisoformat(payload["fin"][:10])
        items = [
            {"date": day.isoformat(), "valeur": value}
            for day in (date(2024, 1, 2), date(2024, 1, 4))
            if start <= day <= finish
        ]
        return OCEAConsumptionSeries.from_api({"unite": "m3", "consommations": items})

    manager.client.get_dwelling_consumption.side_effect = response
    for offset in range(8):
        last_day = date(2024, 1, 5) + timedelta(days=offset)
        await manager._async_sync_series_period(
            "EauFroide", period, last_day,
            datetime(2024, 1, 6, tzinfo=UTC) + timedelta(days=offset),
            None, statistic_id,
        )
        value = 2
        if offset == 1 and (end is None or end > last_day):
            assert manager._histories[statistic_id].days[date(2024, 1, 4)] == Decimal(2)

    history = manager._histories[statistic_id]
    assert history.days[date(2024, 1, 2)] == Decimal(2)
    assert history.days[date(2024, 1, 4)] == Decimal(2)
    assert _only_period(history).last_old_recheck == date(2024, 1, 12)
    if end is not None:
        assert all(
            date.fromisoformat(call.args[2]["fin"][:10]) <= end
            for call in manager.client.get_dwelling_consumption.await_args_list
        )


@pytest.mark.parametrize("kind", ["recent", "older"])
@pytest.mark.parametrize("failure", ["error", "incomplete"])
async def test_failed_recheck_retries_same_range_after_restart(
    hass: HomeAssistant, kind: str, failure: str,
) -> None:
    """Persist failed rechecks and retry them on time without moving their cursor."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    client = AsyncMock(spec=OCEAApiClient)
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(OCEAData(totals={}, meters={}))
    manager = OCEAHistoryManager(hass, client, coordinator, "local", entry.entry_id)
    manager._generation = "generation"
    occupation = OccupationPeriod(
        date(2024, 1, 1), date(2024, 2, 1) if kind == "older" else None
    )
    statistic_id = _dwelling_statistic_id("local", "EauFroide")
    manager._histories = {
        statistic_id: MeterHistory(
            occupation.start,
            {date(2024, 1, 31): Decimal(1)},
            {
                _occupation_period_key(occupation): MeterPeriodHistory(
                    occupation.start, occupation.end,
                    date(2024, 2, 2) if kind == "older" else date(2024, 3, 11),
                    recheck_cursor=occupation.start,
                    last_old_recheck=date(2024, 3, 1) if kind == "older" else date(2024, 3, 10),
                )
            },
        )
    }
    bad = (
        OCEAApiError("temporary")
        if failure == "error"
        else OCEAConsumptionSeries.from_api({
            "unite": "m3",
            "consommations": [{
                "date": "2024-01-31" if kind == "older" else "2024-03-09",
                "valeur": "invalid",
            }],
        })
    )
    manager.client.get_dwelling_consumption.side_effect = [
        bad, OCEAConsumptionSeries.from_api({"unite": "m3", "consommations": []}),
    ]
    now = datetime(2024, 3, 11, tzinfo=UTC)
    await manager._async_sync_series_period(
        "EauFroide", occupation, date(2024, 3, 10), now, None, statistic_id,
    )
    first_request = manager.client.get_dwelling_consumption.await_args.args[2]
    _, histories = _load_histories(await manager.store.async_load())
    saved = _only_period(histories[statistic_id])
    assert saved.retry_kind == kind
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{
            "logementId": "local",
            "dateDebut": "2024-01-01T00:00:00Z",
            "dateFin": "2024-02-01T00:00:00Z" if kind == "older" else None,
        }],
    })
    client.get_dwelling_fluids.return_value = ["EauFroide"]
    manager = OCEAHistoryManager(hass, client, coordinator, "local", entry.entry_id)
    with (
        patch(
            "custom_components.ocea_smart_building.history.dt_util.now",
            side_effect=[now + timedelta(seconds=30), now + timedelta(minutes=1)],
        ),
        patch("custom_components.ocea_smart_building.history.async_add_external_statistics"),
    ):
        await manager._async_sync()
        assert client.get_dwelling_consumption.await_count == 1
        assert manager._backfill_delay(now + timedelta(seconds=30), date(2024, 3, 10)) == 30
        assert manager._backfill_delay(now + timedelta(minutes=1), date(2024, 3, 10)) == 0
        await manager._async_sync()
    assert client.get_dwelling_consumption.await_args.args[2] == first_request
    saved = _only_period(manager._histories[statistic_id])
    assert saved.retry_count == 0
    assert saved.next_request is None


async def test_failed_old_recheck_does_not_block_another_occupation(
    hass: HomeAssistant,
) -> None:
    """Continue the current occupation when a closed-period recheck fails."""
    manager = _history_manager(hass)
    manager._generation = "generation"
    old = OccupationPeriod(date(2024, 1, 1), date(2024, 2, 1))
    current = OccupationPeriod(date(2024, 3, 1), None)
    statistic_id = _dwelling_statistic_id("local", "EauFroide")
    manager._histories = {
        statistic_id: MeterHistory(
            old.start,
            periods={
                _occupation_period_key(old): MeterPeriodHistory(
                    old.start, old.end, date(2024, 2, 2),
                    last_old_recheck=date(2024, 3, 1),
                ),
                _occupation_period_key(current): MeterPeriodHistory(
                    current.start, None, date(2024, 3, 11),
                    last_old_recheck=date(2024, 3, 10),
                ),
            },
        )
    }
    manager.client.get_dwelling_consumption.side_effect = [
        OCEAApiError("temporary"),
        OCEAConsumptionSeries.from_api({
            "unite": "m3",
            "consommations": [{"date": "2024-03-10", "valeur": 2}],
        }),
    ]
    with patch("custom_components.ocea_smart_building.history.async_add_external_statistics"):
        await manager._async_sync_series(
            "EauFroide", (old, current), date(2024, 3, 10),
            datetime(2024, 3, 11, tzinfo=UTC), None, statistic_id,
        )
    history = manager._histories[statistic_id]
    assert history.days[date(2024, 3, 10)] == Decimal(2)
    assert history.periods[_occupation_period_key(old)].retry_kind == "older"
    assert history.periods[_occupation_period_key(current)].retry_count == 0


async def test_retry_respects_a_later_meter_installation(hass: HomeAssistant) -> None:
    """Do not retry dates before a corrected meter installation."""
    manager = _history_manager(hass)
    manager._generation = "generation"
    occupation = OccupationPeriod(date(2024, 1, 1), None)
    meter = _meter("2024-01-10")
    statistic_id = _meter_statistic_id("local", meter)
    now = datetime(2024, 1, 20, tzinfo=UTC)
    manager._histories = {
        statistic_id: MeterHistory(
            occupation.start,
            periods={
                _occupation_period_key(occupation): MeterPeriodHistory(
                    occupation.start, None, date(2024, 1, 1),
                    next_request=now, retry_count=1,
                    retry_start=date(2024, 1, 1),
                    retry_end=date(2024, 1, 15),
                    retry_kind="backfill",
                )
            },
        )
    }
    manager.client.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({
        "unite": "m3", "consommations": [],
    })
    await manager._async_sync_series_period(
        "EauFroide", occupation, date(2024, 1, 19), now,
        OCEAMeterReading(meter, None, None), statistic_id,
    )
    request = manager.client.get_pds_consumption.await_args.args[2]
    assert request["debut"].startswith("2024-01-10")
    assert request["fin"].startswith("2024-01-15")


async def test_existing_retry_without_saved_range_is_resumed(hass: HomeAssistant) -> None:
    """Resume older cached retries rather than repeatedly scheduling no work."""
    manager = _history_manager(hass)
    manager._generation = "generation"
    occupation = OccupationPeriod(date(2024, 1, 1), date(2024, 2, 1))
    statistic_id = _dwelling_statistic_id("local", "EauFroide")
    now = datetime(2024, 3, 11, tzinfo=UTC)
    manager._histories = {
        statistic_id: MeterHistory(
            occupation.start,
            periods={
                _occupation_period_key(occupation): MeterPeriodHistory(
                    occupation.start, occupation.end, date(2024, 2, 2),
                    next_request=now, retry_count=1,
                    last_old_recheck=date(2024, 3, 10),
                )
            },
        )
    }
    manager.client.get_dwelling_consumption.return_value = OCEAConsumptionSeries.from_api({
        "unite": "m3", "consommations": [],
    })
    await manager._async_sync_series_period(
        "EauFroide", occupation, date(2024, 3, 10), now, None, statistic_id,
    )
    manager.client.get_dwelling_consumption.assert_awaited_once()
    period = _only_period(manager._histories[statistic_id])
    assert period.next_request is None
    assert period.retry_count == 0


@pytest.mark.parametrize(
    ("retry_start", "expected_end"),
    [(date(2024, 1, 5), date(2024, 1, 10)), (date(2024, 1, 12), None)],
)
async def test_closing_occupation_limits_pending_retry(
    hass: HomeAssistant, retry_start: date, expected_end: date | None,
) -> None:
    """Keep only the part of a pending retry inside the updated occupation."""
    manager = _history_manager(hass)
    manager._generation = "generation"
    original = OccupationPeriod(date(2024, 1, 1), None)
    closed = OccupationPeriod(original.start, date(2024, 1, 10))
    statistic_id = _dwelling_statistic_id("local", "EauFroide")
    now = datetime(2024, 1, 20, tzinfo=UTC)
    manager._histories = {
        statistic_id: MeterHistory(
            original.start,
            days={date(2024, 1, 15): Decimal(2)},
            periods={
                _occupation_period_key(original): MeterPeriodHistory(
                    original.start, None, retry_start,
                    next_request=now + timedelta(minutes=1),
                    retry_count=1,
                    last_old_recheck=date(2024, 1, 19),
                    retry_start=retry_start,
                    retry_end=date(2024, 1, 15),
                    retry_kind="backfill",
                )
            },
        )
    }
    manager.client.get_dwelling_consumption.return_value = OCEAConsumptionSeries.from_api({
        "unite": "m3", "consommations": [],
    })
    await manager._async_sync_series_period(
        "EauFroide", closed, date(2024, 1, 19), now, None, statistic_id,
    )
    manager.client.get_dwelling_consumption.assert_not_awaited()
    _, histories = _load_histories(await manager.store.async_load())
    history = histories[statistic_id]
    saved = _only_period(history)
    assert history.days == {date(2024, 1, 15): Decimal(2)}
    assert saved.end == closed.end
    assert saved.cursor == retry_start
    assert saved.retry_end == expected_end
    if expected_end is None:
        assert saved.retry_start is None
        assert saved.retry_kind is None
        assert saved.next_request is None
        assert manager._backfill_delay(now + timedelta(minutes=1), date(2024, 1, 19)) is None
        return

    assert saved.retry_start == retry_start
    assert saved.next_request == now + timedelta(minutes=1)
    manager._histories = histories
    await manager._async_sync_series_period(
        "EauFroide", closed, date(2024, 1, 19),
        now + timedelta(minutes=1), None, statistic_id,
    )
    request = manager.client.get_dwelling_consumption.await_args.args[2]
    assert request["debut"].startswith("2024-01-05")
    assert request["fin"].startswith("2024-01-10")
    assert saved.cursor == date(2024, 1, 11)


async def test_reopened_occupation_continues_from_existing_cursor(
    hass: HomeAssistant,
) -> None:
    """An extended or reopened end only backfills newly eligible dates."""
    manager = _history_manager(hass)
    manager._generation = "generation"
    old = OccupationPeriod(date(2024, 1, 1), date(2024, 1, 10))
    statistic_id = _dwelling_statistic_id("local", "EauFroide")
    manager._histories = {
        statistic_id: MeterHistory(
            old.start,
            periods={
                _occupation_period_key(old): MeterPeriodHistory(
                    old.start, old.end, date(2024, 1, 11),
                    last_old_recheck=date(2024, 1, 20),
                )
            },
        )
    }
    manager.client.get_dwelling_consumption.return_value = OCEAConsumptionSeries.from_api({
        "unite": "m3", "consommations": [],
    })
    for end in (date(2024, 1, 15), None):
        await manager._async_sync_series_period(
            "EauFroide", OccupationPeriod(old.start, end), date(2024, 1, 20),
            datetime(2024, 1, 21, tzinfo=UTC), None, statistic_id,
        )
    requests = [call.args[2] for call in manager.client.get_dwelling_consumption.await_args_list]
    assert [(item["debut"][:10], item["fin"][:10]) for item in requests] == [
        ("2024-01-11", "2024-01-15"),
        ("2024-01-16", "2024-01-20"),
    ]
    _, histories = _load_histories(await manager.store.async_load())
    period = _only_period(histories[statistic_id])
    assert period.end is None
    assert period.cursor == date(2024, 1, 21)


async def test_closed_period_before_meter_installation_remains_loadable(
    hass: HomeAssistant,
) -> None:
    """Persist an end earlier than the technical start without losing progress."""
    manager = _history_manager(hass)
    manager._generation = "generation"
    occupation = OccupationPeriod(date(2024, 1, 1), date(2024, 1, 10))
    statistic_id = _dwelling_statistic_id("local", "EauFroide")
    manager._histories = {
        statistic_id: MeterHistory(
            date(2024, 1, 15),
            periods={
                _occupation_period_key(occupation): MeterPeriodHistory(
                    date(2024, 1, 15), None, date(2024, 1, 18),
                    next_request=datetime(2024, 1, 20, 0, 1, tzinfo=UTC),
                    retry_count=1,
                    retry_start=date(2024, 1, 18),
                    retry_end=date(2024, 1, 19),
                    retry_kind="backfill",
                )
            },
        )
    }
    await manager._async_sync_series_period(
        "EauFroide", occupation, date(2024, 1, 19),
        datetime(2024, 1, 20, tzinfo=UTC), None, statistic_id,
        effective_start=date(2024, 1, 15),
    )
    manager.client.get_dwelling_consumption.assert_not_awaited()
    _, histories = _load_histories(await manager.store.async_load())
    saved = _only_period(histories[statistic_id])
    assert saved.start == date(2024, 1, 15)
    assert saved.end == date(2024, 1, 10)
    assert saved.cursor == date(2024, 1, 18)
    assert saved.next_request is None
    assert saved.retry_kind is None


async def test_dwelling_period_key_ignores_meter_installation_changes(
    hass: HomeAssistant,
) -> None:
    """Track the original occupation while using the selected meter's request floor."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{
            "logementId": "local",
            "dateDebut": "2024-01-01T00:00:00Z",
            "dateFin": None,
        }],
    })
    client.get_dwelling_fluids.return_value = ["EauFroide"]
    response = OCEAConsumptionSeries.from_api({"unite": "m3", "consommations": []})
    client.get_dwelling_consumption.return_value = response
    client.get_pds_consumption.return_value = response
    coordinator = _coordinator(hass, client, entry)
    manager = OCEAHistoryManager(hass, client, coordinator, "local", entry.entry_id)
    statistic_id = _dwelling_statistic_id("local", "EauFroide")
    occupation = OccupationPeriod(date(2024, 1, 1), None)

    def set_meter(installation: str) -> None:
        meter = _meter(installation)
        coordinator.async_set_updated_data(OCEAData(
            totals={},
            meters={meter.identifier: OCEAMeterReading(meter, None, None)},
        ))

    with patch(
        "custom_components.ocea_smart_building.history.dt_util.now",
        return_value=datetime(2024, 1, 20, tzinfo=UTC),
    ):
        set_meter("2024-01-10")
        await manager._async_sync()
        history = manager._histories[statistic_id]
        assert set(history.periods) == {_occupation_period_key(occupation)}
        assert _only_period(history).start == date(2024, 1, 10)
        assert _only_period(history).cursor == date(2024, 1, 20)

        set_meter("2024-01-15")
        await manager._async_sync()
        history = manager._histories[statistic_id]
        assert set(history.periods) == {_occupation_period_key(occupation)}
        assert _only_period(history).start == date(2024, 1, 15)
        assert _only_period(history).cursor == date(2024, 1, 20)

    requests = [call.args[2] for call in client.get_dwelling_consumption.await_args_list]
    assert requests[0]["debut"].startswith("2024-01-10")
    assert all(item["debut"][:10] >= "2024-01-15" for item in requests[1:])


async def test_earlier_meter_installation_does_not_skip_days_during_retry(
    hass: HomeAssistant,
) -> None:
    """A pending later request cannot advance past a newly earlier request floor."""
    manager = _history_manager(hass)
    manager._generation = "generation"
    occupation = OccupationPeriod(date(2024, 1, 1), None)
    statistic_id = _dwelling_statistic_id("local", "EauFroide")
    now = datetime(2024, 1, 20, tzinfo=UTC)
    manager._histories = {
        statistic_id: MeterHistory(
            date(2024, 1, 10),
            periods={
                _occupation_period_key(occupation): MeterPeriodHistory(
                    date(2024, 1, 10), None, date(2024, 1, 10),
                    next_request=now, retry_count=1,
                    retry_start=date(2024, 1, 10),
                    retry_end=date(2024, 1, 15),
                    retry_kind="backfill",
                )
            },
        )
    }
    manager.client.get_dwelling_consumption.return_value = OCEAConsumptionSeries.from_api({
        "unite": "m3", "consommations": [],
    })
    for _ in range(2):
        await manager._async_sync_series_period(
            "EauFroide", occupation, date(2024, 1, 19), now, None, statistic_id,
            effective_start=date(2024, 1, 5),
        )
        if manager.client.get_dwelling_consumption.await_count == 1:
            assert _only_period(manager._histories[statistic_id]).cursor == date(2024, 1, 5)
    requests = [call.args[2] for call in manager.client.get_dwelling_consumption.await_args_list]
    assert [(item["debut"][:10], item["fin"][:10]) for item in requests] == [
        ("2024-01-10", "2024-01-15"),
        ("2024-01-05", "2024-01-19"),
    ]


async def test_dwelling_periods_keep_distinct_keys_with_same_installation_floor(
    hass: HomeAssistant,
) -> None:
    """An installation after an older occupation does not merge period progress."""
    manager = _history_manager(hass)
    manager._generation = "generation"
    first = OccupationPeriod(date(2024, 1, 1), date(2024, 1, 10))
    second = OccupationPeriod(date(2024, 1, 20), date(2024, 1, 31))
    statistic_id = _dwelling_statistic_id("local", "EauFroide")
    manager._histories = {
        statistic_id: MeterHistory(
            first.start,
            periods={
                _occupation_period_key(first): MeterPeriodHistory(
                    first.start, first.end, date(2024, 1, 11),
                    last_old_recheck=date(2024, 2, 1),
                ),
                _occupation_period_key(second): MeterPeriodHistory(
                    second.start, second.end, date(2024, 1, 26),
                    last_old_recheck=date(2024, 2, 1),
                ),
            },
        )
    }
    manager.client.get_dwelling_consumption.return_value = OCEAConsumptionSeries.from_api({
        "unite": "m3", "consommations": [],
    })
    reading = OCEAMeterReading(_meter("2024-01-25"), None, None)
    await manager._async_sync_series(
        "EauFroide", (first, second), date(2024, 2, 1),
        datetime(2024, 2, 2, tzinfo=UTC), None, statistic_id,
        dwelling_readings=[reading],
    )
    history = manager._histories[statistic_id]
    assert set(history.periods) == {
        _occupation_period_key(first), _occupation_period_key(second),
    }
    assert history.periods[_occupation_period_key(first)].cursor == date(2024, 1, 11)
    assert history.periods[_occupation_period_key(second)].cursor == date(2024, 2, 1)
    request = manager.client.get_dwelling_consumption.await_args.args[2]
    assert request["debut"].startswith("2024-01-26")


@pytest.mark.usefixtures("real_recorder")
async def test_closing_occupation_preserves_progress_and_recorder_after_restart(
    hass: HomeAssistant,
) -> None:
    """Keep the original period cursor and published values when its end appears."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_dwelling_fluids.return_value = ["EauFroide"]

    def resident(end: str | None) -> OCEAResident:
        return OCEAResident.from_api({
            "resident": {"id": "resident-id"},
            "occupations": [{
                "logementId": "local",
                "dateDebut": "2024-01-01T00:00:00Z",
                "dateFin": end,
            }],
        })

    client.get_resident.return_value = resident(None)
    client.get_dwelling_consumption.return_value = OCEAConsumptionSeries.from_api({
        "unite": "m3",
        "consommations": [
            {"date": "2024-01-02", "valeur": 1},
            {"date": "2024-03-11", "valeur": 2},
        ],
    })
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(OCEAData(totals={}, meters={}))
    statistic_id = _dwelling_statistic_id("local", "EauFroide")
    manager = OCEAHistoryManager(hass, client, coordinator, "local", entry.entry_id)

    async def sums() -> list[float]:
        await async_recorder_block_till_done(hass)
        rows = await get_instance(hass).async_add_executor_job(
            statistics_during_period, hass, datetime(2024, 1, 1, tzinfo=UTC),
            None, {statistic_id}, "hour", None, {"sum", "state"},
        )
        return [row["sum"] for row in rows[statistic_id]]

    with patch(
        "custom_components.ocea_smart_building.history.dt_util.now",
        return_value=datetime(2024, 3, 12, tzinfo=UTC),
    ):
        await manager._async_sync()
        assert await sums() == [0, 1, 3]
        initial = _only_period(manager._histories[statistic_id])
        assert initial.cursor == date(2024, 3, 12)

    client.get_resident.return_value = resident("2024-03-10T00:00:00Z")
    with patch(
        "custom_components.ocea_smart_building.history.dt_util.now",
        return_value=datetime(2024, 3, 13, tzinfo=UTC),
    ):
        await manager._async_sync()
        _, histories = _load_histories(await manager.store.async_load())
        period = _only_period(histories[statistic_id])
        assert period.end == date(2024, 3, 10)
        assert period.cursor == date(2024, 3, 12)
        assert await sums() == [0, 1, 3]

        restarted = OCEAHistoryManager(hass, client, coordinator, "local", entry.entry_id)
        await restarted._async_sync()
        assert await sums() == [0, 1, 3]
        assert _only_period(restarted._histories[statistic_id]).cursor == date(2024, 3, 12)
    client.get_dwelling_consumption.assert_awaited_once()


@pytest.mark.usefixtures("real_recorder")
async def test_existing_recorder_history_is_continuous_when_earlier_occupation_is_discovered(
    hass: HomeAssistant,
) -> None:
    """Published initial data remains continuous after an earlier occupation appears."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_dwelling_fluids.return_value = ["EauFroide"]

    def resident(*starts: str) -> OCEAResident:
        return OCEAResident.from_api({
            "resident": {"id": "resident-id"},
            "occupations": [
                {
                    "logementId": "local",
                    "dateDebut": start,
                    "dateFin": None,
                }
                for start in starts
            ],
        })

    client.get_resident.return_value = resident("2024-01-01T00:00:00Z")

    def response(local_id: str, fluid: str, payload: OCEAConsumptionRequest):
        request_start = date.fromisoformat(payload["debut"][:10])
        request_end = date.fromisoformat(payload["fin"][:10])
        values = {
            date(2023, 12, 31): Decimal(2),
            date(2024, 1, 1): Decimal(1),
        }
        return OCEAConsumptionSeries.from_api({
            "unite": "m3",
            "consommations": [
                {"date": day.isoformat(), "valeur": str(value)}
                for day, value in values.items()
                if request_start <= day <= request_end
            ],
        })

    client.get_dwelling_consumption.side_effect = response
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(OCEAData(totals={}, meters={}))

    with patch(
        "custom_components.ocea_smart_building.history.dt_util.now",
        return_value=datetime(2024, 1, 2, tzinfo=UTC),
    ):
        await OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )._async_sync()
        await async_recorder_block_till_done(hass)

    statistic_id = _dwelling_statistic_id("local", "EauFroide")
    initial_rows = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2023, 12, 31, tzinfo=UTC),
        None,
        {statistic_id},
        "hour",
        None,
        {"sum", "state"},
    )
    assert [row["state"] for row in initial_rows[statistic_id]] == pytest.approx([0, 1])
    assert [row["sum"] for row in initial_rows[statistic_id]] == pytest.approx([0, 1])

    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [
            {
                "logementId": "local",
                "dateDebut": "2023-12-31T23:00:00Z",
                "dateFin": "2023-12-31T23:59:59Z",
            },
            {
                "logementId": "local",
                "dateDebut": "2024-01-01T00:00:00Z",
                "dateFin": None,
            },
        ],
    })
    with patch(
        "custom_components.ocea_smart_building.history.dt_util.now",
        return_value=datetime(2024, 1, 2, 5, tzinfo=UTC),
    ):
        await OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )._async_sync()
        await async_recorder_block_till_done(hass)

    rows = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2023, 12, 31, tzinfo=UTC),
        None,
        {statistic_id},
        "hour",
        None,
        {"sum", "state"},
    )
    assert [row["sum"] for row in rows[statistic_id]] == pytest.approx([2, 2, 3])

    with patch(
        "custom_components.ocea_smart_building.history.dt_util.now",
        return_value=datetime(2024, 1, 2, 10, tzinfo=UTC),
    ):
        restored = OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )
        await restored._async_sync()
        await async_recorder_block_till_done(hass)

    rows = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2023, 12, 31, tzinfo=UTC),
        None,
        {statistic_id},
        "hour",
        None,
        {"sum", "state"},
    )
    assert [row["sum"] for row in rows[statistic_id]] == pytest.approx([2, 2, 3])


@pytest.mark.usefixtures("real_recorder")
async def test_existing_history_is_preserved_when_occupation_start_moves_forward(
    hass: HomeAssistant,
) -> None:
    """Reconcile cached and Recorder values after an occupation start moves forward."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)

    def resident(start: str) -> OCEAResident:
        return OCEAResident.from_api({
            "resident": {"id": "resident-id"},
            "occupations": [{"logementId": "local", "dateDebut": start, "dateFin": None}]
        })

    client.get_resident.return_value = resident("2023-12-31T23:00:00Z")
    client.get_dwelling_fluids.return_value = ["EauFroide"]
    client.get_dwelling_consumption.side_effect = [
        OCEAConsumptionSeries.from_api({
            "unite": "m3",
            "consommations": [{"date": "2023-12-31", "valeur": 1}],
        }),
        OCEAConsumptionSeries.from_api({
            "unite": "m3",
            "consommations": [{"date": "2024-01-01", "valeur": 2}],
        }),
    ]
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(OCEAData(totals={}, meters={}))
    with patch(
        "custom_components.ocea_smart_building.history.dt_util.now",
        side_effect=[datetime(2024, 1, 2, hour, tzinfo=UTC) for hour in (0, 5)],
    ):
        await OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )._async_sync()
        await async_recorder_block_till_done(hass)
        client.get_resident.return_value = resident("2024-01-01T00:00:00+01:00")
        restored = OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )
        await restored._async_sync()
        await async_recorder_block_till_done(hass)

    assert restored._histories is not None
    history = restored._histories[_dwelling_statistic_id("local", "EauFroide")]
    assert history.start == date(2023, 12, 31)
    assert history.days == {
        date(2023, 12, 31): Decimal(1),
        date(2024, 1, 1): Decimal(2),
    }
    statistic_id = _dwelling_statistic_id("local", "EauFroide")
    rows = await get_instance(hass).async_add_executor_job(
        statistics_during_period, hass, datetime(2023, 12, 31, tzinfo=UTC),
        None, {statistic_id}, "hour", None, {"sum", "state"},
    )
    assert [row["sum"] for row in rows[statistic_id]] == pytest.approx([0, 1, 3])


@pytest.mark.parametrize("value", [Decimal(-1), Decimal("NaN"), Decimal("Infinity")])
def test_current_readings_reject_invalid_decimal(value: Decimal) -> None:
    """Typed daily values must still be finite and non-negative."""
    reading = OCEAMeterReading(
        meter=_meter(),
        value=None,
        latest_date=None,
        unit="m3",
        daily_consumptions=(OCEADailyConsumption(date(2024, 3, 10), value),),
    )
    with pytest.raises(OCEAApiError):
        _current_daily_readings(reading, "m3", date(2024, 3, 12))


@pytest.mark.usefixtures("real_recorder")
@pytest.mark.parametrize(
    ("fluid", "unit", "display_label", "unit_class", "ha_unit"),
    [
        (
            "EauFroide",
            "m3",
            "Cold water",
            "volume",
            UnitOfVolume.CUBIC_METERS,
        ),
        (
            "EauChaude",
            "m3",
            "Warm water",
            "volume",
            UnitOfVolume.CUBIC_METERS,
        ),
        (
            CETC_FLUID,
            "kWh",
            "Heating energy",
            "energy",
            UnitOfEnergy.KILO_WATT_HOUR,
        ),
    ],
)
async def test_backfill_restart_and_correction_update_external_statistics(
    hass: HomeAssistant,
    fluid: str,
    unit: str,
    display_label: str,
    unit_class: str,
    ha_unit: str,
) -> None:
    """Keep recent readings correct when earlier chunks arrive and after restart."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{"logementId": "local", "dateDebut": "2024-01-01T00:00:00Z", "dateFin": None}]
    })
    client.get_pds_consumption.side_effect = [
        OCEAConsumptionSeries.from_api({
            "unite": unit,
            "consommations": [{"date": "2024-01-03", "valeur": 0.1}],
        }),
        OCEAConsumptionSeries.from_api({
            "unite": unit,
            "consommations": [{"date": "2024-03-01", "valeur": 0.4}],
        }),
    ]
    meter = _meter(fluid=fluid)
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(
        OCEAData(
            totals={},
            meters={
                meter.identifier: _build_meter_data(
                    meter,
                    {"unite": unit, "consommations": [{"date": "2024-03-01", "valeur": 0.3}]},
                )
            },
        )
    )
    synchronizer = OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )
    with patch(
        "custom_components.ocea_smart_building.history.dt_util.now",
        side_effect=[
            datetime(2024, 3, 2, 0, tzinfo=UTC),
            datetime(2024, 3, 2, 5, tzinfo=UTC),
        ],
    ):
        await synchronizer._async_sync()
        await async_recorder_block_till_done(hass)
        synchronizer = OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )
        await synchronizer._async_sync()
        await async_recorder_block_till_done(hass)

    calls = client.get_pds_consumption.call_args_list
    assert all(call.args[:2] == ("local", "pds-1") for call in calls)
    assert calls[0].args[2]["debut"].startswith("2024-01-03")
    assert calls[0].args[2]["fin"].startswith("2024-03-01")
    assert calls[1].args[2]["debut"].startswith("2024-02-28")
    assert calls[1].args[2]["fin"].startswith("2024-03-01")
    assert synchronizer._generation is not None
    statistic_id = _meter_statistic_id("local", meter)
    assert synchronizer._histories is not None
    meter_history = synchronizer._histories[statistic_id]
    assert _only_period(meter_history).cursor == date(2024, 3, 2)
    metadata = await get_instance(hass).async_add_executor_job(
        partial(get_metadata, hass, statistic_ids={statistic_id})
    )
    assert metadata[statistic_id][1]["unit_class"] == unit_class
    assert metadata[statistic_id][1]["unit_of_measurement"] == ha_unit
    assert metadata[statistic_id][1]["name"] == (
        f"OCEA - local - {meter.serial_number} - {display_label} consumption"
    )
    rows = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2024, 1, 1, tzinfo=UTC),
        None,
        {statistic_id},
        "hour",
        None,
        {"sum", "state"},
    )
    assert [row["sum"] for row in rows[statistic_id]] == pytest.approx(
        [0, 0.1, 0.5]
    )
    daily = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2024, 1, 1, tzinfo=UTC),
        None,
        {statistic_id},
        "day",
        None,
        {"change"},
    )
    assert [row["change"] for row in daily[statistic_id]] == pytest.approx(
        [0.1, 0.4]
    )


@pytest.mark.parametrize("status", [429, 503])
async def test_failed_history_is_retried_without_blocking_recent_data(
    hass: HomeAssistant, status: int
) -> None:
    """Keep the backfill cursor and publish recent values after a period fails."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{"logementId": "local", "dateDebut": "2024-01-01T00:00:00Z", "dateFin": None}]
    })
    client.get_pds_consumption.side_effect = [
        OCEAApiError("temporary error", status=status),
        OCEAConsumptionSeries.from_api(
            {"unite": "m3", "consommations": [{"date": "2024-01-03", "valeur": 0.2}]}
        ),
    ]
    meter = _meter()
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(
        OCEAData(
            totals={},
            meters={
                meter.identifier: _build_meter_data(
                    meter,
                    {"unite": "m3", "consommations": [{"date": "2024-03-10", "valeur": 0.3}]},
                )
            },
        )
    )
    synchronizer = OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )
    with (
        patch(
            "custom_components.ocea_smart_building.history.dt_util.now",
            side_effect=[
                datetime(2024, 3, 12, hour, tzinfo=UTC) for hour in (0, 5)
            ],
        ),
        patch("custom_components.ocea_smart_building.history.async_add_external_statistics") as add,
    ):
        await synchronizer._async_sync()
        assert synchronizer._histories is not None
        history = synchronizer._histories[_meter_statistic_id("local", meter)]
        period = _only_period(history)
        assert period.retry_count == 1
        assert period.next_request == datetime(2024, 3, 12, 0, 1, tzinfo=UTC)
        await synchronizer._async_sync()

    assert client.get_pds_consumption.call_args_list[0] == client.get_pds_consumption.call_args_list[1]
    assert [row["sum"] for row in add.call_args_list[0].args[2]] == pytest.approx([0, 0.3])
    assert [row["sum"] for row in add.call_args_list[1].args[2]] == pytest.approx([0.2, 0.5])


async def test_current_month_backfill_reuses_coordinator_readings(hass: HomeAssistant) -> None:
    """Use coordinator readings instead of duplicating the current-month request."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{"logementId": "local", "dateDebut": "2024-03-01T00:00:00Z", "dateFin": None}]
    })
    meter = _meter("2024-03-01")
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(
        OCEAData(
            totals={},
            meters={
                meter.identifier: _build_meter_data(
                    meter,
                    {"unite": "m3", "consommations": [{"date": "2024-03-10", "valeur": 0.3}]},
                )
            },
        )
    )
    synchronizer = OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )
    with (
        patch(
            "custom_components.ocea_smart_building.history.dt_util.now",
            return_value=datetime(2024, 3, 12, tzinfo=UTC),
        ),
        patch("custom_components.ocea_smart_building.history.async_add_external_statistics") as add,
    ):
        await synchronizer._async_sync()
    client.get_pds_consumption.assert_not_awaited()
    add.assert_called_once()


async def test_later_current_month_backfill_reuses_readings_without_overwriting_corrections(
    hass: HomeAssistant,
) -> None:
    """Reuse newly covered days after an API correction and a restart."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{"logementId": "local", "dateDebut": "2024-03-01T00:00:00Z", "dateFin": None}],
    })
    client.get_pds_consumption.side_effect = [
        OCEAConsumptionSeries.from_api({
            "unite": "m3",
            "consommations": [{"date": "2024-03-10", "valeur": 0.9}],
        }),
        OCEAConsumptionSeries.from_api({
            "unite": "m3",
            "consommations": [{"date": "2024-03-10", "valeur": 0.9}],
        }),
        OCEAConsumptionSeries.from_api({
            "unite": "m3",
            "consommations": [{"date": "2024-03-11", "valeur": 0.8}],
        }),
    ]
    meter = _meter("2024-03-01")
    coordinator = _coordinator(hass, client, entry)

    def set_readings(items: list[dict[str, object]]) -> None:
        coordinator.async_set_updated_data(OCEAData(
            totals={},
            meters={meter.identifier: _build_meter_data(meter, {
                "unite": "m3",
                "consommations": items,
            })},
        ))

    set_readings([
        {"date": "2024-03-10", "valeur": 0.3},
        {"date": "2024-03-11", "valeur": 0.4},
    ])
    manager = OCEAHistoryManager(hass, client, coordinator, "local", entry.entry_id)
    with (
        patch(
            "custom_components.ocea_smart_building.history.dt_util.now",
            side_effect=[
                datetime(2024, 3, 12, 0, tzinfo=UTC),
                datetime(2024, 3, 12, 5, tzinfo=UTC),
                datetime(2024, 3, 13, 0, tzinfo=UTC),
                datetime(2024, 3, 14, 0, tzinfo=UTC),
            ],
        ),
        patch("custom_components.ocea_smart_building.history.async_add_external_statistics"),
    ):
        await manager._async_sync()
        client.get_pds_consumption.assert_not_awaited()
        await manager._async_sync()
        assert client.get_pds_consumption.await_count == 1

        set_readings([
            {"date": "2024-03-10", "valeur": 0.3},
            {"date": "2024-03-11", "valeur": 0.4},
            {"date": "2024-03-12", "valeur": 0.5},
        ])
        await manager._async_sync()
        assert client.get_pds_consumption.await_count == 2
        assert manager._histories is not None
        history = manager._histories[_meter_statistic_id("local", meter)]
        assert history.days[date(2024, 3, 10)] == Decimal("0.9")
        assert history.days[date(2024, 3, 12)] == Decimal("0.5")
        assert _only_period(history).cursor == date(2024, 3, 13)

        set_readings([
            {"date": "2024-03-10", "valeur": 0.3},
            {"date": "2024-03-13", "valeur": 0.6},
        ])
        manager = OCEAHistoryManager(hass, client, coordinator, "local", entry.entry_id)
        await manager._async_sync()

    assert client.get_pds_consumption.await_count == 3
    assert manager._histories is not None
    history = manager._histories[_meter_statistic_id("local", meter)]
    assert history.days[date(2024, 3, 10)] == Decimal("0.9")
    assert history.days[date(2024, 3, 13)] == Decimal("0.6")
    period = _only_period(history)
    assert period.cursor == date(2024, 3, 14)
    assert period.retry_count == 0
    assert period.next_request is None


async def test_current_month_missing_days_still_request_history(hass: HomeAssistant) -> None:
    """Do not advance past new days absent from coordinator readings."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{"logementId": "local", "dateDebut": "2024-03-01T00:00:00Z", "dateFin": None}],
    })
    client.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({
        "unite": "m3",
        "consommations": [{"date": "2024-03-12", "valeur": 0.7}],
    })
    meter = _meter("2024-03-01")
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(OCEAData(
        totals={},
        meters={meter.identifier: _build_meter_data(meter, {
            "unite": "m3",
            "consommations": [{"date": "2024-03-10", "valeur": 0.3}],
        })},
    ))
    manager = OCEAHistoryManager(hass, client, coordinator, "local", entry.entry_id)
    with (
        patch(
            "custom_components.ocea_smart_building.history.dt_util.now",
            side_effect=[
                datetime(2024, 3, 12, tzinfo=UTC),
                datetime(2024, 3, 13, tzinfo=UTC),
            ],
        ),
        patch("custom_components.ocea_smart_building.history.async_add_external_statistics"),
    ):
        await manager._async_sync()
        await manager._async_sync()

    client.get_pds_consumption.assert_awaited_once()
    request = client.get_pds_consumption.call_args.args[2]
    assert request["debut"].startswith("2024-03-10")
    assert request["fin"].startswith("2024-03-12")
    assert manager._histories is not None
    history = manager._histories[_meter_statistic_id("local", meter)]
    assert history.days[date(2024, 3, 12)] == Decimal("0.7")
    assert _only_period(history).cursor == date(2024, 3, 13)


async def test_current_readings_do_not_bypass_pending_history_retry(hass: HomeAssistant) -> None:
    """Keep the retry deadline and give the retried API response priority."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{"logementId": "local", "dateDebut": "2024-03-10T00:00:00Z", "dateFin": None}],
    })
    client.get_pds_consumption.side_effect = [
        OCEAApiError("temporary error", status=503),
        OCEAConsumptionSeries.from_api({
            "unite": "m3",
            "consommations": [
                {"date": "2024-03-10", "valeur": 0.9},
                {"date": "2024-03-11", "valeur": 0.8},
            ],
        }),
    ]
    meter = _meter("2024-03-10")
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(OCEAData(
        totals={},
        meters={meter.identifier: OCEAMeterReading(meter, None, None)},
    ))
    manager = OCEAHistoryManager(hass, client, coordinator, "local", entry.entry_id)
    with (
        patch(
            "custom_components.ocea_smart_building.history.dt_util.now",
            side_effect=[
                datetime(2024, 3, 12, 0, 0, tzinfo=UTC),
                datetime(2024, 3, 12, 0, 0, 30, tzinfo=UTC),
                datetime(2024, 3, 12, 0, 1, tzinfo=UTC),
            ],
        ),
        patch("custom_components.ocea_smart_building.history.async_add_external_statistics"),
    ):
        await manager._async_sync()
        coordinator.async_set_updated_data(OCEAData(
            totals={},
            meters={meter.identifier: _build_meter_data(meter, {
                "unite": "m3",
                "consommations": [
                    {"date": "2024-03-10", "valeur": 0.3},
                    {"date": "2024-03-11", "valeur": 0.4},
                ],
            })},
        ))
        await manager._async_sync()
        assert manager._histories is not None
        history = manager._histories[_meter_statistic_id("local", meter)]
        period = _only_period(history)
        assert period.cursor == date(2024, 3, 10)
        assert period.retry_count == 1
        assert period.next_request == datetime(2024, 3, 12, 0, 1, tzinfo=UTC)
        assert client.get_pds_consumption.await_count == 1
        await manager._async_sync()

    assert client.get_pds_consumption.await_count == 2
    assert history.days[date(2024, 3, 10)] == Decimal("0.9")
    assert period.cursor == date(2024, 3, 12)
    assert period.retry_count == 0
    assert period.next_request is None


async def test_new_month_readings_do_not_cover_previous_month(hass: HomeAssistant) -> None:
    """Do not advance an old-month cursor using the new month's readings."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{"logementId": "local", "dateDebut": "2024-02-01T00:00:00Z", "dateFin": None}],
    })
    client.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({
        "unite": "m3",
        "consommations": [{"date": "2024-02-29", "valeur": 0.7}],
    })
    meter = _meter("2024-02-01")
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(OCEAData(
        totals={},
        meters={meter.identifier: _build_meter_data(meter, {
            "unite": "m3",
            "consommations": [{"date": "2024-03-01", "valeur": 0.3}],
        })},
    ))
    manager = OCEAHistoryManager(hass, client, coordinator, "local", entry.entry_id)
    with (
        patch(
            "custom_components.ocea_smart_building.history.dt_util.now",
            return_value=datetime(2024, 3, 1, tzinfo=UTC),
        ),
        patch("custom_components.ocea_smart_building.history.async_add_external_statistics"),
    ):
        await manager._async_sync()

    client.get_pds_consumption.assert_awaited_once()
    request = client.get_pds_consumption.call_args.args[2]
    assert request["debut"].startswith("2024-02-01")
    assert request["fin"].startswith("2024-02-29")


async def test_history_response_wins_over_stale_current_month_reading(
    hass: HomeAssistant,
) -> None:
    """Do not overwrite a fresher history correction with coordinator data."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    meter = _meter("2024-03-01")
    key = _meter_statistic_id("local", meter)
    await history_store(hass, entry.entry_id).async_save(
        {
            "generation": "generation",
            "meters": {
                key: {
                    "start": "2024-03-01",
                    "cursor": "2024-03-13",
                    "days": {"2024-03-10": "0.3"},
                    "recheck_cursor": "2024-03-01",
                    "next_request": None,
                }
            },
        }
    )
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{"logementId": "local", "dateDebut": "2024-03-01T00:00:00Z", "dateFin": None}]
    })
    client.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api(
        {"unite": "m3", "consommations": [{"date": "2024-03-10", "valeur": 0.4}]}
    )
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(
        OCEAData(
            totals={},
            meters={
                meter.identifier: _build_meter_data(
                    meter,
                    {"unite": "m3", "consommations": [{"date": "2024-03-10", "valeur": 0.3}]},
                )
            },
        )
    )
    synchronizer = OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )
    with (
        patch(
            "custom_components.ocea_smart_building.history.dt_util.now",
            return_value=datetime(2024, 3, 12, tzinfo=UTC),
        ),
        patch("custom_components.ocea_smart_building.history.async_add_external_statistics") as add,
    ):
        await synchronizer._async_sync()
    assert [row["sum"] for row in add.call_args.args[2]] == [0, 0.4]


@pytest.mark.parametrize(
    "response",
    [
        {"unite": "m3", "consommations": [{"date": "2024-03-10", "valeur": 1}]},
        {"consommations": [{"date": "2024-03-10", "valeur": 1}]},
        {"unite": "kWh"},
        {"unite": "kWh", "consommations": [{"date": "2024-03-10", "valeur": None}]},
        {"unite": "kWh", "consommations": [{"date": "2024-03-10"}]},
        {"unite": "kWh", "consommations": [{"date": "2024-02-29", "valeur": 1}]},
        {"unite": "kWh", "consommations": [{"date": "2024-03-10", "valeur": -1}]},
        {"unite": "kWh", "consommations": [
            {"date": "2024-03-10", "valeur": 1, "consentement": False}
        ]},
        {"unite": "kWh", "consommations": [
            {"date": "2024-03-10", "valeur": 1},
            {"date": "2024-03-10", "valeur": 2},
        ]},
        {"unite": "kWh", "consommations": [
            {"date": "2024-03-10", "valeur": 1},
            {"date": "2024-03-11", "valeur": 2, "consentement": "invalid"},
        ]},
    ],
)
async def test_invalid_cetc_data_does_not_advance_history(
    hass: HomeAssistant, response: dict[str, object]
) -> None:
    """Reject invalid recent and historical data and retry when valid data arrives."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{"logementId": "local", "dateDebut": "2024-03-01T00:00:00Z", "dateFin": None}]
    })
    client.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api(
        {"unite": "m3", "consommations": []}
    )
    meter = _meter("2024-03-01", CETC_FLUID)
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(
        OCEAData(totals={}, meters={meter.identifier: _build_meter_data(meter, response)})
    )
    synchronizer = OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )
    with (
        patch(
            "custom_components.ocea_smart_building.history.dt_util.now",
            return_value=datetime(2024, 3, 12, tzinfo=UTC),
        ),
        patch("custom_components.ocea_smart_building.history.async_add_external_statistics") as add,
    ):
        await synchronizer._async_sync()
        assert synchronizer._histories is not None
        history = next(iter(synchronizer._histories.values()))
        assert _only_period(history).cursor == date(2024, 3, 1)
        assert not history.days
        add.assert_not_called()
        coordinator.async_set_updated_data(OCEAData(
            totals={},
            meters={meter.identifier: _build_meter_data(meter, {
                "unite": "kWh",
                "consommations": [{"date": "2024-03-10", "valeur": 2}],
            })},
        ))
        await synchronizer._async_sync()
    assert client.get_pds_consumption.await_count == 1
    assert [row["sum"] for row in add.call_args.args[2]] == [0, 2]


async def test_distinct_pds_keep_water_and_energy_histories_separate(
    hass: HomeAssistant,
) -> None:
    """Keep distinct PDS histories separate across measurement types."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{"logementId": "local", "dateDebut": "2024-03-01T00:00:00Z", "dateFin": None}]
    })
    coordinator = _coordinator(hass, client, entry)
    synchronizer = OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )
    with (
        patch(
            "custom_components.ocea_smart_building.history.dt_util.now",
            return_value=datetime(2024, 3, 12, tzinfo=UTC),
        ),
        patch("custom_components.ocea_smart_building.history.async_add_external_statistics") as add,
    ):
        meter_ids: set[str] = set()
        for fluid, unit, value, pds_id in (
            ("EauFroide", "m3", 3, "water-pds"),
            (CETC_FLUID, "kWh", 5, "energy-pds"),
        ):
            meter = _meter("2024-03-01", fluid, pds_id)
            meter_ids.add(_meter_statistic_id("local", meter))
            coordinator.async_set_updated_data(OCEAData(
                totals={},
                meters={meter.identifier: _build_meter_data(meter, {
                    "unite": unit,
                    "consommations": [{"date": "2024-03-10", "valeur": value}],
                })},
            ))
            await synchronizer._async_sync()
    assert synchronizer._histories is not None
    assert len(synchronizer._histories) == 2
    assert len(meter_ids) == 2
    assert [call.args[1]["unit_class"] for call in add.call_args_list] == ["volume", "energy"]
    assert [[row["sum"] for row in call.args[2]] for call in add.call_args_list] == [
        [0, 3], [0, 5]
    ]


async def test_invalid_meter_does_not_block_other_meters(hass: HomeAssistant) -> None:
    """A missing installation date must not prevent other PDS from syncing."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{"logementId": "local", "dateDebut": "2024-03-01T00:00:00Z", "dateFin": None}]
    })
    bad_meter = _meter(None, CETC_FLUID)
    good_meter = OCEAMeter.from_api(
        {"id": "pds-2", "fluide": "EauChaude"},
        {"pdsId": "pds-2", "datePose": "2024-03-01"},
    )
    readings = {
        meter.identifier: _build_meter_data(
            meter, {"unite": "m3", "consommations": [{"date": "2024-03-10", "valeur": 0.3}]}
        )
        for meter in (bad_meter, good_meter)
    }
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(OCEAData(totals={}, meters=readings))
    synchronizer = OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )
    with (
        patch(
            "custom_components.ocea_smart_building.history.dt_util.now",
            return_value=datetime(2024, 3, 12, tzinfo=UTC),
        ),
        patch("custom_components.ocea_smart_building.history.async_add_external_statistics") as add,
    ):
        await synchronizer._async_sync()
    add.assert_called_once()
    assert add.call_args.args[1]["name"] == (
        f"OCEA - local - {_history_id('local', good_meter)[:8]} - Warm water consumption"
    )


@pytest.mark.usefixtures("real_recorder")
async def test_missing_cache_reuses_existing_statistics_series(
    hass: HomeAssistant,
) -> None:
    """Losing the cache must rebuild data under the same Recorder ID."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{"logementId": "local", "dateDebut": "2024-01-01T00:00:00Z", "dateFin": None}]
    })
    client.get_pds_consumption.side_effect = [
        OCEAConsumptionSeries.from_api(
            {
                "unite": "m3",
                "consommations": [
                    {"date": "2024-01-03", "valeur": 0.1},
                    {"date": "2024-01-20", "valeur": 0.2},
                ],
            }
        ),
        OCEAConsumptionSeries.from_api(
            {"unite": "m3", "consommations": [{"date": "2024-01-03", "valeur": 0.1}]}
        ),
    ]
    meter = _meter("2024-01-01")
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(
        OCEAData(
            totals={},
            meters={
                meter.identifier: _build_meter_data(
                    meter,
                    {"unite": "m3", "consommations": [{"date": "2024-03-10", "valeur": 0.3}]},
                )
            },
        )
    )
    with patch(
        "custom_components.ocea_smart_building.history.dt_util.now",
        return_value=datetime(2024, 3, 12, tzinfo=UTC),
    ):
        await OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )._async_sync()
        await async_recorder_block_till_done(hass)
        await history_store(hass, entry.entry_id).async_remove()
        await OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )._async_sync()
        await async_recorder_block_till_done(hass)
    statistic_id = _meter_statistic_id("local", meter)
    metadata = await get_instance(hass).async_add_executor_job(
        partial(get_metadata, hass, statistic_ids={statistic_id})
    )
    rows = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2024, 1, 1, tzinfo=UTC),
        None,
        {statistic_id},
        "hour",
        None,
        {"sum", "state"},
    )
    assert set(metadata) == {statistic_id}
    assert [row["sum"] for row in rows[statistic_id]] == pytest.approx(
        [0, 0.1, 0.3, 0.6]
    )


@pytest.mark.usefixtures("enable_custom_integrations", "real_recorder")
async def test_reinstall_restores_separate_dwelling_and_meter_statistics(
    hass: HomeAssistant,
) -> None:
    """Reinstalling one dwelling retains its statistics and leaves another intact."""
    client = AsyncMock(spec=OCEAApiClient)
    client.get_dwelling_details.side_effect = dwelling_details
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [
            {"logementId": local_id, "dateDebut": "2024-01-01T00:00:00Z", "dateFin": None}
            for local_id in ("local-a", "local-b")
        ]
    })
    client.get_pds.side_effect = lambda local_id: [
        OCEAPdsData.from_api({"id": pds_id, "fluide": CETC_FLUID})
        for pds_id in (("shared", "second") if local_id == "local-a" else ("shared",))
    ]
    client.get_appareils.side_effect = lambda payload: [
        OCEADeviceData.from_api({"pdsId": pds_id, "datePose": "2024-01-01"})
        for pds_id in payload["pdsIds"]
    ]
    client.get_consumptions.return_value = []
    client.get_dwelling_fluids.return_value = [CETC_FLUID]

    def pds_response(local_id, pds_id, payload):
        value = 2 if pds_id == "shared" else 3
        readings = [{"date": "2024-03-10", "valeur": value}]
        if payload["debut"].startswith("2024-01"):
            readings.insert(0, {"date": "2024-01-02", "valeur": 1})
        return OCEAConsumptionSeries.from_api({"unite": "kWh", "consommations": readings})

    client.get_pds_consumption.side_effect = pds_response
    client.get_dwelling_consumption.return_value = OCEAConsumptionSeries.from_api({
        "unite": "kWh",
        "consommations": [
            {"date": "2024-01-02", "valeur": 4},
            {"date": "2024-03-10", "valeur": 5},
        ],
    })

    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        unique_id="resident-id",
        data={CONF_EMAIL: "resident@example.com", CONF_PASSWORD: "secret"},
        subentries_data=[
            {
                "data": {CONF_LOCAL_ID: local_id},
                "subentry_type": SUBENTRY_TYPE_DWELLING,
                "title": f"Logement {index}",
                "unique_id": local_id,
            }
            for index, local_id in enumerate(("local-a", "local-b"), 1)
        ],
    )
    entry.add_to_hass(hass)
    with (
        patch("custom_components.ocea_smart_building.OCEAApiClient", return_value=client),
        patch("custom_components.ocea_smart_building.OCEAHistoryManager", autospec=True),
        patch(
            "custom_components.ocea_smart_building.history.dt_util.now",
            return_value=datetime(2024, 3, 12, tzinfo=UTC),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        for local_id in ("local-a", "local-b"):
            dwelling = next(
                item
                for item in entry.runtime_data.dwellings.values()
                if item.local_id == local_id
            )
            await OCEAHistoryManager(
                hass,
                client,
                dwelling.coordinator,
                local_id,
                history_storage_key(local_id),
            )._async_sync()
        await async_recorder_block_till_done(hass)

        for local_id in ("local-a", "local-b"):
            stored = await history_store(hass, history_storage_key(local_id)).async_load()
            _, histories = _load_histories(stored)
            assert histories
            assert all(
                _occupation_period_key(OccupationPeriod(date(2024, 1, 1), None))
                in history.periods
                for history in histories.values()
            )
        local_a_subentry_id = next(
            subentry_id
            for subentry_id, dwelling in entry.runtime_data.dwellings.items()
            if dwelling.local_id == "local-a"
        )
        assert hass.config_entries.async_remove_subentry(entry, local_a_subentry_id)
        await hass.async_block_till_done()
        assert await history_store(hass, history_storage_key("local-a")).async_load() is None
        assert await history_store(hass, history_storage_key("local-b")).async_load() is not None

        assert hass.config_entries.async_add_subentry(
            entry,
            ConfigSubentry(
                data=MappingProxyType({CONF_LOCAL_ID: "local-a"}),
                subentry_type=SUBENTRY_TYPE_DWELLING,
                title="Logement 1",
                unique_id="local-a",
            ),
        )
        await hass.async_block_till_done()
        replacement_dwelling = next(
            item
            for item in entry.runtime_data.dwellings.values()
            if item.local_id == "local-a"
        )
        await OCEAHistoryManager(
            hass,
            client,
            replacement_dwelling.coordinator,
            "local-a",
            history_storage_key("local-a"),
        )._async_sync()
        await async_recorder_block_till_done(hass)

        ids = {
            _dwelling_statistic_id(local_id, CETC_FLUID)
            for local_id in ("local-a", "local-b")
        } | {
            _meter_statistic_id(local_id, _meter(fluid=CETC_FLUID, pds_id=pds_id))
            for local_id, pds_id in (
                ("local-a", "shared"), ("local-a", "second"), ("local-b", "shared")
            )
        }
        metadata = await get_instance(hass).async_add_executor_job(
            partial(get_metadata, hass, statistic_ids=ids)
        )
        rows = await get_instance(hass).async_add_executor_job(
            statistics_during_period, hass, datetime(2024, 1, 1, tzinfo=UTC),
            None, ids, "hour", None, {"sum", "state"},
        )
        assert set(metadata) == set(rows) == ids
        assert all(item[1]["unit_of_measurement"] == UnitOfEnergy.KILO_WATT_HOUR for item in metadata.values())
        for local_id in ("local-a", "local-b"):
            assert [row["sum"] for row in rows[_dwelling_statistic_id(local_id, CETC_FLUID)]] == [0, 4, 9]
            shared_id = _meter_statistic_id(local_id, _meter(fluid=CETC_FLUID, pds_id="shared"))
            assert [row["sum"] for row in rows[shared_id]] == [0, 1, 3]
        second_id = _meter_statistic_id("local-a", _meter(fluid=CETC_FLUID, pds_id="second"))
        assert [row["sum"] for row in rows[second_id]] == [0, 1, 4]
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_multi_occupation_sync_persists_and_skips_vacancy(
    hass: HomeAssistant,
) -> None:
    """Sync separated occupations into one series and resume without redownloading."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    meter = _meter("2024-01-01")
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [
            {
                "logementId": "local",
                "dateDebut": "2024-01-01T00:00:00Z",
                "dateFin": "2024-03-31T00:00:00Z",
            },
            {
                "logementId": "local",
                "dateDebut": "2024-07-01T00:00:00Z",
                "dateFin": "2024-09-30T00:00:00Z",
            },
        ],
    })
    client.get_dwelling_fluids.return_value = []
    client.get_pds_consumption.side_effect = [
        OCEAConsumptionSeries.from_api({
            "unite": "m3",
            "consommations": [
                {"date": "2024-01-31", "valeur": 1},
                {"date": "2024-03-31", "valeur": 2},
            ],
        }),
        OCEAConsumptionSeries.from_api({
            "unite": "m3",
            "consommations": [
                {"date": "2024-07-31", "valeur": 3},
                {"date": "2024-09-30", "valeur": 4},
            ],
        }),
    ]
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(
        OCEAData(
            totals={},
            meters={
                meter.identifier: OCEAMeterReading(meter=meter, value=None, latest_date=None)
            },
        )
    )
    now = datetime(2024, 10, 1, tzinfo=UTC)
    with (
        patch(
            "custom_components.ocea_smart_building.history.dt_util.now",
            return_value=now,
        ),
        patch("custom_components.ocea_smart_building.history.async_add_external_statistics") as add,
    ):
        synchronizer = OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )
        await synchronizer._async_sync()

        restarted = OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )
        await restarted._async_sync()

    payloads = [call.args[2] for call in client.get_pds_consumption.call_args_list]
    assert [(payload["debut"][:10], payload["fin"][:10]) for payload in payloads] == [
        ("2024-01-01", "2024-03-31"),
        ("2024-07-01", "2024-09-30"),
    ]
    assert not any(
        "2024-04-" in payload["debut"] or "2024-06-" in payload["fin"]
        for payload in payloads
    )
    assert add.call_count >= 2
    assert all(
        call.args[1]["statistic_id"] == _meter_statistic_id("local", meter)
        for call in add.call_args_list
    )
    assert restarted._histories is not None
    history = restarted._histories[_meter_statistic_id("local", meter)]
    assert history.days[date(2024, 1, 31)] == Decimal(1)
    assert history.days[date(2024, 3, 31)] == Decimal(2)
    assert history.days[date(2024, 7, 31)] == Decimal(3)
    assert history.days[date(2024, 9, 30)] == Decimal(4)


async def test_multi_occupation_error_does_not_block_second_period(
    hass: HomeAssistant,
) -> None:
    """Keep synchronizing later occupations after an earlier period fails."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    meter = _meter("2024-01-01")
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [
            {
                "logementId": "local",
                "dateDebut": "2024-01-01T00:00:00Z",
                "dateFin": "2024-03-31T00:00:00Z",
            },
            {
                "logementId": "local",
                "dateDebut": "2024-07-01T00:00:00Z",
                "dateFin": "2024-09-30T00:00:00Z",
            },
        ],
    })
    client.get_dwelling_fluids.return_value = []
    client.get_pds_consumption.side_effect = [
        OCEAApiError("temporary period failure"),
        OCEAConsumptionSeries.from_api({
            "unite": "m3",
            "consommations": [{"date": "2024-07-31", "valeur": 3}],
        }),
    ]
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(
        OCEAData(
            totals={},
            meters={
                meter.identifier: OCEAMeterReading(meter=meter, value=None, latest_date=None)
            },
        )
    )
    with (
        patch(
            "custom_components.ocea_smart_building.history.dt_util.now",
            return_value=datetime(2024, 10, 1, tzinfo=UTC),
        ),
        patch("custom_components.ocea_smart_building.history.async_add_external_statistics"),
    ):
        synchronizer = OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )
        await synchronizer._async_sync()

    assert client.get_pds_consumption.await_count == 2
    assert synchronizer._histories is not None
    key = _meter_statistic_id("local", meter)
    assert synchronizer._histories[key].days[date(2024, 7, 31)] == Decimal(3)
    period_histories = synchronizer._histories[key].periods
    assert len(period_histories) == 2
    assert all(
        period.retry_count > 0
        for period_key, period in period_histories.items()
        if period.start == date(2024, 1, 1)
    )


@pytest.fixture
def separated_occupations() -> OCEAResident:
    """Provide two occupations separated by three vacant months."""
    return OCEAResident.from_api(
        {
            "resident": {"id": "resident-id"},
            "occupations": [
                {
                    "logementId": "local",
                    "dateDebut": "2024-01-01T00:00:00Z",
                    "dateFin": "2024-03-31T00:00:00Z",
                },
                {
                    "logementId": "local",
                    "dateDebut": "2024-07-01T00:00:00Z",
                    "dateFin": "2024-09-30T00:00:00Z",
                },
            ],
        }
    )


async def test_multi_occupation_preserves_cached_vacancy_days(
    hass: HomeAssistant,
    separated_occupations: OCEAResident,
) -> None:
    """Preserve already cached consumption even when it falls in a gap."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    coordinator = _coordinator(hass, client, entry)
    manager = OCEAHistoryManager(hass, client, coordinator, "local", entry.entry_id)
    first = OccupationPeriod(date(2024, 1, 1), date(2024, 3, 31))
    second = OccupationPeriod(date(2024, 7, 1), date(2024, 9, 30))
    key = _dwelling_statistic_id("local", "EauFroide")
    manager._generation = "generation"
    manager._histories = {
        key: MeterHistory(
            start=date(2024, 1, 1),
            days={
                date(2024, 1, 15): Decimal(1),
                date(2024, 5, 15): Decimal(99),
            },
            periods={
                _occupation_period_key(first): MeterPeriodHistory(
                    start=first.start,
                    end=first.end,
                    cursor=date(2024, 4, 1),
                ),
                _occupation_period_key(second): MeterPeriodHistory(
                    start=second.start,
                    end=second.end,
                    cursor=date(2024, 10, 1),
                ),
            },
        )
    }

    with patch(
        "custom_components.ocea_smart_building.history.async_add_external_statistics"
    ) as add:
        await manager._async_sync_series(
            "EauFroide",
            (first, second),
            date(2024, 10, 1),
            datetime(2024, 10, 2, tzinfo=UTC),
            None,
            _dwelling_statistic_id("local", "EauFroide"),
        )

    history = manager._histories[key]
    assert history.days == {
        date(2024, 1, 15): Decimal(1),
        date(2024, 5, 15): Decimal(99),
    }
    assert add.call_args is not None
    statistics = add.call_args.args[2]
    assert any(row["start"].date() == date(2024, 5, 15) for row in statistics)


def _separated_consumption(
    local_id: str,
    fluid: str,
    payload: OCEAConsumptionRequest,
) -> OCEAConsumptionSeries:
    """Generate daily consumption only inside the two occupied periods."""
    assert local_id == "local"
    assert fluid == "EauFroide"
    start = date.fromisoformat(payload["debut"][:10])
    end = date.fromisoformat(payload["fin"][:10])
    assert (date(2024, 1, 1) <= start <= end <= date(2024, 3, 31)) or (
        date(2024, 7, 1) <= start <= end <= date(2024, 9, 30)
    )
    return OCEAConsumptionSeries.from_api(
        {
            "unite": "m3",
            "consommations": [
                {
                    "date": (start + timedelta(days=offset)).isoformat(),
                    "valeur": 1 if start.month <= 3 else 2,
                }
                for offset in range((end - start).days + 1)
            ],
        }
    )


async def test_future_occupation_requests_stop_at_last_complete_day(
    hass: HomeAssistant,
) -> None:
    """A future end stays stable while requests follow completed days."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api(
        {
            "resident": {"id": "resident-id"},
            "occupations": [
                {
                    "logementId": "local",
                    "dateDebut": "2024-01-01T00:00:00Z",
                    "dateFin": "2024-12-31T00:00:00Z",
                }
            ],
        }
    )
    client.get_dwelling_fluids.return_value = ["EauFroide"]
    client.get_dwelling_consumption.return_value = OCEAConsumptionSeries.from_api(
        {
            "unite": "m3",
            "consommations": [],
        }
    )
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(OCEAData(totals={}, meters={}))
    manager = OCEAHistoryManager(hass, client, coordinator, "local", entry.entry_id)
    with patch(
        "custom_components.ocea_smart_building.history.dt_util.now",
        side_effect=[
            datetime(2024, 7, 15, tzinfo=UTC),
            datetime(2024, 7, 16, tzinfo=UTC),
        ],
    ):
        await manager._async_sync()
        await manager._async_sync()

    requests = [call.args[2] for call in client.get_dwelling_consumption.call_args_list]
    assert [(item["debut"][:10], item["fin"][:10]) for item in requests] == [
        ("2024-01-01", "2024-07-14"),
        ("2024-07-13", "2024-07-15"),
    ]
    assert manager._histories is not None
    periods = manager._histories[_dwelling_statistic_id("local", "EauFroide")].periods
    assert len(periods) == 1
    assert next(iter(periods.values())).end == date(2024, 12, 31)


async def test_multi_occupation_resumes_partial_period_from_persistent_store(
    hass: HomeAssistant,
    separated_occupations: OCEAResident,
) -> None:
    """After a 413 split, resume only the unfinished occupation after restart."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = separated_occupations
    client.get_dwelling_fluids.return_value = ["EauFroide"]

    def consume(
        local_id: str,
        fluid: str,
        payload: OCEAConsumptionRequest,
    ) -> OCEAConsumptionSeries:
        if payload["debut"].startswith("2024-07-01") and payload["fin"].startswith(
            "2024-09-30"
        ):
            raise OCEAApiError("request too large", status=413)
        return _separated_consumption(local_id, fluid, payload)

    client.get_dwelling_consumption.side_effect = consume
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(OCEAData(totals={}, meters={}))
    statistic_id = _dwelling_statistic_id("local", "EauFroide")
    with (
        patch(
            "custom_components.ocea_smart_building.history.dt_util.now",
            return_value=datetime(2024, 10, 1, tzinfo=UTC),
        ),
        patch(
            "custom_components.ocea_smart_building.history.async_add_external_statistics"
        ),
    ):
        manager = OCEAHistoryManager(hass, client, coordinator, "local", entry.entry_id)
        await manager._async_sync()
        saved = await history_store(hass, entry.entry_id).async_load()
        _, histories = _load_histories(saved)
        history = histories[statistic_id]
        periods = {period.start: period for period in history.periods.values()}
        assert len(periods) == 2
        assert periods[date(2024, 1, 1)].cursor == date(2024, 4, 1)
        assert periods[date(2024, 7, 1)].cursor == date(2024, 8, 16)
        assert len(history.days) == 91 + 46

        restarted = OCEAHistoryManager(
            hass, client, coordinator, "local", entry.entry_id
        )
        await restarted._async_sync()

    requests = [call.args[2] for call in client.get_dwelling_consumption.call_args_list]
    assert [(item["debut"][:10], item["fin"][:10]) for item in requests] == [
        ("2024-01-01", "2024-03-31"),
        ("2024-07-01", "2024-09-30"),
        ("2024-07-01", "2024-08-15"),
        ("2024-08-16", "2024-09-30"),
    ]
    assert restarted._histories is not None
    history = restarted._histories[statistic_id]
    assert len(history.days) == 91 + 92
    assert sum(history.days.values()) == 91 + 92 * 2
    assert all(not date(2024, 4, 1) <= day <= date(2024, 6, 30) for day in history.days)
    assert history.periods[
        _occupation_period_key(OccupationPeriod(date(2024, 7, 1), date(2024, 9, 30)))
    ].cursor == date(2024, 10, 1)


@pytest.mark.usefixtures("real_recorder")
async def test_multi_occupation_publishes_one_recorder_series_across_restart(
    hass: HomeAssistant,
    separated_occupations: OCEAResident,
) -> None:
    """Recorder is updated when an earlier occupation appears after initial publication."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{
            "logementId": "local",
            "dateDebut": "2024-01-01T00:00:00Z",
            "dateFin": "2024-03-31T00:00:00Z",
        }],
    })
    client.get_dwelling_fluids.return_value = ["EauFroide"]
    client.get_dwelling_consumption.side_effect = _separated_consumption
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(OCEAData(totals={}, meters={}))
    statistic_id = _dwelling_statistic_id("local", "EauFroide")

    async def recorder_rows() -> list:
        result = await get_instance(hass).async_add_executor_job(
            statistics_during_period,
            hass,
            datetime(2023, 12, 31, tzinfo=UTC),
            None,
            {statistic_id},
            "hour",
            None,
            {"sum", "state"},
        )
        return result[statistic_id]

    with patch(
        "custom_components.ocea_smart_building.history.dt_util.now",
        return_value=datetime(2024, 10, 1, tzinfo=UTC),
    ):
        manager = OCEAHistoryManager(hass, client, coordinator, "local", entry.entry_id)
        await manager._async_sync()
        await async_recorder_block_till_done(hass)
        initially_published = await recorder_rows()

        client.get_resident.return_value = separated_occupations
        updated = OCEAHistoryManager(hass, client, coordinator, "local", entry.entry_id)
        await updated._async_sync()
        await async_recorder_block_till_done(hass)
        after_update = await recorder_rows()

        restarted = OCEAHistoryManager(
            hass, client, coordinator, "local", entry.entry_id
        )
        await restarted._async_sync()
        await async_recorder_block_till_done(hass)
        after_restart = await recorder_rows()

    metadata = await get_instance(hass).async_add_executor_job(
        partial(get_metadata, hass)
    )
    assert {key for key in metadata if key.startswith(f"{DOMAIN}:")} == {statistic_id}
    assert client.get_dwelling_consumption.await_count == 2
    assert after_restart == after_update
    assert len(initially_published) == 92
    assert [row["sum"] for row in initially_published] == pytest.approx(
        [0] + list(range(1, 92))
    )
    assert len(after_restart) == 1 + 91 + 92
    assert [row["state"] for row in after_restart] == [0] + [1] * 91 + [2] * 92
    assert [row["sum"] for row in after_restart] == (
        [0] + list(range(1, 92)) + list(range(93, 276, 2))
    )
    days = [
        datetime.fromtimestamp(row["start"], UTC)
        .astimezone(ZoneInfo("Europe/Paris"))
        .date()
        for row in after_restart[1:]
    ]
    assert days == (
        [date(2024, 1, 1) + timedelta(days=offset) for offset in range(91)]
        + [date(2024, 7, 1) + timedelta(days=offset) for offset in range(92)]
    )


async def test_invalid_cache_rebuilds_without_changing_statistic_id(
    hass: HomeAssistant,
) -> None:
    """Rebuild structurally invalid cache data without creating a new series."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    await history_store(hass, entry.entry_id).async_save({"generation": "bad", "meters": []})
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{"logementId": "local", "dateDebut": "2024-03-01T00:00:00Z", "dateFin": None}]
    })
    meter = _meter("2024-03-01")
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(
        OCEAData(
            totals={},
            meters={
                meter.identifier: _build_meter_data(
                    meter,
                    {"unite": "m3", "consommations": [{"date": "2024-03-10", "valeur": 0.3}]},
                )
            },
        )
    )
    synchronizer = OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )
    with (
        patch(
            "custom_components.ocea_smart_building.history.dt_util.now",
            return_value=datetime(2024, 3, 12, tzinfo=UTC),
        ),
        patch("custom_components.ocea_smart_building.history.async_add_external_statistics") as add,
    ):
        await synchronizer._async_sync()
    assert add.call_args.args[1]["statistic_id"] == _meter_statistic_id("local", meter)


async def test_backfill_progress_advances_across_restart_without_five_hour_gate(
    hass: HomeAssistant,
) -> None:
    """Resume the next backfill chunk immediately after a synchronizer restart."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{"logementId": "local", "dateDebut": "2023-10-01T00:00:00Z", "dateFin": None}]
    })
    client.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api(
        {"unite": "m3", "consommations": []}
    )
    meter = _meter("2023-10-01")
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(
        OCEAData(
            totals={},
            meters={
                meter.identifier: _build_meter_data(
                    meter,
                    {"unite": "m3", "consommations": [{"date": "2024-03-10", "valeur": 0.3}]},
                )
            },
        )
    )
    with (
        patch(
            "custom_components.ocea_smart_building.history.dt_util.now",
            side_effect=[
                datetime(2024, 3, 12, 0, 0, tzinfo=UTC),
                datetime(2024, 3, 12, 4, 59, tzinfo=UTC),
                datetime(2024, 3, 12, 5, 0, tzinfo=UTC),
            ],
        ),
        patch("custom_components.ocea_smart_building.history.async_add_external_statistics"),
    ):
        await OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )._async_sync()
        restarted = OCEAHistoryManager(
            hass, client, coordinator, entry.data[CONF_LOCAL_ID], entry.entry_id
        )
        await restarted._async_sync()
        assert client.get_pds_consumption.await_count == 2
        await restarted._async_sync()
    assert client.get_pds_consumption.await_count == 3
    payloads = [call.args[2] for call in client.get_pds_consumption.call_args_list]
    assert payloads[0]["debut"].startswith("2023-10-01")
    assert payloads[0]["fin"].startswith("2023-12-31")
    assert payloads[1]["debut"].startswith("2024-01-01")
    assert payloads[1]["fin"].startswith("2024-03-11")


def test_history_store_keeps_entry_scoped_storage_key(hass: HomeAssistant) -> None:
    """Keep the persisted path unchanged and separate for each config entry."""
    first = history_store(hass, "entry-1")
    assert first.key == f"{DOMAIN}_history.entry-1"
    assert first.version == 1
    assert history_store(hass, "entry-2").key != first.key


def test_manager_uses_injected_local_id_and_storage_key(hass: HomeAssistant) -> None:
    """Use explicit dependencies without requiring a config entry."""
    manager = OCEAHistoryManager(
        hass, AsyncMock(), AsyncMock(), "injected", "custom-key"
    )
    assert manager.local_id == "injected"
    assert manager.store.key == f"{DOMAIN}_history.custom-key"


async def test_recent_history_correction_replaces_cached_value(hass: HomeAssistant) -> None:
    """A corrected API recheck replaces a recent cached value and publishes it."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    meter = _meter("2024-03-01")
    key = _meter_statistic_id("local", meter)
    period = OccupationPeriod(date(2024, 3, 1), None)
    period_key = _occupation_period_key(period)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({
        "unite": "m3",
        "consommations": [{"date": "2024-03-10", "valeur": 0.5}],
    })
    coordinator = _coordinator(hass, client, entry)
    manager = OCEAHistoryManager(hass, client, coordinator, "local", entry.entry_id)
    manager._generation = "generation"
    manager._histories = {
        key: MeterHistory(
            start=date(2024, 3, 1),
            days={date(2024, 3, 10): Decimal("0.1")},
            periods={
                period_key: MeterPeriodHistory(
                    start=date(2024, 3, 1),
                    end=None,
                    cursor=date(2024, 3, 12),
                    recheck_cursor=date(2024, 3, 1),
                    last_recent_recheck=date(2024, 3, 10),
                )
            },
        )
    }

    await manager._async_sync_series_period(
        "EauFroide",
        period,
        date(2024, 3, 11),
        datetime(2024, 3, 12, tzinfo=UTC),
        OCEAMeterReading(meter, None, None),
        key,
    )

    assert manager._histories[key].days[date(2024, 3, 10)] == Decimal("0.5")


async def test_old_history_correction_replaces_cached_value(hass: HomeAssistant) -> None:
    """A due weekly recheck replaces an old cached value."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    meter = _meter("2024-01-01")
    key = _meter_statistic_id("local", meter)
    period = OccupationPeriod(date(2024, 1, 1), None)
    period_key = _occupation_period_key(period)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({
        "unite": "m3",
        "consommations": [{"date": "2024-01-10", "valeur": 0.8}],
    })
    coordinator = _coordinator(hass, client, entry)
    manager = OCEAHistoryManager(hass, client, coordinator, "local", entry.entry_id)
    manager._generation = "generation"
    manager._histories = {
        key: MeterHistory(
            start=date(2024, 1, 1),
            days={date(2024, 1, 10): Decimal("0.2")},
            periods={
                period_key: MeterPeriodHistory(
                    start=date(2024, 1, 1),
                    end=None,
                    cursor=date(2024, 3, 12),
                    recheck_cursor=date(2024, 1, 1),
                    last_old_recheck=date(2024, 3, 1),
                    request_floor=date(2024, 1, 1),
                )
            },
        )
    }

    await manager._async_sync_series_period(
        "EauFroide",
        period,
        date(2024, 3, 11),
        datetime(2024, 3, 12, tzinfo=UTC),
        OCEAMeterReading(meter, None, None),
        key,
    )

    assert manager._histories[key].days[date(2024, 1, 10)] == Decimal("0.8")


async def test_coordinator_reuse_preserves_corrected_cached_value(hass: HomeAssistant) -> None:
    """Coordinator reuse fills gaps without overwriting a corrected cached value."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    meter = _meter("2024-03-01")
    key = _meter_statistic_id("local", meter)
    period = OccupationPeriod(date(2024, 3, 1), None)
    period_key = _occupation_period_key(period)
    client = AsyncMock(spec=OCEAApiClient)
    coordinator = _coordinator(hass, client, entry)
    manager = OCEAHistoryManager(hass, client, coordinator, "local", entry.entry_id)
    manager._generation = "generation"
    manager._histories = {
        key: MeterHistory(
            start=date(2024, 3, 1),
            days={date(2024, 3, 10): Decimal("0.5")},
            periods={
                period_key: MeterPeriodHistory(
                    start=date(2024, 3, 1),
                    end=None,
                    cursor=date(2024, 3, 10),
                    recheck_cursor=date(2024, 3, 10),
                    last_recent_recheck=date(2024, 3, 11),
                )
            },
        )
    }
    reading = _build_meter_data(meter, {
        "unite": "m3",
        "consommations": [
            {"date": "2024-03-10", "valeur": 0.3},
            {"date": "2024-03-11", "valeur": 0.4},
        ],
    })

    await manager._async_sync_series_period(
        "EauFroide",
        period,
        date(2024, 3, 11),
        datetime(2024, 3, 12, tzinfo=UTC),
        reading,
        key,
    )

    client.get_pds_consumption.assert_not_awaited()
    assert manager._histories[key].days[date(2024, 3, 10)] == Decimal("0.5")
    assert manager._histories[key].days[date(2024, 3, 11)] == Decimal("0.4")


async def test_incomplete_history_response_preserves_missing_cached_values(
    hass: HomeAssistant,
) -> None:
    """An incomplete response keeps absent and invalid historical values."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    entry.add_to_hass(hass)
    meter = _meter("2024-03-01")
    key = _meter_statistic_id("local", meter)
    period = OccupationPeriod(date(2024, 3, 1), None)
    period_key = _occupation_period_key(period)
    client = AsyncMock(spec=OCEAApiClient)
    client.get_pds_consumption.return_value = OCEAConsumptionSeries.from_api({
        "unite": "m3",
        "consommations": [
            {"date": "2024-03-10", "valeur": 0.5},
            {"date": "2024-03-11", "valeur": "invalid"},
        ],
    })
    coordinator = _coordinator(hass, client, entry)
    manager = OCEAHistoryManager(hass, client, coordinator, "local", entry.entry_id)
    manager._generation = "generation"
    manager._histories = {
        key: MeterHistory(
            start=date(2024, 3, 1),
            days={
                date(2024, 3, 10): Decimal("0.1"),
                date(2024, 3, 11): Decimal("0.2"),
                date(2024, 3, 12): Decimal("0.3"),
            },
            periods={
                period_key: MeterPeriodHistory(
                    start=date(2024, 3, 1),
                    end=None,
                    cursor=date(2024, 3, 1),
                    recheck_cursor=date(2024, 3, 1),
                )
            },
        )
    }

    await manager._async_sync_series_period(
        "EauFroide",
        period,
        date(2024, 3, 11),
        datetime(2024, 3, 12, tzinfo=UTC),
        OCEAMeterReading(meter, None, None),
        key,
    )

    history = manager._histories[key]
    assert history.days[date(2024, 3, 10)] == Decimal("0.5")
    assert history.days[date(2024, 3, 11)] == Decimal("0.2")
    assert history.days[date(2024, 3, 12)] == Decimal("0.3")


@pytest.mark.parametrize("invalid_from", [date(2024, 3, 8), date(2024, 3, 12)])
async def test_permanently_invalid_day_does_not_block_newer_dwelling_days(
    hass: HomeAssistant, invalid_from: date
) -> None:
    """Keep importing new days when one day is invalid from the start or later on."""
    invalid_day = date(2024, 3, 2)
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_LOCAL_ID: "local"})
    client = AsyncMock(spec=OCEAApiClient)
    client.get_resident.return_value = OCEAResident.from_api({
        "resident": {"id": "resident-id"},
        "occupations": [{"logementId": "local", "dateDebut": "2024-03-01T00:00:00Z", "dateFin": None}],
    })
    client.get_dwelling_fluids.return_value = ["EauFroide"]
    coordinator = _coordinator(hass, client, entry)
    coordinator.async_set_updated_data(OCEAData(totals={}, meters={}))
    manager = OCEAHistoryManager(hass, client, coordinator, "local", entry.entry_id)
    now = datetime(2024, 3, 8, 12, tzinfo=UTC)

    async def consumption(
        _local_id: str, _fluid: str, payload: OCEAConsumptionRequest
    ) -> OCEAConsumptionSeries:
        start = date.fromisoformat(payload["debut"][:10])
        end = date.fromisoformat(payload["fin"][:10])
        days = [start + timedelta(days=offset) for offset in range((end - start).days + 1)]
        return OCEAConsumptionSeries.from_api({
            "unite": "m3",
            "consommations": [
                {
                    "date": day.isoformat(),
                    "valeur": None if day == invalid_day and now.date() >= invalid_from else 0.1,
                }
                for day in days
            ],
        })

    client.get_dwelling_consumption.side_effect = consumption
    with (
        patch(
            "custom_components.ocea_smart_building.history.dt_util.now",
            side_effect=lambda: now,
        ),
        patch("custom_components.ocea_smart_building.history.async_add_external_statistics"),
    ):
        while now.date() < date(2024, 3, 22):
            await manager._async_sync()
            last_complete_day = now.date() - timedelta(days=1)
            delay = manager._backfill_delay(now, last_complete_day)
            now += timedelta(days=1) if delay is None else timedelta(seconds=delay)

    assert manager._histories is not None
    days = manager._histories[_dwelling_statistic_id("local", "EauFroide")].days
    expected = {date(2024, 3, day) for day in range(1, 21)}
    if invalid_from <= date(2024, 3, 8):
        expected.remove(invalid_day)
    assert set(days) == expected


@pytest.mark.parametrize("kind", ["backfill", "recent_backfill", "recent", "older"])
@pytest.mark.parametrize("failure", ["error", "incomplete"])
async def test_last_retry_skips_range_unless_backfill_never_answered(
    hass: HomeAssistant, kind: str, failure: str
) -> None:
    """Give up after five failures, but never skip days OCEA has not returned."""
    manager = _history_manager(hass)
    manager._generation = "generation"
    occupation = OccupationPeriod(date(2024, 1, 1), None)
    statistic_id = _dwelling_statistic_id("local", "EauFroide")
    now = datetime(2024, 3, 11, tzinfo=UTC)
    start, end = (
        (date(2024, 1, 1), date(2024, 3, 7))
        if kind == "older"
        else (date(2024, 3, 8), date(2024, 3, 10))
    )
    advances = kind in ("backfill", "recent_backfill")
    cursor = start if advances else date(2024, 3, 11)
    period = MeterPeriodHistory(
        occupation.start,
        None,
        cursor,
        next_request=now,
        recheck_cursor=occupation.start,
        retry_count=4,
        last_old_recheck=date(2024, 3, 1),
        request_floor=occupation.start,
        retry_start=start,
        retry_end=end,
        retry_kind=kind,
    )
    manager._histories = {
        statistic_id: MeterHistory(
            occupation.start, periods={_occupation_period_key(occupation): period}
        )
    }
    manager.client.get_dwelling_consumption.side_effect = [
        OCEAApiError("permanent")
        if failure == "error"
        else OCEAConsumptionSeries.from_api({
            "unite": "m3",
            "consommations": [{"date": start.isoformat(), "valeur": None}],
        })
    ]

    await manager._async_sync_series_period(
        "EauFroide", occupation, date(2024, 3, 10), now, None, statistic_id
    )

    if advances and failure == "error":
        assert period.cursor == cursor
        assert period.retry_kind == kind
        assert period.retry_count == 5
        assert period.next_request == now + timedelta(days=1)
        return
    assert period.cursor == date(2024, 3, 11)
    assert period.retry_kind is None
    assert period.retry_count == 0
    assert period.next_request is None
    if kind == "older":
        assert period.last_old_recheck == date(2024, 3, 10)
    if kind in ("recent", "recent_backfill"):
        assert period.last_recent_recheck == end
