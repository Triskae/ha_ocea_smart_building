"""Shared helpers for tests that need validated dwelling details."""

from custom_components.ocea_smart_building.ocea import (
    OCEAAddress,
    OCEADwelling,
    OCEADwellingDetails,
)


def dwelling_details(local_id: str) -> OCEADwellingDetails:
    """Return synthetic details matching the requested dwelling."""
    return OCEADwellingDetails(local_id=local_id, address=OCEAAddress())


def dwelling_model(local_id: str) -> OCEADwelling:
    """Create a synthetic complete dwelling."""
    return OCEADwelling(local_id, OCEAAddress(), ())
