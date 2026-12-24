"""Shared entity helpers for OCEA Smart Building."""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Mapping

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import OCEADataUpdateCoordinator, OCEAMeterReading
from .ocea import OCEADevice, OCEAMeter, OCEAPds
from .ocea.const import OCEA_TIME_ZONE
from .ocea.models import parse_calendar_date

_LOGGER = logging.getLogger(__name__)

_PHYSICAL_TRANSLATION_KEYS = {
    "EauFroide": "physical_cold_water",
    "EauChaude": "physical_hot_water",
    "Cetc": "physical_heat",
}


def physical_device_info(device: OCEADevice) -> DeviceInfo:
    """Build the Home Assistant device descriptor for a physical OCEA device."""
    identity = device.serial_number or device.id
    info: DeviceInfo = {
        "identifiers": {(DOMAIN, f"device_{device.id}")},
        "translation_key": "physical",
        "translation_placeholders": {"device_identity": identity},
    }
    if device.serial_number:
        info["serial_number"] = device.serial_number
    return info


def pds_device_info(pds: OCEAPds) -> DeviceInfo:
    """Build the Home Assistant service device descriptor for an OCEA PDS."""
    info: DeviceInfo = {
        "identifiers": {(DOMAIN, f"pds_{pds.id}")},
        "entry_type": DeviceEntryType.SERVICE,
        "manufacturer": "OCEA Smart Building",
        "translation_key": "pds",
        "translation_placeholders": {"pds_id": pds.id},
    }
    return info


def register_meter_devices(
    hass: HomeAssistant,
    config_entry_id: str,
    subentry_id: str,
    local_id: str,
    meters: Mapping[str, OCEAMeter],
    *,
    preserve_existing_parent: bool,
    uncertain_pds_ids: set[str] | None = None,
    physical_devices: Mapping[str, tuple[OCEADevice, str]] | None = None,
    independent_device_inventory: bool = False,
) -> None:
    """Register physical devices and PDS service devices and resolve parent links."""
    registry = dr.async_get(hass)
    today = dt_util.now().astimezone(OCEA_TIME_ZONE).date()
    uncertain_pds_ids = uncertain_pds_ids or set()
    uncertain_codes = {
        meter.pds.code
        for pds_id, meter in meters.items()
        if pds_id in uncertain_pds_ids
    }
    code_counts = Counter(meter.pds.code for meter in meters.values())
    pds_by_code = {
        meter.pds.code: meter.pds
        for pds_id, meter in meters.items()
        if pds_id not in uncertain_pds_ids and code_counts[meter.pds.code] == 1
    }
    selected_device_ids = {
        meter.device.id for meter in meters.values() if meter.device is not None
    }

    def register_physical(
        device: OCEADevice, pds: OCEAPds | None, *, uncertain: bool
    ) -> dr.DeviceEntry:
        info = physical_device_info(device)
        if uncertain:
            if registry.async_get_device(identifiers=info["identifiers"]):
                info.pop("translation_key")
                info.pop("translation_placeholders")
        elif pds is not None and (key := _PHYSICAL_TRANSLATION_KEYS.get(pds.fluid)):
            info["translation_key"] = key
        return registry.async_get_or_create(
            config_entry_id=config_entry_id,
            config_subentry_id=subentry_id,
            **info,
        )

    for physical, pds_code in (physical_devices or {}).values():
        if physical.id in selected_device_ids:
            continue
        if (
            physical.installation_date is not None
            and parse_calendar_date(physical.installation_date) > today
        ):
            continue
        if pds_code in uncertain_codes and not independent_device_inventory:
            continue
        register_physical(
            physical,
            None if independent_device_inventory else pds_by_code.get(pds_code),
            uncertain=(
                preserve_existing_parent
                or independent_device_inventory
                or pds_code in uncertain_codes
                or code_counts[pds_code] > 1
            ),
        )
    for pds_id, meter in meters.items():
        parent = None
        if meter.device is not None:
            uncertain = (
                preserve_existing_parent
                or pds_id in uncertain_pds_ids
                or code_counts[meter.pds.code] > 1
            )
            parent = register_physical(
                meter.device, None if uncertain else meter.pds, uncertain=uncertain
            )

        pds_identifier = (DOMAIN, f"pds_{meter.pds.id}")
        legacy_identifier = (DOMAIN, f"{local_id}_{meter.pds.id}")
        legacy = registry.async_get_device(identifiers={legacy_identifier})
        pds = registry.async_get_device(identifiers={pds_identifier})
        if legacy is not None and pds is None:
            registry.async_update_device(
                legacy.id,
                new_identifiers=(legacy.identifiers - {legacy_identifier}) | {pds_identifier},
                serial_number=None,
            )
            pds = registry.async_get_device(identifiers={pds_identifier})
        elif legacy is not None and pds is not None and legacy.id != pds.id:
            _LOGGER.warning(
                "Cannot safely merge duplicate OCEA PDS devices; retaining both registry entries"
            )

        pds = registry.async_get_or_create(
            config_entry_id=config_entry_id,
            config_subentry_id=subentry_id,
            **pds_device_info(meter.pds),
        )
        if not preserve_existing_parent and pds_id not in uncertain_pds_ids:
            registry.async_update_device(
                pds.id, via_device_id=parent.id if parent is not None else None
            )


def meter_entity_unique_id(local_id: str, meter: OCEAMeter, key: str) -> str:
    """Build the established unique ID for an individual meter entity."""
    return f"{DOMAIN}_{local_id}_{meter.pds.id}_{key}"


class OCEAEntity(CoordinatorEntity[OCEADataUpdateCoordinator]):
    """Base class for OCEA coordinator entities."""

    _attr_has_entity_name = True


class OCEAMeterEntity(OCEAEntity):
    """Base entity for a single meter."""

    def __init__(self, coordinator: OCEADataUpdateCoordinator, meter: OCEAMeter) -> None:
        """Associate the entity with its meter."""
        super().__init__(coordinator)
        self._meter = meter

    @property
    def _reading(self) -> OCEAMeterReading | None:
        """Return the current reading for this meter."""
        if self.coordinator.data is None:
            return None
        return self.coordinator.data.meters.get(self._meter.pds.id)

    @property
    def available(self) -> bool:
        """Return whether the meter's data could be fetched."""
        reading = self._reading
        return super().available and reading is not None and reading.fetch_succeeded
