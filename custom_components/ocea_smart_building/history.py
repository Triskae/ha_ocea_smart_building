"""Synchronize dated OCEA consumption as external statistics."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from typing import Final, Literal, cast
from uuid import uuid4

from aiohttp import ClientError
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    DOMAIN,
    PDS_FLUID_METADATA,
)
from .coordinator import (
    OCEADailyConsumption,
    OCEADataUpdateCoordinator,
    OCEAMeterReading,
    consumption_day,
)
from .ocea import OCEAApiClient, OCEAApiError, OCEAAuthError, OCEAMeter, OCEAResident
from .ocea.const import OCEA_TIME_ZONE
from .ocea.models import (
    OCEAConsumptionRequest,
    OCEAConsumptionSeries,
    parse_reading_date,
)

_LOGGER = logging.getLogger(__name__)
_LEGACY_CHUNK_DAYS: Final = 90
_MAX_CHUNK_DAYS: Final = 366
_MAX_CONCURRENT_REQUESTS: Final = 3
_MAX_RETRIES: Final = 5
_RETRY_BASE_SECONDS: Final = 60
_RETRY_MAX_SECONDS: Final = 21_600
_RECENT_OVERLAP_DAYS: Final = 3
_OLD_HISTORY_RECHECK_DAYS: Final = 7
_DAILY_SYNC_INTERVAL: Final = timedelta(days=1)
_RESTORE_STATISTICS_LIMIT: Final = 100_000

type RetryKind = Literal["backfill", "recent", "recent_backfill", "older"]


def history_store(hass: HomeAssistant, storage_key: str) -> Store[dict[str, object]]:
    """Create the private store of historical readings for a storage key."""
    return Store(hass, 1, f"{DOMAIN}_history.{storage_key}", private=True, atomic_writes=True)


def history_storage_key(local_id: str) -> str:
    """Return a stable, dwelling-scoped Store key without exposing its identifier."""
    return sha256(local_id.encode()).hexdigest()


@dataclass(slots=True)
class MeterHistory:
    """Persisted consumption and next unprocessed date for a single meter."""

    start: date
    days: dict[date, Decimal] = field(default_factory=dict)
    periods: dict[str, MeterPeriodHistory] = field(default_factory=dict)
    initial_starts: set[date] = field(default_factory=set, compare=False)


@dataclass(frozen=True, slots=True)
class OccupationPeriod:
    """A validated, bounded occupation period for history synchronization."""

    start: date
    end: date | None


@dataclass(slots=True)
class MeterPeriodHistory:
    """Persisted progress with an effective start that may follow the occupation end."""

    start: date
    end: date | None
    cursor: date
    next_request: datetime | None = None
    recheck_cursor: date | None = None
    retry_count: int = 0
    chunk_days: int | None = None
    last_old_recheck: date | None = None
    last_recent_recheck: date | None = None
    request_floor: date | None = None
    retry_start: date | None = None
    retry_end: date | None = None
    retry_kind: RetryKind | None = None


def _api_date(value: object) -> date:
    """Parse an OCEA calendar date without exposing the source value."""
    if not isinstance(value, str):
        raise OCEAApiError("Missing or invalid OCEA date")
    try:
        if len(value) == 10:
            return date.fromisoformat(value)
        return datetime.fromisoformat(value).date()
    except ValueError as err:
        raise OCEAApiError("Missing or invalid OCEA date") from err


def _occupation_periods(
    resident: OCEAResident, local_id: str, calendar_day: date
) -> tuple[OccupationPeriod, ...]:
    """Validate and sort all known occupation periods for a dwelling."""
    periods: list[OccupationPeriod] = []
    for dwelling in resident.dwellings:
        if dwelling.id != local_id:
            continue
        for occupation in dwelling.occupations:
            if occupation.start is None:
                raise OCEAApiError("Invalid OCEA occupation start date")
            start = occupation.start.date()
            if occupation.end is None:
                if not occupation.open_ended:
                    raise OCEAApiError("Invalid OCEA occupation end date")
                end = None
            else:
                end = occupation.end.date()
                if end < start:
                    raise OCEAApiError("Invalid OCEA occupation period")
            periods.append(OccupationPeriod(start=start, end=end))
    periods.sort(
        key=lambda period: (
            period.start,
            period.end if period.end is not None else date.max,
        )
    )
    for index, period in enumerate(periods):
        if period.end is not None and period.end < period.start:
            raise OCEAApiError("Invalid OCEA occupation period")
        if index:
            previous = periods[index - 1]
            previous_end = previous.end if previous.end is not None else date.max
            if period.start <= previous_end:
                raise OCEAApiError(
                    "Overlapping OCEA occupation periods; No unique active OCEA occupation"
                )
    periods = tuple(period for period in periods if period.start <= calendar_day)
    if not periods:
        raise OCEAApiError("No valid OCEA occupation periods")
    return periods


def _occupation_period_key(period: OccupationPeriod) -> str:
    """Build a dwelling-scoped key from the occupation's original start."""
    return sha256(period.start.isoformat().encode()).hexdigest()


def _occupation_retrieval_end(
    period: OccupationPeriod, last_complete_day: date
) -> date:
    """Return the inclusive last date that may be queried for an occupation."""
    return min(
        period.end if period.end is not None else last_complete_day,
        last_complete_day,
    )


def _history_start(occupation_start: date, meter: OCEAMeter) -> date:
    """Bound a meter's history by both occupation and device installation."""
    return max(occupation_start, _api_date(meter.installation_date))


def _period_end(
    start: date,
    limit: date,
    chunk_days: int | None,
) -> date:
    """Return the inclusive end of a calendar-year period."""
    end = date(start.year, 12, 31)
    if chunk_days is not None:
        end = min(end, start + timedelta(days=chunk_days - 1))
    return min(end, limit)


