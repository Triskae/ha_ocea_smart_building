"""Presentation helpers for OCEA dwellings."""

from __future__ import annotations

from .ocea import OCEADwelling


def format_dwelling_title(
    dwelling: OCEADwelling,
    *,
    no_address: str,
) -> str:
    """Format a dwelling title without translating location designations."""
    address = dwelling.address.display_name or no_address
    locations = [
        cleaned
        for value in (dwelling.building, dwelling.floor, dwelling.door_number)
        if value and (cleaned := " ".join(value.split()))
    ]
    return " — ".join(part for part in (address, " / ".join(locations)) if part)


def format_dwelling_selection_label(
    index: int, title: str, status_label: str | None
) -> str:
    """Format one dwelling selector option with its order and occupation status."""
    label = f"{index}. {title}"
    if status_label:
        label = f"{label} — {status_label}"
    return label
