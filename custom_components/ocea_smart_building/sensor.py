"""Sensor platform for OCEA Smart Building water consumption."""

from __future__ import annotations

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import UnitOfVolume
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


SENSOR_TYPES: tuple[SensorEntityDescription, ...] = (
    SensorEntityDescription(
        key="fuite",
        translation_key="fuite",
        native_unit_of_measurement=UnitOfVolume.CUBIC_METERS,
        device_class=SensorDeviceClass.WATER,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:pipe-leak",
        suggested_display_precision=3,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: OCEAConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up OCEA Smart Building sensors for all configured dwellings."""
    descriptions = {description.key: description for description in SENSOR_TYPES}

    for dwelling in config_entry.runtime_data.dwellings.values():
        coordinator = dwelling.coordinator
        local_id = dwelling.local_id
        entities = [
            OCEAMeterSensor(
                coordinator=coordinator,
                description=descriptions["fuite"],
                local_id=local_id,
                meter=reading.meter,
            )
            for reading in (coordinator.data.meters.values() if coordinator.data else ())
            if PDS_FLUID_METADATA[reading.meter.pds.fluid].supports_water_leak_sensors
            and reading.estimated_leak is not None
        ]
        async_add_entities(
            entities,
            update_before_add=True,
            config_subentry_id=dwelling.subentry_id,
        )

        leak_entity_keys = {entity._meter.pds.id for entity in entities}

        def _add_leak_listener(
            dwelling_coordinator: OCEADataUpdateCoordinator,
            dwelling_local_id: str,
            subentry_id: str,
            existing_keys: set[str],
        ):
            @callback
            def _async_add_new_leak_entities() -> None:
                """Add leak entities when OCEA starts reporting an estimate."""
                new_entities: list[OCEAMeterSensor] = []
                if (
                    config_entry.state is ConfigEntryState.UNLOAD_IN_PROGRESS
                    or dwelling_coordinator.data is None
                ):
                    return
                existing_keys.intersection_update(dwelling_coordinator.data.meters)
                for reading in dwelling_coordinator.data.meters.values():
                    if (
                        not PDS_FLUID_METADATA[
                            reading.meter.pds.fluid
                        ].supports_water_leak_sensors
                        or reading.estimated_leak is None
                    ):
                        continue
                    meter = reading.meter
                    if meter.pds.id in existing_keys:
                        continue
                    existing_keys.add(meter.pds.id)
                    new_entities.append(
                        OCEAMeterSensor(
                            coordinator=dwelling_coordinator,
                            description=descriptions["fuite"],
                            local_id=dwelling_local_id,
                            meter=meter,
                        )
                    )
                if new_entities:
                    async_add_entities(
                        new_entities,
                        update_before_add=True,
                        config_subentry_id=subentry_id,
                    )

            return _async_add_new_leak_entities

        config_entry.async_on_unload(
            coordinator.async_add_listener(
                _add_leak_listener(
                    coordinator,
                    local_id,
                    dwelling.subentry_id,
                    leak_entity_keys,
                )
            )
        )


class OCEAMeterSensor(OCEAMeterEntity, SensorEntity):
    """Representation of an estimated leak for one water meter."""

    entity_description: SensorEntityDescription

    def __init__(
        self,
        coordinator: OCEADataUpdateCoordinator,
        description: SensorEntityDescription,
        local_id: str,
        meter: OCEAMeter,
    ) -> None:
        """Initialize an individual meter sensor."""
        super().__init__(coordinator, meter)
        self.entity_description = description
        self._attr_unique_id = meter_entity_unique_id(
            local_id, meter, description.key
        )
        self._attr_device_info = pds_device_info(meter.pds)

    @property
    def native_value(self) -> float | None:
        """Return this meter's estimated leak."""
        reading = self._reading
        if reading is None:
            return None
        value = reading.estimated_leak
        return float(value) if value is not None else None