def _dwelling_history_start(
    occupation_start: date, fluid: str, readings: Iterable[OCEAMeterReading]
) -> date:
    """Bound dwelling history by the earliest known installation for the fluid."""
    dates: list[date] = []
    matched = False
    invalid = False
    for reading in readings:
        if reading.meter.pds.fluid != fluid:
            continue
        matched = True
        try:
            dates.append(_api_date(reading.meter.installation_date))
        except OCEAApiError:
            invalid = True
    if not matched:
        _LOGGER.warning("No meter found for one OCEA dwelling fluid; using occupation start")
    elif invalid:
        if dates:
            _LOGGER.warning(
                "Missing or invalid meter installation date for one OCEA dwelling fluid; "
                "using the earliest valid date"
            )
        else:
            _LOGGER.warning(
                "No valid meter installation date for one OCEA dwelling fluid; "
                "using occupation start"
            )
    if not dates:
        return occupation_start
    return max(occupation_start, min(dates))


def _history_id(local_id: str, meter: OCEAMeter) -> str:
    """Build a stable fluid-independent key from the dwelling and measurement point."""
    return sha256(f"{local_id}\0{meter.identifier}".encode()).hexdigest()


def _dwelling_history_id(local_id: str) -> str:
    """Build a stable fluid-independent key for one dwelling."""
    return sha256(local_id.encode()).hexdigest()


def _meter_statistic_id(local_id: str, meter: OCEAMeter) -> str:
    """Return the Recorder ID of a PDS consumption series."""
    return f"{DOMAIN}:{_history_id(local_id, meter)}_consumption"


def _dwelling_statistic_id(local_id: str, fluid: str) -> str:
    """Return the Recorder ID of a dwelling consumption series."""
    key = _dwelling_history_id(local_id)
    return f"{DOMAIN}:{key}_{PDS_FLUID_METADATA[fluid].fluid_key}_consumption"


def _meter_metadata(
    local_id: str, meter: OCEAMeter, statistic_id: str
) -> StatisticMetaData:
    """Build Recorder metadata for an existing PDS series."""
    fluid_metadata = PDS_FLUID_METADATA[meter.pds.fluid]
    serial_number = meter.serial_number or _history_id(local_id, meter)[:8]
    return StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name=(
            f"OCEA - {local_id} - {serial_number} - "
            f"{fluid_metadata.statistic_display_label} consumption"
        ),
        source=DOMAIN,
        statistic_id=statistic_id,
        unit_class=fluid_metadata.statistic_unit_class,
        unit_of_measurement=fluid_metadata.statistic_unit_of_measurement,
    )


def _dwelling_metadata(
    local_id: str, fluid: str, statistic_id: str
) -> StatisticMetaData:
    """Build Recorder metadata for a dwelling consumption series."""
    fluid_metadata = PDS_FLUID_METADATA[fluid]
    return StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name=f"OCEA - {local_id} - {fluid_metadata.statistic_display_label} consumption",
        source=DOMAIN,
        statistic_id=statistic_id,
        unit_class=fluid_metadata.statistic_unit_class,
        unit_of_measurement=fluid_metadata.statistic_unit_of_measurement,
    )


def _decimal_value(value: object) -> Decimal:
    """Validate a non-negative, finite consumption value."""
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        raise OCEAApiError("Invalid daily consumption value")
    try:
        result = Decimal(str(value).replace(",", "."))
    except InvalidOperation as err:
        raise OCEAApiError("Invalid daily consumption value") from err
    if not result.is_finite() or result < 0:
        raise OCEAApiError("Invalid daily consumption value")
    return result


def _parse_daily_response(
    response: OCEAConsumptionSeries,
    expected_unit: str,
    period: tuple[date, date] | None = None,
) -> tuple[tuple[OCEADailyConsumption, ...], bool]:
    """Validate a daily response and retain individually valid readings."""
    if response.unit != expected_unit:
        raise OCEAApiError("Unsupported daily consumption unit")
    raw_items = response.raw.get("consommations")
    if not isinstance(raw_items, list):
        raise OCEAApiError("Invalid daily consumption list")
    seen: set[date] = set()
    for raw_item in raw_items:
        if not isinstance(raw_item, dict):
            continue
        if raw_item.get("consentement") is False:
            raise OCEAApiError("OCEA does not provide consent for daily consumption")
        parsed_date = parse_reading_date(raw_item.get("date"))
        if parsed_date is None:
            continue
        day = consumption_day(parsed_date)
        if day in seen:
            raise OCEAApiError("Duplicate daily consumption date")
        if period is not None and not period[0] <= day <= period[1]:
            raise OCEAApiError("Daily consumption lies outside the requested period")
        seen.add(day)
    readings: list[OCEADailyConsumption] = []
    complete = response.complete
    for item in response.items:
        if (
            item.date is None
            or item.value is None
            or not item.value.is_finite()
            or item.value < 0
        ):
            complete = False
            continue
        readings.append(OCEADailyConsumption(consumption_day(item.date), item.value, item.consent))
    return tuple(readings), complete


def _current_daily_readings(
    reading: OCEAMeterReading, expected_unit: str, last_complete_day: date
) -> tuple[OCEADailyConsumption, ...]:
    """Validate coordinator readings before reusing them for history."""
    if reading.unit != expected_unit or reading.daily_consumptions is None:
        raise OCEAApiError("Invalid current daily consumption unit or readings")
    seen: set[date] = set()
    for item in reading.daily_consumptions:
        if (
            item.consent is False
            or item.day in seen
            or not last_complete_day.replace(day=1)
            <= item.day
            <= last_complete_day
            or not item.value.is_finite()
            or item.value < 0
        ):
            raise OCEAApiError("Invalid current daily consumption")
        seen.add(item.day)
    return reading.daily_consumptions


