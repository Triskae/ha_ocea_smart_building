"""Data models published by the OCEA Device coordinator."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from ..ocea.models import OCEADevice, OCEAMeter


@dataclass(frozen=True, slots=True)
class DeviceData:
    """Immutable snapshot of independently refreshed OCEA device inventories."""

    meters: Mapping[str, OCEAMeter]
    physical_devices: Mapping[str, tuple[OCEADevice, str]]
    pds_inventory_complete: bool
    physical_device_inventory_complete: bool
    uncertain_pds_ids: frozenset[str]
