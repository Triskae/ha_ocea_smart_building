"""DataUpdateCoordinator for OCEA Smart Building."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import TYPE_CHECKING

from aiohttp import ClientError, ClientSession
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CONF_LOCAL_ID,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    PDS_FLUID_METADATA,
)
from .ocea import (
    OCEAApiClient,
    OCEAApiError,
    OCEAAuthError,
    OCEADataError,
    OCEADwelling,
    OCEAMeter,
    is_temporary_api_error,
)
from .ocea.client import OCEADeviceList, OCEAPdsList
from .ocea.const import OCEA_TIME_ZONE
from .ocea.models import (
    OCEAConsumptionDataItem,
    OCEAConsumptionRequest,
    OCEAConsumptionSeries,
    OCEADashboardData,
    OCEADevice,
    OCEADeviceData,
    OCEAPdsData,
    OCEAUnclassifiedConsumptionData,
    OCEAWaterConsumptionData,
    parse_calendar_date,
)

if TYPE_CHECKING:
    from .history import OCEAHistoryManager


@dataclass(frozen=True, slots=True)
class OCEADailyConsumption:
    """One dated OCEA consumption value."""

    day: date
    value: Decimal
    consent: bool | None = None


@dataclass(frozen=True, slots=True)
class OCEAMeterReading:
    """Current-month consumption for one OCEA meter."""

    meter: OCEAMeter
    value: Decimal | None
    latest_date: date | datetime | None
    unit: str | None = None
    estimated_leak: Decimal | None = None
    consent: bool | None = None
    response_type: str | None = None
    daily_consumptions: tuple[OCEADailyConsumption, ...] | None = None
    fetch_succeeded: bool = True


@dataclass(frozen=True, slots=True)
class OCEAData:
    """Coordinator payload: dwelling totals and per-meter readings."""

    totals: dict[str, Decimal]
    meters: dict[str, OCEAMeterReading]


_LOGGER = logging.getLogger(__name__)


def consumption_day(value: date | datetime) -> date:
    """Return the OCEA calendar day for a date or timestamp."""
    return value.astimezone(OCEA_TIME_ZONE).date() if isinstance(value, datetime) else value


def daily_consumptions_from_series(
    response: OCEAConsumptionSeries,
) -> tuple[OCEADailyConsumption, ...] | None:
    """Convert complete typed readings to OCEA calendar days."""
    if not response.complete or "consommations" not in response.raw:
        return None
    readings: list[OCEADailyConsumption] = []
    for item in response.items:
        if item.date is None or item.value is None:
            return None
        day = consumption_day(item.date)
        readings.append(OCEADailyConsumption(day, item.value, item.consent))
    return tuple(readings)


def _current_month_payload(now: datetime) -> OCEAConsumptionRequest:
    """Build the daily consumption request for the current local month."""
    today = now.astimezone(OCEA_TIME_ZONE).date()
    return {
        "debut": f"{today.replace(day=1).isoformat()}T00:00:00.000Z",
        "fin": f"{today.isoformat()}T23:59:59.999Z",
        "granularity": "Day",
    }


def _build_meter_data(meter: OCEAMeter, response: OCEAConsumptionSeries) -> OCEAMeterReading:
    """Aggregate one PDS response while preserving its metadata."""
    total = Decimal(0)
    valid_items: list[tuple[date, OCEAConsumptionDataItem]] = []
    dated_items: list[tuple[date, OCEAConsumptionDataItem]] = []
    unknown_date = not response.complete
    for item in response.items:
        if item.date is None:
            unknown_date = True
            continue
        day = consumption_day(item.date)
        dated_items.append((day, item))
        if item.value is None:
            continue
        total += item.value
        valid_items.append((day, item))
    if len(valid_items) != len(response.items):
        _LOGGER.warning("Some meter readings were invalid; the consumption total may be incomplete")
    if (response.items or not response.complete) and not valid_items:
        return OCEAMeterReading(meter=meter, value=None, latest_date=None, unit=response.unit)

    latest_date: date | datetime | None = None
    latest_item: OCEAConsumptionDataItem | None = None
    if unknown_date:
        _LOGGER.warning("Some meter readings or dates are invalid; latest metadata is unavailable")
    elif dated_items:
        latest_day = max(day for day, _ in dated_items)
        candidates = [item for day, item in dated_items if day == latest_day]
        instants = [(item.date, item) for item in candidates if isinstance(item.date, datetime)]
        if instants and len(instants) != len(candidates):
            _LOGGER.warning("The latest meter reading date is ambiguous; metadata is unavailable")
            latest_date = latest_day
        elif instants:
            _, latest_item = max(
                enumerate(instants),
                key=lambda pair: (pair[1][0].astimezone(timezone.utc), pair[0]),
            )[1]
            latest_date = latest_item.date
        else:
            latest_item = candidates[-1]
            latest_date = latest_item.date
        if latest_item is not None and latest_item.value is None:
            _LOGGER.warning("The latest meter reading is invalid; metadata is unavailable")
            latest_item = None
    estimated_leak = (
        latest_item.estimated_leak
        if isinstance(latest_item, (OCEAWaterConsumptionData, OCEAUnclassifiedConsumptionData))
        else None
    )
    return OCEAMeterReading(
        meter=meter,
        value=total,
        latest_date=latest_date,
        unit=response.unit,
        estimated_leak=estimated_leak,
        consent=latest_item.consent if latest_item is not None else None,
        response_type=latest_item.response_type if latest_item is not None else None,
        daily_consumptions=daily_consumptions_from_series(response),
    )


def _as_update_error(err: Exception) -> Exception:
    """Translate a client error into the matching coordinator exception."""
    if isinstance(err, OCEAAuthError):
        return ConfigEntryAuthFailed(f"Authentication failed: {err}")
    if isinstance(err, OCEADataError):
        return ConfigEntryError(f"Invalid OCEA dwelling data: {err}")
    if isinstance(err, OCEAApiError):
        if err.status == 401:
            return ConfigEntryAuthFailed("OCEA account authentication failed")
        if not is_temporary_api_error(err):
            return ConfigEntryError(f"OCEA dwelling request failed: HTTP {err.status}")
        return UpdateFailed(f"Error fetching data: {err}")
    if isinstance(err, (ClientError, TimeoutError)):
        return UpdateFailed("Error connecting to OCEA")
    return UpdateFailed("Unexpected error fetching data")


class OCEADataUpdateCoordinator(DataUpdateCoordinator[OCEAData]):
    """Manage fetching OCEA consumption data."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: OCEAApiClient,
        config_entry: OCEAConfigEntry,
        dwelling: OCEADwelling,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=config_entry,
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
        )
        self.client = client
        self.dwelling = dwelling
        self._meters: dict[str, OCEAMeter] = {}
        self._pds_data: list[OCEAPdsData] = []
        self._ambiguous_pds_ids: set[str] = set()
        self._ambiguous_pds_codes: set[str] = set()
        self._uncertain_pds_ids: set[str] = set()
        self._incomplete_pds_codes: set[str] = set()
        self._unknown_pds_incomplete = False
        self._meters_discovered = False
        self._skip_discovery_refresh = False
        self._update_lock = asyncio.Lock()
        self._reported_pds_ids: set[str] = set()
        self._complete_pds_ids: set[str] | None = None
        self._pds_refresh_succeeded = False
        self._device_refresh_succeeded = False
        self._complete_device_ids: set[str] | None = None
        self._stopping = False
        self.device_data_available = False
        self.physical_devices: dict[str, tuple[OCEADevice, str]] = {}
        self.uncertain_device_pds_ids: set[str] = set()
        self._unavailable_meters: set[str] = set()

    @property
    def local_id(self) -> str:
        """Return the dwelling's OCEA identifier."""
        return self.dwelling.id

    @property
    def independent_device_inventory(self) -> bool:
        """Return whether complete devices can be published despite uncertain PDS."""
        return self._complete_pds_ids is None and self._complete_device_ids is not None

    async def _async_setup(self) -> None:
        """Discover supported dwelling meters before the first refresh."""
        try:
            self._meters = await self._discover_meters()
            self._meters_discovered = True
            self._skip_discovery_refresh = True
        except Exception as err:
            raise _as_update_error(err) from err

    async def _async_update_data(self) -> OCEAData:
        """Fetch data from the OCEA API."""
        async with self._update_lock:
            if self._stopping:
                raise UpdateFailed("OCEA dwelling is unloading")
            return await self._async_update_locked()

    async def async_stop(self) -> None:
        """Wait for an in-flight refresh before removing dwelling storage."""
        self._stopping = True
        async with self._update_lock:
            pass

    async def _async_update_locked(self) -> OCEAData:
        """Fetch data while serializing explicit device removal."""
        _LOGGER.debug("OCEA coordinator: starting data fetch")
        try:
            if not self._meters_discovered:
                self._meters = await self._discover_meters()
                self._meters_discovered = True
            elif self._skip_discovery_refresh:
                self._skip_discovery_refresh = False
            else:
                self._meters = await self._discover_meters()
            raw_data = await self.client.get_consumptions(self.local_id)
            payload = _current_month_payload(dt_util.now())
            meters = await self._fetch_readings(payload)
        except Exception as err:
            raise _as_update_error(err) from err

        data = OCEAData(totals=self._aggregate_totals(raw_data), meters=meters)
        _LOGGER.debug(
            "OCEA consumption data updated: %d aggregate values, %d individual meters",
            len(data.totals),
            len(data.meters),
        )
        return data

    async def async_remove_missing_pds(
        self, pds_id: str, can_remove: Callable[[], bool]
    ) -> bool:
        """Forget a point explicitly removed by the user, if it is not reported."""
        async with self._update_lock:
            if (
                self.config_entry is None
                or self.config_entry.state is not ConfigEntryState.LOADED
                or not self.last_update_success
                or not self._pds_refresh_succeeded
                or self._complete_pds_ids is None
                or pds_id in self._reported_pds_ids
                or not can_remove()
            ):
                return False
            self._forget_pds({pds_id})
            return True

    def _forget_pds(self, pds_ids: set[str]) -> None:
        """Forget removed points without touching their consumption history."""
        self._pds_data = [item for item in self._pds_data if item.id not in pds_ids]
        for pds_id in pds_ids:
            self._meters.pop(pds_id, None)
        self.uncertain_device_pds_ids.difference_update(pds_ids)
        self._uncertain_pds_ids.difference_update(pds_ids)
        self._unavailable_meters.difference_update(pds_ids)
        if self.data is not None and pds_ids.intersection(self.data.meters):
            self.async_set_updated_data(OCEAData(
                totals=self.data.totals,
                meters={
                    key: reading for key, reading in self.data.meters.items()
                    if key not in pds_ids
                },
            ))

    async def async_cleanup_missing_pds(
        self, subentry_id: str, *, during_setup: bool = False
    ) -> None:
        """Remove absent points after an unambiguous complete PDS response."""
        async with self._update_lock:
            entry = self.config_entry
            if (
                entry is None
                or (
                    entry.state is not ConfigEntryState.LOADED
                    and not (during_setup and entry.state is ConfigEntryState.SETUP_IN_PROGRESS)
                )
                or self._stopping
                or not self.last_update_success
                or not self._pds_refresh_succeeded
                or self._complete_pds_ids is None
                or subentry_id not in entry.subentries
            ):
                return
            registry = dr.async_get(self.hass)
            entities = er.async_get(self.hass)
            candidates: dict[str, list[dr.DeviceEntry]] = {}
            for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
                if subentry_id not in device.config_entries_subentries.get(entry.entry_id, set()):
                    continue
                for domain, identifier in device.identifiers:
                    if domain != DOMAIN:
                        continue
                    if identifier.startswith("device_"):
                        continue
                    if identifier.startswith("pds_") and device.entry_type is dr.DeviceEntryType.SERVICE:
                        pds_id = identifier.removeprefix("pds_")
                    elif identifier.startswith(f"{self.local_id}_") and device.entry_type is not dr.DeviceEntryType.SERVICE:
                        pds_id = identifier.removeprefix(f"{self.local_id}_")
                    else:
                        continue
                    if pds_id and pds_id not in self._complete_pds_ids:
                        candidates.setdefault(pds_id, []).append(device)

            absent = (set(self._meters) | {item.id for item in self._pds_data}) - self._complete_pds_ids
            absent.update(candidates)
            removed: set[str] = set()
            for pds_id in absent:
                devices = candidates.get(pds_id, [])
                if any(
                    device.config_entries_subentries != {entry.entry_id: {subentry_id}}
                    or len(device.identifiers) != 1
                    or device.connections
                    or any(other.via_device_id == device.id for other in registry.devices.values())
                    or any(
                        entity.platform != DOMAIN
                        or entity.config_entry_id != entry.entry_id
                        or entity.config_subentry_id != subentry_id
                        for entity in er.async_entries_for_device(
                            entities, device.id, include_disabled_entities=True
                        )
                    )
                    for device in devices
                ):
                    _LOGGER.warning("Cannot safely remove an absent OCEA PDS with shared dependencies")
                    continue
                for device in devices:
                    for entity in er.async_entries_for_device(
                        entities, device.id, include_disabled_entities=True
                    ):
                        entities.async_remove(entity.entity_id)
                    registry.async_remove_device(device.id)
                removed.add(pds_id)
            if removed:
                self._forget_pds(removed)

    async def _discover_meters(self) -> dict[str, OCEAMeter]:
        """Discover the configured dwelling's supported meters."""
        self._complete_device_ids = None
        self._complete_pds_ids = None
        self._pds_refresh_succeeded = False
        try:
            all_pds = await self.client.get_pds(self.local_id)
        except (OCEAAuthError, OCEAApiError, ClientError, TimeoutError) as err:
            if isinstance(err, OCEADataError):
                _LOGGER.warning("Invalid OCEA PDS response; retaining the last known points")
            else:
                _LOGGER.warning("Unable to refresh OCEA PDS; retaining the last known points")
            device_error = await self._refresh_devices(set(self._meters))
            self._handle_inventory_errors(err, device_error)
            return self._meters
        previous = {item.id: item for item in self._pds_data}
        seen_pds: dict[str, OCEAPdsData] = {}
        self._uncertain_pds_ids = (
            set(all_pds.incomplete_ids) if isinstance(all_pds, OCEAPdsList) else set()
        )
        self._incomplete_pds_codes = (
            set(all_pds.incomplete_codes) if isinstance(all_pds, OCEAPdsList) else set()
        )
        self._unknown_pds_incomplete = (
            all_pds.unknown_incomplete if isinstance(all_pds, OCEAPdsList) else False
        )
        self._reported_pds_ids = {item.id for item in all_pds} | self._uncertain_pds_ids
        self._pds_refresh_succeeded = True
        code_ids: dict[str, set[str]] = {}
        id_codes: dict[str, set[str]] = {}
        validated: dict[str, OCEAMeter] = {}
        conflicting_ids: set[str] = set()
        for item in all_pds:
            code_ids.setdefault(item.code, set()).add(item.id)
            id_codes.setdefault(item.id, set()).add(item.code)
            try:
                meter = item.as_meter(None)
            except OCEADataError:
                _LOGGER.warning("Ignoring an invalid OCEA measurement point")
                self._uncertain_pds_ids.add(item.id)
                self._incomplete_pds_codes.add(item.code)
                continue
            if item.id in validated and validated[item.id].pds != meter.pds:
                conflicting_ids.add(item.id)
            else:
                validated[item.id] = meter
        self._ambiguous_pds_ids = {pds_id for pds_id, codes in id_codes.items() if len(codes) > 1}
        conflicting_ids.update(self._ambiguous_pds_ids)
        if conflicting_ids:
            _LOGGER.warning("Ignoring conflicting OCEA PDS metadata")
            self._uncertain_pds_ids.update(conflicting_ids)
        for item in all_pds:
            if item.fluid is None or item.fluid not in PDS_FLUID_METADATA:
                if item.id in previous:
                    self._uncertain_pds_ids.add(item.id)
                continue
            if item.id in self._uncertain_pds_ids:
                continue
            if item.id in seen_pds:
                _LOGGER.warning("Ignoring duplicate OCEA PDS in dwelling discovery")
                continue
            seen_pds[item.id] = item
        complete = (
            not self._unknown_pds_incomplete
            and not self._uncertain_pds_ids
            and not self._incomplete_pds_codes
            and all(item.fluid is not None for item in all_pds)
        )
        self._ambiguous_pds_codes = {code for code, ids in code_ids.items() if len(ids) > 1}
        self._pds_data = list(seen_pds.values())
        retained_pds_ids: set[str] = set()
        if complete and not self._ambiguous_pds_codes:
            self._complete_pds_ids = {item.id for item in all_pds}
        else:
            retained = [item for pds_id, item in previous.items() if pds_id not in seen_pds]
            self._pds_data.extend(retained)
            retained_pds_ids = {item.id for item in retained}
            for item in retained:
                code_ids.setdefault(item.code, set()).add(item.id)
            self._ambiguous_pds_codes = {
                code for code, ids in code_ids.items() if len(ids) > 1
            }
        device_error = await self._refresh_devices(retained_pds_ids)
        self._handle_inventory_errors(None, device_error)
        return self._meters

    def _handle_inventory_errors(
        self, pds_error: Exception | None, device_error: Exception | None
    ) -> None:
        """Report authentication failures without discarding a valid inventory."""
        errors = [error for error in (pds_error, device_error) if error is not None]
        auth_error = next(
            (
                error for error in errors
                if isinstance(error, OCEAAuthError)
                or isinstance(error, OCEAApiError) and error.status == 401
            ),
            None,
        )
        if pds_error is not None and device_error is not None:
            raise auth_error or pds_error
        if auth_error is not None:
            _LOGGER.error("OCEA authentication failed while refreshing an inventory")
            if self.config_entry is not None:
                self.config_entry.async_start_reauth_if_available(self.hass)

    async def _refresh_devices(
        self, retained_pds_ids: set[str] | None = None
    ) -> Exception | None:
        """Refresh physical devices without discarding the last state on temporary failures."""
        self._complete_device_ids = None
        self._device_refresh_succeeded = False
        try:
            appareils = await self.client.get_appareils(self.local_id)
        except (OCEAAuthError, OCEAApiError, ClientError, TimeoutError) as err:
            if isinstance(err, OCEADataError):
                _LOGGER.warning("Invalid OCEA device response; retaining the last known associations")
            else:
                _LOGGER.warning("Unable to refresh OCEA devices; retaining the last known associations")
            appareils = None
            device_error: Exception | None = err
        else:
            device_error = None
        incomplete_codes = appareils.incomplete_codes if isinstance(appareils, OCEADeviceList) else set()
        unknown_incomplete = (
            appareils.unknown_incomplete if isinstance(appareils, OCEADeviceList) else False
        )
        rejected_device_ids = (
            appareils.rejected_device_ids if isinstance(appareils, OCEADeviceList) else set()
        )
        valid_device_metadata = True
        seen_devices: dict[str, OCEADeviceData] = {}
        devices_by_code: dict[str, list[OCEADeviceData]] = {}
        self.physical_devices = {}
        today = dt_util.now().astimezone(OCEA_TIME_ZONE).date()
        for device in appareils or ():
            try:
                physical = OCEADevice.from_api(device.raw)
            except OCEADataError:
                _LOGGER.warning("Invalid OCEA device metadata; deferring obsolete-device cleanup")
                valid_device_metadata = False
            else:
                self.physical_devices[physical.id] = (physical, device.pds_code)
            if (
                device.id in seen_devices
                and (
                    seen_devices[device.id] != device
                    or seen_devices[device.id].raw != device.raw
                )
                or device.installation_day is not None
                and device.installation_day > today
            ):
                _LOGGER.warning("Ambiguous OCEA device metadata; deferring obsolete-device cleanup")
                valid_device_metadata = False
            if device.id not in seen_devices:
                devices_by_code.setdefault(device.pds_code, []).append(device)
            seen_devices[device.id] = device
        for devices in devices_by_code.values():
            if len(devices) < 2:
                continue
            days = [
                device.installation_day
                for device in devices
                if device.installation_day is not None
            ]
            if len(days) != len(devices) or days.count(max(days)) > 1:
                _LOGGER.warning(
                    "Ambiguous OCEA device associations; "
                    "deferring obsolete-device cleanup"
                )
                valid_device_metadata = False
        if appareils is not None:
            self.device_data_available = True
            self._device_refresh_succeeded = True
            if (
                valid_device_metadata
                and not incomplete_codes
                and not unknown_incomplete
                and not rejected_device_ids
            ):
                self._complete_device_ids = {device.id for device in appareils}
        self._meters = self._build_discovered_meters(
            self._pds_data,
            appareils or [],
            incomplete_codes | self._incomplete_pds_codes,
            unknown_incomplete or self._unknown_pds_incomplete or appareils is None,
            rejected_device_ids,
            self._uncertain_pds_ids | (retained_pds_ids or set()),
        )
        return device_error

    async def async_is_obsolete_device(self, device_id: str) -> bool:
        """Check whether a complete device response omits a registered meter."""
        async with self._update_lock:
            return (
                self.config_entry is not None
                and self.config_entry.state is ConfigEntryState.LOADED
                and self.last_update_success
                and self._device_refresh_succeeded
                and self._complete_device_ids is not None
                and device_id not in self._complete_device_ids
            )

    async def async_cleanup_missing_devices(
        self, subentry_id: str, *, during_setup: bool = False
    ) -> None:
        """Remove meters absent from a complete, valid device response."""
        async with self._update_lock:
            entry = self.config_entry
            if (
                entry is None
                or (
                    entry.state is not ConfigEntryState.LOADED
                    and not (during_setup and entry.state is ConfigEntryState.SETUP_IN_PROGRESS)
                )
                or not self.last_update_success
                or self._stopping
                or self._complete_device_ids is None
            ):
                return
            accounts = self.hass.config_entries.async_entries(DOMAIN)
            if any(
                account.entry_id != entry.entry_id
                and any(
                    subentry.data.get(CONF_LOCAL_ID) == self.local_id
                    for subentry in account.subentries.values()
                )
                for account in accounts
            ):
                return
            other_coordinators = [
                runtime.coordinator
                for account in accounts
                if (account_runtime := getattr(account, "runtime_data", None)) is not None
                for runtime in account_runtime.dwellings.values()
                if runtime.coordinator is not self
            ]
            if any(
                coordinator._update_lock.locked() or coordinator.local_id == self.local_id
                for coordinator in other_coordinators
            ):
                return
            registry = dr.async_get(self.hass)
            entities = er.async_get(self.hass)
            for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
                if subentry_id not in device.config_entries_subentries.get(entry.entry_id, set()):
                    continue
                identifiers = {
                    identifier.removeprefix("device_")
                    for domain, identifier in device.identifiers
                    if domain == DOMAIN and identifier.startswith("device_")
                }
                if len(identifiers) != 1:
                    continue
                device_id = next(iter(identifiers))
                if device_id in self._complete_device_ids:
                    continue
                if self._complete_pds_ids is None:
                    for child in list(registry.devices.values()):
                        if (
                            child.via_device_id != device.id
                            or child.config_entries_subentries != {entry.entry_id: {subentry_id}}
                            or len(child.identifiers) != 1
                            or child.connections
                        ):
                            continue
                        domain, identifier = next(iter(child.identifiers))
                        if domain != DOMAIN or identifier.startswith("device_"):
                            continue
                        if identifier.startswith("pds_") and child.entry_type is dr.DeviceEntryType.SERVICE:
                            pds_id = identifier.removeprefix("pds_")
                        elif identifier.startswith(f"{self.local_id}_") and child.entry_type is not dr.DeviceEntryType.SERVICE:
                            pds_id = identifier.removeprefix(f"{self.local_id}_")
                        else:
                            continue
                        if (
                            not pds_id
                            or pds_id in self._meters
                            or any(
                                entity.platform != DOMAIN
                                or entity.config_entry_id != entry.entry_id
                                or entity.config_subentry_id != subentry_id
                                for entity in er.async_entries_for_device(
                                    entities, child.id, include_disabled_entities=True
                                )
                            )
                        ):
                            continue
                        registry.async_update_device(child.id, via_device_id=None)
                if (
                    device.identifiers != {(DOMAIN, f"device_{device_id}")}
                    or device.connections
                    or device.config_entries_subentries != {entry.entry_id: {subentry_id}}
                    or er.async_entries_for_device(entities, device.id, include_disabled_entities=True)
                    or any(other.via_device_id == device.id for other in registry.devices.values())
                ):
                    continue
                registry.async_remove_device(device.id)

    def _build_discovered_meters(
        self, pds_data: list[OCEAPdsData], appareils: list[OCEADeviceData],
        incomplete_codes: set[str] | None = None, unknown_incomplete: bool = False,
        rejected_device_ids: set[str] | None = None,
        uncertain_pds_ids: set[str] | None = None,
    ) -> dict[str, OCEAMeter]:
        """Match unambiguous PDS codes to their most recently installed device."""
        pds_codes = {item.code for item in pds_data}
        device_codes: dict[str, set[str]] = {}
        for item in appareils:
            device_codes.setdefault(item.id, set()).add(item.pds_code)
        candidates: dict[str, list[OCEADeviceData]] = {}
        uncertain_codes = set(incomplete_codes or ()) | self._ambiguous_pds_codes
        rejected_ids = rejected_device_ids or set()
        uncertain_codes.update(
            meter.pds.code for meter in self._meters.values()
            if meter.device is not None and meter.device.id in rejected_ids
        )
        today = dt_util.now().astimezone(OCEA_TIME_ZONE).date()
        for item in appareils:
            if item.pds_code not in pds_codes:
                _LOGGER.warning("Ignoring OCEA device associated with an unsupported or absent PDS")
                continue
            if (
                item.pds_code in self._ambiguous_pds_codes
                or len(device_codes[item.id]) != 1
                or item.id in rejected_ids
            ):
                _LOGGER.warning("Ignoring an ambiguous OCEA device association")
                uncertain_codes.add(item.pds_code)
                continue
            if item.installation_day is not None and item.installation_day > today:
                _LOGGER.warning(
                    "OCEA device has a future installation date; retaining the last known association"
                )
                uncertain_codes.add(item.pds_code)
                continue
            candidates.setdefault(item.pds_code, []).append(item)
        meters = {}
        self.uncertain_device_pds_ids = set()
        for item in pds_data:
            try:
                meter = item.as_meter(None)
            except OCEADataError:
                _LOGGER.warning("Ignoring an invalid OCEA measurement point")
                if (previous := self._meters.get(item.id)) is not None:
                    meters[item.id] = previous
                    self.uncertain_device_pds_ids.add(item.id)
                continue
            if item.id in self._ambiguous_pds_ids:
                _LOGGER.warning("Ignoring device association for a PDS with conflicting codes")
                devices = []
                uncertain_codes.add(item.code)
            else:
                devices = candidates.get(item.code, [])
            ambiguous = (
                unknown_incomplete or item.code in uncertain_codes
                or item.id in (uncertain_pds_ids or set())
            )
            selected = None
            if len(devices) == 1:
                selected = devices[0]
            elif len(devices) > 1:
                days = [device.installation_day for device in devices]
                if None in days:
                    ambiguous = True
                else:
                    latest = max(day for day in days if day is not None)
                    latest_devices = [device for device in devices if device.installation_day == latest]
                    if len(latest_devices) == 1:
                        selected = latest_devices[0]
                    else:
                        ambiguous = True
            previous = self._meters.get(item.id)
            if selected is not None and previous is not None and previous.device is not None:
                if previous.device.id != selected.id:
                    old_date = previous.device.installation_date
                    if (
                        old_date is None
                        or selected.installation_day is None
                        or parse_calendar_date(old_date) >= selected.installation_day
                    ):
                        ambiguous = True
            elif selected is not None:
                registry = dr.async_get(self.hass)
                registered_pds = registry.async_get_device(
                    identifiers={(DOMAIN, f"pds_{item.id}")}
                ) or registry.async_get_device(
                    identifiers={(DOMAIN, f"{self.local_id}_{item.id}")}
                )
                parent = (
                    registry.async_get(registered_pds.via_device_id)
                    if registered_pds is not None and registered_pds.via_device_id
                    else None
                )
                parent_ids = {
                    identifier.removeprefix("device_")
                    for domain, identifier in parent.identifiers
                    if domain == DOMAIN and identifier.startswith("device_")
                } if parent is not None else set()
                if parent_ids and selected.id not in parent_ids and not (
                    selected.installation_day is not None
                    and (
                        any(
                            device.id in parent_ids
                            and device.installation_day is not None
                            and device.installation_day < selected.installation_day
                            for device in devices
                        )
                    )
                ):
                    ambiguous = True
            if ambiguous:
                _LOGGER.warning("OCEA device data is ambiguous or incomplete; retaining the last known association")
                self.uncertain_device_pds_ids.add(item.id)
                previous = self._meters.get(item.id)
                pds_uncertain = (
                    self._unknown_pds_incomplete
                    or item.id in (uncertain_pds_ids or set())
                    or item.id in self._ambiguous_pds_ids
                    or item.code in self._ambiguous_pds_codes
                    or item.code in self._incomplete_pds_codes
                )
                if (
                    pds_uncertain
                    and self._complete_device_ids is not None
                    and previous is not None
                    and previous.device is not None
                    and previous.device.id not in self._complete_device_ids
                ):
                    meter = OCEAMeter(pds=previous.pds if previous.pds.code != meter.pds.code else meter.pds)
                    self.uncertain_device_pds_ids.discard(item.id)
                elif (
                    previous is not None and previous.device is not None
                    and previous.pds.code == meter.pds.code
                ):
                    meter = OCEAMeter(pds=meter.pds, device=previous.device)
                elif previous is not None and previous.device is not None:
                    meter = previous
            elif selected is not None:
                try:
                    meter = OCEAMeter(
                        pds=meter.pds, device=OCEADevice.from_api(selected.raw)
                    )
                except OCEADataError:
                    _LOGGER.warning("Ignoring invalid OCEA device metadata")
                    self.uncertain_device_pds_ids.add(item.id)
                    previous = self._meters.get(item.id)
                    if previous is not None and previous.pds.code == meter.pds.code:
                        meter = previous
            else:
                _LOGGER.debug("No confirmed OCEA device for PDS %s", item.id)
            meters[item.id] = meter
        return meters

    async def _fetch_readings(self, payload: OCEAConsumptionRequest) -> dict[str, OCEAMeterReading]:
        """Fetch current-month consumption for each meter."""
        readings = {
            pds_id: OCEAMeterReading(
                meter=meter, value=None, latest_date=None, fetch_succeeded=False
            )
            for pds_id, meter in self._meters.items()
        }
        for pds_id, meter in self._meters.items():
            try:
                response = await self.client.get_pds_consumption(self.local_id, pds_id, payload)
                readings[pds_id] = _build_meter_data(meter, response)
            except OCEAAuthError:
                raise
            except OCEAApiError as err:
                if err.status == 401:
                    raise OCEAAuthError("OCEA account authentication failed") from err
                continue
            except (ClientError, TimeoutError):
                continue
        unavailable = {
            pds_id for pds_id, reading in readings.items() if not reading.fetch_succeeded
        }
        newly_unavailable = unavailable - self._unavailable_meters
        recovered = self._unavailable_meters - unavailable
        if newly_unavailable:
            _LOGGER.info("%d OCEA meter(s) became unavailable", len(newly_unavailable))
        if recovered:
            _LOGGER.info("%d OCEA meter(s) became available again", len(recovered))
        self._unavailable_meters = unavailable
        return readings

    @staticmethod
    def _aggregate_totals(raw_data: list[OCEADashboardData]) -> dict[str, Decimal]:
        """Map the dwelling's dashboard consumption entries to sensor keys."""
        totals: dict[str, Decimal] = {}
        for item in raw_data:
            fluid_metadata = PDS_FLUID_METADATA.get(item.fluid)
            if fluid_metadata is None:
                _LOGGER.warning("Ignoring unsupported dashboard fluid")
                continue
            if item.value is None:
                _LOGGER.warning("Ignoring invalid dashboard consumption value")
                continue
            totals[fluid_metadata.dashboard_sensor_key] = item.value
        return totals


@dataclass(slots=True)
class OCEADwellingRuntime:
    """Runtime resources owned by one dwelling subentry."""

    subentry_id: str
    dwelling: OCEADwelling
    coordinator: OCEADataUpdateCoordinator
    history: OCEAHistoryManager

    @property
    def local_id(self) -> str:
        """Return the dwelling's OCEA identifier."""
        return self.dwelling.id


@dataclass(slots=True)
class OCEAAccountRuntime:
    """Shared account resources and independently managed dwellings."""

    session: ClientSession
    client: OCEAApiClient
    dwellings: dict[str, OCEADwellingRuntime]
    # Dwellings resolved from the API, keyed by local_id; runtimes are keyed by subentry_id.
    known_dwellings: dict[str, OCEADwelling]


OCEAConfigEntry = ConfigEntry[OCEAAccountRuntime]