def _load_histories(data: dict[str, object] | None) -> tuple[str, dict[str, MeterHistory]]:
    """Validate persisted history before using it."""
    if data is None:
        return uuid4().hex, {}
    generation = data.get("generation")
    meters = data.get("meters")
    if not isinstance(generation, str) or not generation or not isinstance(meters, dict):
        raise OCEAApiError("Invalid persisted consumption history")
    histories: dict[str, MeterHistory] = {}
    for key, raw in meters.items():
        if not isinstance(key, str) or not isinstance(raw, dict):
            raise OCEAApiError("Invalid persisted consumption history")
        start = _api_date(raw.get("start"))
        raw_days = raw.get("days")
        if not isinstance(raw_days, dict):
            raise OCEAApiError("Invalid persisted consumption history")
        days: dict[date, Decimal] = {}
        for day, value in raw_days.items():
            parsed_day = _api_date(day)
            if parsed_day < start:
                raise OCEAApiError("Invalid persisted consumption history")
            days[parsed_day] = _decimal_value(value)
        period_histories: dict[str, MeterPeriodHistory] = {}
        raw_periods = raw.get("periods", {})
        if not isinstance(raw_periods, dict):
            raise OCEAApiError("Invalid persisted consumption history")
        for period_key, raw_period in raw_periods.items():
            if not isinstance(period_key, str) or not isinstance(raw_period, dict):
                raise OCEAApiError("Invalid persisted consumption history")
            period_start = _api_date(raw_period.get("start"))
            period_end = (
                _api_date(raw_period["end"])
                if raw_period.get("end") is not None
                else None
            )
            period_cursor = _api_date(raw_period.get("cursor"))
            period_recheck = (
                _api_date(raw_period["recheck_cursor"])
                if raw_period.get("recheck_cursor") is not None
                else period_start
            )
            period_next_request = None
            raw_period_next = raw_period.get("next_request")
            if raw_period_next is not None:
                if not isinstance(raw_period_next, str):
                    raise OCEAApiError("Invalid persisted consumption history")
                try:
                    period_next_request = datetime.fromisoformat(raw_period_next)
                except ValueError as err:
                    raise OCEAApiError("Invalid persisted consumption history") from err
                if period_next_request.utcoffset() is None:
                    raise OCEAApiError("Invalid persisted consumption history")
            period_retry = raw_period.get("retry_count", 0)
            period_chunk = raw_period.get("chunk_days")
            if not isinstance(period_retry, int) or isinstance(period_retry, bool):
                raise OCEAApiError("Invalid persisted consumption history")
            if period_chunk is not None and (
                not isinstance(period_chunk, int)
                or isinstance(period_chunk, bool)
                or not 1 <= period_chunk <= _MAX_CHUNK_DAYS
            ):
                raise OCEAApiError("Invalid persisted consumption history")
            if period_chunk == _LEGACY_CHUNK_DAYS:
                period_chunk = None
            period_last_recheck = (
                _api_date(raw_period["last_old_recheck"])
                if raw_period.get("last_old_recheck") is not None
                else None
            )
            period_last_recent_recheck = (
                _api_date(raw_period["last_recent_recheck"])
                if raw_period.get("last_recent_recheck") is not None
                else None
            )
            period_floor = (
                _api_date(raw_period["request_floor"])
                if raw_period.get("request_floor") is not None
                else period_start
            )
            retry_start = (
                _api_date(raw_period["retry_start"])
                if raw_period.get("retry_start") is not None
                else None
            )
            retry_end = (
                _api_date(raw_period["retry_end"])
                if raw_period.get("retry_end") is not None
                else None
            )
            retry_kind = raw_period.get("retry_kind")
            if (
                (retry_start is None) != (retry_end is None)
                or (retry_start is None) != (retry_kind is None)
                or (retry_start is not None and retry_end is not None and retry_start > retry_end)
                or retry_kind not in (None, "backfill", "recent", "recent_backfill", "older")
                or (retry_start is not None and retry_start < period_start)
                or (
                    retry_end is not None and period_end is not None
                    and retry_end > period_end
                )
                or (retry_kind is not None and (period_retry < 1 or period_next_request is None))
            ):
                raise OCEAApiError("Invalid persisted consumption history")
            retry_kind = cast(RetryKind | None, retry_kind)
            if (
                period_cursor < period_start
                or period_recheck < period_start
                or (
                    period_last_recent_recheck is not None
                    and period_last_recent_recheck < period_start
                )
            ):
                raise OCEAApiError("Invalid persisted consumption history")
            period_histories[period_key] = MeterPeriodHistory(
                period_start,
                period_end,
                period_cursor,
                period_next_request,
                period_recheck,
                period_retry,
                period_chunk,
                period_last_recheck,
                period_last_recent_recheck,
                period_floor,
                retry_start,
                retry_end,
                retry_kind,
            )
        histories[key] = MeterHistory(
            start,
            days,
            period_histories,
        )
    return generation, histories


def _serialize_histories(
    generation: str, histories: dict[str, MeterHistory]
) -> dict[str, object]:
    """Serialize histories without storing account identifiers or credentials."""
    return {
        "generation": generation,
        "meters": {
            key: {
                "start": history.start.isoformat(),
                "days": {day.isoformat(): str(value) for day, value in history.days.items()},
                "periods": {
                    period_key: {
                        "start": period.start.isoformat(),
                        "end": period.end.isoformat() if period.end is not None else None,
                        "cursor": period.cursor.isoformat(),
                        "recheck_cursor": (
                            period.recheck_cursor.isoformat()
                            if period.recheck_cursor
                            else period.start.isoformat()
                        ),
                        "next_request": (
                            period.next_request.isoformat()
                            if period.next_request
                            else None
                        ),
                        "retry_count": period.retry_count,
                        "chunk_days": period.chunk_days,
                        "last_old_recheck": (
                            period.last_old_recheck.isoformat()
                            if period.last_old_recheck
                            else None
                        ),
                        "last_recent_recheck": (
                            period.last_recent_recheck.isoformat()
                            if period.last_recent_recheck
                            else None
                        ),
                        "request_floor": (
                            period.request_floor.isoformat()
                            if period.request_floor
                            else period.start.isoformat()
                        ),
                        "retry_start": (
                            period.retry_start.isoformat() if period.retry_start else None
                        ),
                        "retry_end": period.retry_end.isoformat() if period.retry_end else None,
                        "retry_kind": period.retry_kind,
                    }
                    for period_key, period in history.periods.items()
                },
            }
            for key, history in histories.items()
        }
    }


