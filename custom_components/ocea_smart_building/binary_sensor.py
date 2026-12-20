"""Binary sensor platform for OCEA Smart Building leak detection."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import PDS_FLUID_METADATA
from .coordinator import OCEAConfigEntry, OCEADataUpdateCoordinator
from .entity import (
    OCEAMeterEntity,
    meter_entity_unique_id,
    pds_device_info,
)
from .ocea import OCEAMeter

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: OCEAConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up leak binary sensors for all configured dwellings."""
    for dwelling in config_entry.runtime_data.dwellings.values():
        coordinator = dwelling.coordinator
        readings = coordinator.data.meters.values() if coordinator.data else ()
        entities = [
            OCEALeakBinarySensor(
                coordinator,
                dwelling.local_id,
                reading.meter,
            )
            for reading in readings
            if PDS_FLUID_METADATA[reading.meter.pds.fluid].supports_water_leak_sensors
        ]
        async_add_entities(entities, config_subentry_id=dwelling.subentry_id)
        existing_keys = {entity._meter.pds.id for entity in entities}

        def _add_leak_listener(
            dwelling_coordinator: OCEADataUpdateCoordinator,
            local_id: str,
            subentry_id: str,
            keys: set[str],
        ):
            @callback
            def _async_add_new_entities() -> None:
                if (
                    config_entry.state is ConfigEntryState.UNLOAD_IN_PROGRESS
                    or dwelling_coordinator.data is None
                ):
                    return
                new_entities = []
                keys.intersection_update(dwelling_coordinator.data.meters)
                for reading in dwelling_coordinator.data.meters.values():
                    meter = reading.meter
                    if (
                        meter.pds.id in keys
                        or not PDS_FLUID_METADATA[meter.pds.fluid].supports_water_leak_sensors
                    ):
                        continue
                    keys.add(meter.pds.id)
                    new_entities.append(
                        OCEALeakBinarySensor(
                            dwelling_coordinator,
                            local_id,
                            meter,
                        )
                    )
                if new_entities:
                    async_add_entities(new_entities, config_subentry_id=subentry_id)

            return _async_add_new_entities

        config_entry.async_on_unload(
            coordinator.async_add_listener(
                _add_leak_listener(coordinator, dwelling.local_id, dwelling.subentry_id, existing_keys)
            )
        )


class OCEALeakBinarySensor(OCEAMeterEntity, BinarySensorEntity):
    """Represent whether OCEA estimates a leak for one water meter."""

    _attr_translation_key = "fuite"
    _attr_device_class = BinarySensorDeviceClass.MOISTURE

    def __init__(
        self,
        coordinator: OCEADataUpdateCoordinator,
        local_id: str,
        meter: OCEAMeter,
    ) -> None:
        """Initialize a leak binary sensor."""
        super().__init__(coordinator, meter)
        self._attr_unique_id = meter_entity_unique_id(
            local_id, meter, "fuite_detectee"
        )
        self._attr_device_info = pds_device_info(meter.pds)

    @property
    def is_on(self) -> bool | None:
        """Return whether the meter reports an estimated leak."""
        reading = self._reading
        if reading is None or reading.estimated_leak is None:
            return None
        return reading.estimated_leak > 0