def _daily_statistics(
    start_day: date,
    days: dict[date, Decimal],
    changed_since: date | None = None,
    initial_starts: set[date] | None = None,
) -> list[StatisticData]:
    """Build cumulative hourly statistics, assigning each daily value to its day."""
    if not days:
        return []

    def day_hour(day: date) -> datetime:
        next_midnight = datetime.combine(day + timedelta(days=1), time.min, tzinfo=OCEA_TIME_ZONE)
        return (dt_util.as_utc(next_midnight) - timedelta(hours=1)).replace(
            minute=0, second=0, microsecond=0
        )

    result: list[StatisticData] = []
    starts = initial_starts if initial_starts is not None else {start_day}
    for initial_start in starts:
        if changed_since is None or initial_start > changed_since:
            result.append(
                StatisticData(
                    start=day_hour(initial_start) - timedelta(hours=1),
                    state=0,
                    sum=float(sum(
                        (value for day, value in days.items() if day < initial_start),
                        Decimal(0),
                    )),
                )
            )
    total = Decimal(0)
    for day, value in sorted(days.items()):
        total += value
        if changed_since is None or day >= changed_since:
            result.append(
                StatisticData(start=day_hour(day), state=float(value), sum=float(total))
            )
    return sorted(result, key=lambda item: item["start"])


class OCEAHistoryManager:
    """Backfill and update external statistics for meters and dwelling fluids."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: OCEAApiClient,
        coordinator: OCEADataUpdateCoordinator,
        local_id: str,
        storage_key: str,
    ) -> None:
        self.hass = hass
        self.client = client
        self.coordinator = coordinator
        self.local_id = local_id
        self.store = history_store(hass, storage_key)
        self._task: asyncio.Task[None] | None = None
        self._stop_lock = asyncio.Lock()
        self._stopped = False
        self._histories: dict[str, MeterHistory] | None = None
        self._generation: str | None = None
        self._published: set[str] = set()
        self._recorder_checked: set[str] = set()
        self._active_series: set[str] = set()
        self._occupation_periods: tuple[OccupationPeriod, ...] | None = None
        self._dwelling_fluids: tuple[str, ...] | None = None
        self._discovery_checked_at: datetime | None = None
        self._global_retry_count = 0
        self._global_next_request: datetime | None = None
        self._request_semaphore = asyncio.Semaphore(_MAX_CONCURRENT_REQUESTS)
        self._store_lock = asyncio.Lock()
        self._sync_lock = asyncio.Lock()

    @property
    def diagnostics(self) -> dict[str, bool | int]:
        """Return non-sensitive status for this dwelling's history worker."""
        histories = self._histories or {}
        return {
            "worker_running": self._task is not None and not self._task.done(),
            "worker_stopped": self._stopped,
            "active_series_count": len(self._active_series),
            "tracked_series_count": len(histories),
            "retrying_series_count": sum(
                period.retry_count > 0
                for history in histories.values()
                for period in history.periods.values()
            ),
            "global_retry_count": self._global_retry_count,
        }

    async def _async_restore_history(
        self, statistic_id: str, start: date, last_complete_day: date
    ) -> MeterHistory | None:
        """Recover cached daily values from Recorder before an API backfill."""
        statistics = await self.hass.async_add_executor_job(
            get_last_statistics,
            self.hass,
            _RESTORE_STATISTICS_LIMIT,
            statistic_id,
            False,
            {"state", "sum"},
        )
        rows = statistics.get(statistic_id, [])
        if not rows:
            return None

        days: dict[date, Decimal] = {}
        initial_starts: set[date] = set()
        history_start = start
        for row in rows:
            timestamp = row.get("start")
            state = row.get("state")
            if (
                isinstance(timestamp, bool)
                or not isinstance(timestamp, (int, float))
                or isinstance(state, bool)
                or not isinstance(state, (int, float))
            ):
                continue
            local_start = dt_util.utc_from_timestamp(timestamp).astimezone(OCEA_TIME_ZONE)
            if local_start.hour == 22 and state == 0:
                initial_starts.add(local_start.date())
                history_start = min(history_start, local_start.date())
            elif (
                local_start.hour == 23
                and local_start.date() <= last_complete_day
            ):
                try:
                    days[local_start.date()] = _decimal_value(state)
                except OCEAApiError:
                    _LOGGER.warning("Ignoring one invalid restored OCEA statistic value")
                    continue
                history_start = min(history_start, local_start.date())

        if not days and not initial_starts:
            return None
        _LOGGER.debug("Restored %d OCEA daily readings from Recorder", len(days))
        return MeterHistory(
            history_start,
            days,
            initial_starts=initial_starts,
        )

    @callback
    def async_start(self) -> None:
        """Start the dwelling-scoped backfill and daily synchronization worker."""
        if self._stopped:
            return
        if self._task is not None and not self._task.done():
            return
        self._task = self.hass.async_create_background_task(
            self._async_run(), "OCEA consumption history"
        )

    async def async_stop(self) -> None:
        """Stop the history worker and wait for its cleanup."""
        async with self._stop_lock:
            if self._stopped:
                return
            self._stopped = True
            if (task := self._task) is None:
                return
            if not task.done():
                task.cancel("OCEA history manager stopping")
            try:
                await task
            except asyncio.CancelledError:
                current_task = asyncio.current_task()
                if current_task is not None and current_task.cancelling():
                    raise

    async def _async_run(self) -> None:
        """Run backfill continuously, then synchronize once per day."""
        while True:
            failed = False
            try:
                await self._async_sync()
            except Exception as err:  # noqa: BLE001
                _LOGGER.error(
                    "Unexpected error synchronizing OCEA consumption history (%s)",
                    type(err).__name__,
                )
                failed = True

            try:
                now_utc = dt_util.utcnow()
                local_now = now_utc.astimezone(OCEA_TIME_ZONE)
                last_complete_day = local_now.date() - timedelta(days=1)
                if (
                    self._global_next_request is not None
                    and self._global_next_request > now_utc
                ):
                    delay = (self._global_next_request - now_utc).total_seconds()
                elif (
                    retry_delay := self._backfill_delay(
                        now_utc, last_complete_day
                    )
                ) is not None:
                    delay = retry_delay
                elif self._has_pending_backfill(last_complete_day):
                    delay = 0
                else:
                    delay = _DAILY_SYNC_INTERVAL.total_seconds()
            except Exception as err:  # noqa: BLE001
                _LOGGER.error(
                    "Unable to schedule OCEA consumption history synchronization (%s)",
                    type(err).__name__,
                )
                delay = _RETRY_BASE_SECONDS

            if failed:
                delay = max(delay, _RETRY_BASE_SECONDS)
            await asyncio.sleep(delay)

    def _has_pending_backfill(self, last_complete_day: date) -> bool:
        """Return whether a known series has unprocessed consolidated days."""
        if self._histories is None:
            return False
        for key in self._active_series:
            history = self._histories.get(key)
            if history is None:
                continue
            if any(
                period.cursor <= min(last_complete_day, period.end or last_complete_day)
                for period in history.periods.values()
            ):
                return True
        return False

    def _backfill_delay(
        self, now_utc: datetime, last_complete_day: date
    ) -> float | None:
        """Return the earliest persisted retry delay, if any."""
        if self._histories is None:
            return None
        retries: list[float] = []
        for key in self._active_series:
            history = self._histories.get(key)
            if history is None:
                continue
            for period in history.periods.values():
                period_limit = min(last_complete_day, period.end or last_complete_day)
                if period.next_request is not None and period.next_request <= now_utc:
                    return 0
                if period.cursor <= period_limit and (
                    period.next_request is None
                    or period.next_request <= now_utc
                ):
                    return 0
                if period.next_request is not None and period.next_request > now_utc:
                    retries.append(
                        (period.next_request - now_utc).total_seconds()
                    )
        return max(1.0, min(retries)) if retries else None

    async def _async_sync(self) -> None:
        """Synchronize each meter and dwelling fluid independently."""
        async with self._sync_lock:
            await self._async_sync_locked()

    async def _async_sync_locked(self) -> None:
        """Perform one pass over all discovered statistics series."""
        self._active_series = set()
        data = self.coordinator.data
        if data is None:
            return
        now_utc = dt_util.now()
        try:
            if self._histories is None:
                try:
                    self._generation, self._histories = _load_histories(
                        await self.store.async_load()
                    )
                except OCEAApiError as err:
                    _LOGGER.warning(
                        "Invalid cached OCEA history; rebuilding from the API: %s", err
                    )
                    self._generation = uuid4().hex
                    self._histories = {}
                    await self.store.async_save(
                        _serialize_histories(self._generation, self._histories)
                    )
            local_now = now_utc.astimezone(OCEA_TIME_ZONE)
            now_utc = dt_util.as_utc(local_now)
            if (
                self._global_next_request is not None
                and now_utc < self._global_next_request
            ):
                return
            refresh_discovery = (
                self._discovery_checked_at is None
                or now_utc - self._discovery_checked_at
                >= _DAILY_SYNC_INTERVAL
            )
            if refresh_discovery:
                calendar_day = local_now.date()
                occupation_periods = _occupation_periods(
                    await self.client.get_resident(), self.local_id, calendar_day
                )
                dwelling_fluids = tuple(
                    await self.client.get_dwelling_fluids(self.local_id)
                )
                self._occupation_periods = occupation_periods
                self._dwelling_fluids = dwelling_fluids
                self._discovery_checked_at = now_utc
            if self._occupation_periods is None or self._dwelling_fluids is None:
                raise OCEAApiError("OCEA history discovery is unavailable")
            occupation_periods = self._occupation_periods
            dwelling_fluids = self._dwelling_fluids
            last_complete_day = local_now.date() - timedelta(days=1)
            self._global_retry_count = 0
            self._global_next_request = None
        except OCEAApiError as err:
            self._set_global_retry(now_utc)
            _LOGGER.warning("Unable to synchronize OCEA consumption history: %s", err)
            return
        except OCEAAuthError:
            if self.coordinator.config_entry:
                self.coordinator.config_entry.async_start_reauth_if_available(self.hass)
            self._set_global_retry(now_utc)
            _LOGGER.warning("Unable to authenticate while synchronizing OCEA history")
            return
        except (ClientError, TimeoutError, OSError):
            self._set_global_retry(now_utc)
            _LOGGER.warning("Unable to synchronize OCEA consumption history")
            return

        unsupported_count = len(set(dwelling_fluids) - PDS_FLUID_METADATA.keys())
        if unsupported_count:
            _LOGGER.debug("Ignoring %d unsupported dwelling fluids", unsupported_count)
        series = [
            (
                "meter",
                reading,
                lambda reading=reading: self._async_sync_meter(
                    reading,
                    occupation_periods,
                    last_complete_day,
                    now_utc,
                ),
            )
            for reading in data.meters.values()
        ] + [
            (
                "dwelling",
                fluid,
                lambda fluid=fluid: self._async_sync_series(
                    fluid,
                    occupation_periods,
                    last_complete_day,
                    now_utc,
                    None,
                    _dwelling_statistic_id(self.local_id, fluid),
                    dwelling_readings=data.meters.values(),
                ),
            )
            for fluid in sorted(set(dwelling_fluids) & PDS_FLUID_METADATA.keys())
        ]
        self._active_series = set()

        async def sync_one(
            kind: str, series_item: object, sync: Callable[[], Awaitable[None]]
        ) -> tuple[str, object, Exception | None]:
            try:
                async with self._request_semaphore:
                    await sync()
            except Exception as err:  # noqa: BLE001
                # Wait for the other series before propagating unexpected errors.
                return kind, series_item, err
            return kind, series_item, None

        results = await asyncio.gather(
            *(sync_one(kind, item, sync) for kind, item, sync in series)
        )
        authentication_failed = False
        for kind, _, error in results:
            if error is None:
                continue
            if isinstance(error, OCEAAuthError):
                authentication_failed = True
                _LOGGER.warning("Unable to authenticate while synchronizing OCEA history")
            elif isinstance(error, OCEAApiError):
                _LOGGER.warning("Unable to synchronize one OCEA %s history: %s", kind, error)
            elif isinstance(error, (ClientError, TimeoutError, OSError)):
                _LOGGER.warning("Unable to synchronize one OCEA %s history", kind)
            else:
                raise error
        if authentication_failed:
            if self.coordinator.config_entry:
                self.coordinator.config_entry.async_start_reauth_if_available(self.hass)
            self._set_global_retry(now_utc)
            return

    async def _async_sync_meter(
        self,
        reading: OCEAMeterReading,
        occupation_periods: tuple[OccupationPeriod, ...],
        last_complete_day: date,
        now_utc: datetime,
    ) -> None:
        """Synchronize one meter."""
        statistic_id = _meter_statistic_id(self.local_id, reading.meter)
        await self._async_sync_series(
            reading.meter.pds.fluid,
            occupation_periods,
            last_complete_day,
            now_utc,
            reading,
            statistic_id,
        )

    async def _async_sync_series(
        self,
        fluid: str,
        occupation_periods: tuple[OccupationPeriod, ...],
        last_complete_day: date,
        now_utc: datetime,
        reading: OCEAMeterReading | None,
        statistic_id: str,
        *,
        dwelling_readings: Collection[OCEAMeterReading] | None = None,
    ) -> None:
        """Update one series and publish recalculated cumulative sums."""
        periods = occupation_periods
        assert self._histories is not None
        assert self._generation is not None
        meter = reading.meter if reading is not None else None
        effective_starts = {
            period.start: (
                _history_start(period.start, meter)
                if meter is not None
                else _dwelling_history_start(period.start, fluid, dwelling_readings)
                if dwelling_readings is not None
                else period.start
            )
            for period in periods
        }

        history = self._histories.get(statistic_id)
        if statistic_id not in self._recorder_checked:
            start = min(effective_starts.values(), default=last_complete_day)
            restored = await self._async_restore_history(
                statistic_id, start, last_complete_day
            )
            if history is None:
                history = restored or MeterHistory(start=start)
            elif restored is not None:
                history.initial_starts.update(restored.initial_starts)
            self._histories[statistic_id] = history
            self._recorder_checked.add(statistic_id)
        assert history is not None

        before_days = history.days.copy()
        before_start = history.start

        def reconcile() -> bool:
            valid_keys: set[str] = set()
            valid_starts: list[date] = []
            for period in periods:
                period_key = _occupation_period_key(period)
                valid_keys.add(period_key)
                start = effective_starts[period.start]
                end = _occupation_retrieval_end(period, last_complete_day)
                if start <= end:
                    valid_starts.append(start)

            changed = set(history.periods) != valid_keys
            history.periods = {
                period_key: period_history
                for period_key, period_history in history.periods.items()
                if period_key in valid_keys
            }

            # Keep already published Recorder and cached values.  Occupation or
            # meter bounds may move, but deleting existing daily samples makes
            # cumulative sums regress on the next publication.
            if valid_starts:
                new_start = min(valid_starts)
                if new_start < history.start:
                    changed = True
                    history.start = new_start
            return changed

        if reconcile():
            async with self._store_lock:
                await self.store.async_save(
                    _serialize_histories(self._generation, self._histories)
                )

        for period in periods:
            await self._async_sync_series_period(
                fluid,
                period,
                last_complete_day,
                now_utc,
                reading,
                statistic_id,
                effective_start=effective_starts[period.start],
            )

        if reconcile():
            async with self._store_lock:
                await self.store.async_save(
                    _serialize_histories(self._generation, self._histories)
                )

        metadata = (
            _meter_metadata(self.local_id, meter, statistic_id)
            if meter
            else _dwelling_metadata(self.local_id, fluid, statistic_id)
        )
        changed_days = [
            day
            for day in set(before_days) | set(history.days)
            if before_days.get(day) != history.days.get(day)
        ]
        if not changed_days and statistic_id in self._published:
            return
        changed_since = (
            min(changed_days)
            if changed_days and statistic_id in self._published
            else None
        )
        if (
            not changed_days
            and statistic_id not in self._published
            and before_days
        ):
            changed_since = history.start
        if history.start < before_start:
            changed_since = min(
                (changed_since, history.start)
                if changed_since is not None
                else (history.start,)
            )
        if not history.initial_starts:
            history.initial_starts.add(before_start)
            changed_since = None
        statistics = _daily_statistics(
            history.start,
            history.days,
            changed_since,
            history.initial_starts,
        )
        if statistics:
            async_add_external_statistics(self.hass, metadata, statistics)
            self._published.add(statistic_id)

    async def _async_sync_series_period(
        self,
        fluid: str,
        occupation_period: OccupationPeriod,
        last_complete_day: date,
        now_utc: datetime,
        reading: OCEAMeterReading | None,
        statistic_id: str,
        *,
        effective_start: date | None = None,
    ) -> None:
        """Update one series for one bounded occupation period."""
        assert self._histories is not None
        assert self._generation is not None
        fluid_metadata = PDS_FLUID_METADATA.get(fluid)
        if fluid_metadata is None:
            raise OCEAApiError("Unsupported consumption fluid")
        expected_unit = fluid_metadata.api_unit
        meter = reading.meter if reading is not None else None
        start = effective_start if effective_start is not None else (
            _history_start(occupation_period.start, meter)
            if meter
            else occupation_period.start
        )
        effective_end = _occupation_retrieval_end(
            occupation_period,
            last_complete_day,
        )
        previous = self._histories[statistic_id]
        period = occupation_period
        period_key = _occupation_period_key(period)
        period_previous = previous.periods.get(period_key)
        if period_previous is not None and period_previous.end != occupation_period.end:
            period_previous.end = occupation_period.end
            if period_previous.retry_end is not None and occupation_period.end is not None:
                if (
                    period_previous.retry_start is not None
                    and period_previous.retry_start > occupation_period.end
                ):
                    self._clear_retry(period_previous)
                else:
                    period_previous.retry_end = min(
                        period_previous.retry_end, occupation_period.end
                    )
            async with self._store_lock:
                await self.store.async_save(
                    _serialize_histories(self._generation, self._histories)
                )
        if start > effective_end:
            return
        self._active_series.add(statistic_id)
        period_was_present = period_previous is not None
        if period_previous is None:
            period_previous = MeterPeriodHistory(
                start=start,
                end=occupation_period.end,
                cursor=start,
                recheck_cursor=start,
                request_floor=start,
            )
            previous.periods[period_key] = period_previous
        if start < period_previous.start:
            previous_recheck = period_previous.recheck_cursor or period_previous.start
            previous_floor = period_previous.request_floor or period_previous.start
            period_previous.start = start
            period_previous.cursor = min(period_previous.cursor, start)
            period_previous.recheck_cursor = min(previous_recheck, start)
            period_previous.request_floor = min(previous_floor, start)
        elif start > period_previous.start:
            period_previous.start = start
            period_previous.cursor = max(period_previous.cursor, start)
            period_previous.recheck_cursor = max(
                period_previous.recheck_cursor or start, start
            )
            period_previous.request_floor = max(period_previous.request_floor or start, start)
            if (
                period_previous.last_recent_recheck is not None
                and period_previous.last_recent_recheck < start
            ):
                period_previous.last_recent_recheck = None
            if period_previous.retry_start is not None:
                if period_previous.retry_end is not None and period_previous.retry_end < start:
                    self._clear_retry(period_previous)
                else:
                    period_previous.retry_start = max(period_previous.retry_start, start)
        if period_previous.cursor > effective_end and period_previous.last_old_recheck is None:
            period_previous.last_old_recheck = effective_end
        current_items = None
        if reading is not None:
            try:
                current_items = _current_daily_readings(
                    reading,
                    expected_unit,
                    last_complete_day + timedelta(days=1),
                )
            except OCEAApiError:
                _LOGGER.warning("Unable to use current daily readings for one OCEA meter")

        request_floor = period_previous.request_floor or period_previous.start
        closed = (
            occupation_period.end is not None
            and occupation_period.end <= last_complete_day
        )
        old_history_end = (
            effective_end
            if closed
            else min(
                effective_end,
                last_complete_day - timedelta(days=_RECENT_OVERLAP_DAYS),
            )
        )
        older_recheck_due = (
            period_previous.last_old_recheck is not None
            and last_complete_day - period_previous.last_old_recheck
            >= timedelta(days=_OLD_HISTORY_RECHECK_DAYS)
        ) and request_floor <= old_history_end
        recent_recheck_start = max(
            request_floor,
            effective_end - timedelta(days=_RECENT_OVERLAP_DAYS - 1),
        )
        has_cached_recent_days = any(
            recent_recheck_start <= day <= effective_end for day in previous.days
        )
        recent_recheck_due = (
            (
                period_was_present
                or period_previous.cursor > effective_end
                or has_cached_recent_days
            )
            and not closed
            and period_previous.retry_count == 0
            and period_previous.next_request is None
            and (
                period_previous.last_recent_recheck is None
                or last_complete_day > period_previous.last_recent_recheck
            )
            and period_previous.cursor >= recent_recheck_start
        )
        older_recheck = False
        recent_recheck = False
        if period_previous.retry_kind is not None:
            request_start = period_previous.retry_start
            end = period_previous.retry_end
            older_recheck = period_previous.retry_kind == "older"
            recent_recheck = period_previous.retry_kind in ("recent", "recent_backfill")
            advance_cursor = period_previous.retry_kind in ("backfill", "recent_backfill")
        elif period_previous.next_request is not None:
            advance_cursor = period_previous.cursor <= effective_end
            request_start = (
                period_previous.cursor
                if advance_cursor
                else period_previous.recheck_cursor or request_floor
            )
            if request_start > effective_end:
                request_start = request_floor
            end = _period_end(request_start, effective_end, period_previous.chunk_days)
            older_recheck = not advance_cursor
        elif (
            period_previous.cursor <= effective_end
            and older_recheck_due
            and period_previous.cursor > old_history_end
        ):
            request_start = period_previous.recheck_cursor or request_floor
            if request_start > old_history_end:
                request_start = request_floor
            end = _period_end(
                request_start, old_history_end, period_previous.chunk_days
            )
            older_recheck = True
            advance_cursor = False
        elif period_previous.cursor <= effective_end and recent_recheck_due:
            request_start = recent_recheck_start
            end = effective_end
            recent_recheck = True
            advance_cursor = True
        elif period_previous.cursor <= effective_end:
            request_start = period_previous.cursor
            end = _period_end(
                request_start, effective_end, period_previous.chunk_days
            )
            advance_cursor = True
        elif request_floor <= effective_end:
            if older_recheck_due:
                request_start = period_previous.recheck_cursor or request_floor
                if request_start > old_history_end:
                    request_start = request_floor
                end = _period_end(
                    request_start, old_history_end, period_previous.chunk_days
                )
                older_recheck = True
            elif recent_recheck_due:
                request_start = recent_recheck_start
                end = effective_end
                recent_recheck = True
            else:
                request_start = None
                end = None
            advance_cursor = False
        else:
            request_start = None
            end = None
            advance_cursor = False

        had_existing_current_day = (
            current_items is not None
            and any(item.day in previous.days for item in current_items)
        )
        if current_items is not None and period_previous.cursor <= effective_end:
            for item in current_items:
                if start <= item.day <= effective_end and item.day not in previous.days:
                    previous.days[item.day] = item.value

        current_days = {item.day for item in current_items or ()}
        reuse_current_month = (
            not recent_recheck
            and not older_recheck
            and reading is not None
            and current_items is not None
            and period_previous.retry_count == 0
            and period_previous.next_request is None
            and period_previous.cursor <= effective_end
            and period_previous.cursor
            >= (last_complete_day + timedelta(days=1)).replace(day=1)
            and (
                (
                    not period_was_present
                    and not had_existing_current_day
                    and any(start <= day <= effective_end for day in current_days)
                )
                or (
                    period_was_present
                    and all(
                        period_previous.cursor + timedelta(days=offset) in current_days
                        for offset in range(
                            (effective_end - period_previous.cursor).days + 1
                        )
                    )
                )
            )
        )
        if reuse_current_month:
            period_previous.cursor = max(
                period_previous.cursor,
                effective_end + timedelta(days=1),
            )
            period_previous.next_request = None
            if period_previous.last_old_recheck is None:
                period_previous.last_old_recheck = last_complete_day
            request_start = None
            end = None
            advance_cursor = False

        if (
            not reuse_current_month
            and request_start is not None
            and end is not None
            and (
                period_previous.next_request is None
                or now_utc >= period_previous.next_request
            )
        ):
            request_kind: RetryKind = (
                "older" if older_recheck else (
                    "recent_backfill" if recent_recheck and advance_cursor
                    else "recent" if recent_recheck else "backfill"
                )
            )
            received = False
            complete = False
            try:
                while True:
                    payload: OCEAConsumptionRequest = {
                        "debut": f"{request_start.isoformat()}T00:00:00.000Z",
                        "fin": f"{end.isoformat()}T23:59:59.999Z",
                        "granularity": "Day",
                    }
                    try:
                        if meter:
                            response = await self.client.get_pds_consumption(
                                self.local_id, meter.identifier, payload
                            )
                        else:
                            response = await self.client.get_dwelling_consumption(
                                self.local_id, fluid, payload
                            )
                        items, complete = _parse_daily_response(
                            response, expected_unit, (request_start, end)
                        )
                    except OCEAApiError as err:
                        if err.status != 413 or request_start >= end:
                            raise
                        range_days = (end - request_start).days + 1
                        period_previous.chunk_days = max(
                            1,
                            min(
                                period_previous.chunk_days or range_days,
                                range_days // 2,
                            ),
                        )
                        end = _period_end(
                            request_start,
                            end,
                            period_previous.chunk_days,
                        )
                        continue
                    break
                if any(not request_start <= item.day <= end for item in items):
                    raise OCEAApiError(
                        "Daily consumption lies outside the requested period"
                    )
                for item in items:
                    previous.days[item.day] = item.value
                received = True
                if not complete:
                    _LOGGER.warning("Incomplete OCEA history period")
            except OCEAApiError as err:
                _LOGGER.warning("Unable to retrieve one OCEA history period: %s", err)
            except (ClientError, TimeoutError, OSError):
                _LOGGER.warning("Unable to retrieve one OCEA history period")

            retries_exhausted = period_previous.retry_count >= _MAX_RETRIES - 1
            # A backfill must reach OCEA at least once; a recheck only refreshes known days.
            skippable = received or request_kind in ("recent", "older")
            if (received and complete) or (retries_exhausted and skippable):
                self._complete_request(
                    period_previous,
                    request_kind,
                    request_start,
                    end,
                    effective_end,
                    old_history_end,
                    last_complete_day,
                )
            else:
                self._set_retry(
                    period_previous, now_utc, request_start, end, request_kind
                )

        previous.start = min(previous.start, start)
        async with self._store_lock:
            await self.store.async_save(
                _serialize_histories(self._generation, self._histories)
            )

    @classmethod
    def _complete_request(
        cls,
        period_history: MeterPeriodHistory,
        request_kind: RetryKind,
        request_start: date,
        request_end: date,
        effective_end: date,
        old_history_end: date,
        last_complete_day: date,
    ) -> None:
        """Move past a range that succeeded or exhausted its retries."""
        next_day = request_end + timedelta(days=1)
        if request_kind in ("backfill", "recent_backfill"):
            if request_start <= period_history.cursor:
                period_history.cursor = max(period_history.cursor, next_day)
            if (
                period_history.cursor > effective_end
                and period_history.last_old_recheck is None
            ):
                period_history.last_old_recheck = last_complete_day
        if request_kind == "older":
            period_history.recheck_cursor = (
                period_history.request_floor or period_history.start
                if next_day > old_history_end
                else next_day
            )
            period_history.last_old_recheck = last_complete_day
        if request_kind in ("recent", "recent_backfill"):
            period_history.last_recent_recheck = request_end
        cls._clear_retry(period_history)

    @staticmethod
    def _clear_retry(period_history: MeterPeriodHistory) -> None:
        """Clear a completed or no longer applicable request."""
        period_history.retry_count = 0
        period_history.next_request = None
        period_history.retry_start = None
        period_history.retry_end = None
        period_history.retry_kind = None

    @staticmethod
    def _set_retry(
        period_history: MeterPeriodHistory,
        now_utc: datetime,
        request_start: date,
        request_end: date,
        request_kind: RetryKind,
    ) -> None:
        """Persist a bounded exponential delay for the failed range."""
        period_history.retry_count = min(
            period_history.retry_count + 1, _MAX_RETRIES
        )
        delay = (
            _DAILY_SYNC_INTERVAL.total_seconds()
            if period_history.retry_count >= _MAX_RETRIES
            else min(
                _RETRY_BASE_SECONDS * 2 ** (period_history.retry_count - 1),
                _RETRY_MAX_SECONDS,
            )
        )
        period_history.next_request = now_utc + timedelta(seconds=delay)
        period_history.retry_start = request_start
        period_history.retry_end = request_end
        period_history.retry_kind = request_kind

    def _set_global_retry(self, now_utc: datetime) -> None:
        """Back off failed resident or fluid discovery calls."""
        self._global_retry_count = min(self._global_retry_count + 1, _MAX_RETRIES)
        delay = (
            _DAILY_SYNC_INTERVAL.total_seconds()
            if self._global_retry_count >= _MAX_RETRIES
            else min(
                _RETRY_BASE_SECONDS * 2 ** (self._global_retry_count - 1),
                _RETRY_MAX_SECONDS,
            )
        )
        self._global_next_request = now_utc + timedelta(seconds=delay)
