"""Tests for OCEA dwelling presentation helpers."""

from __future__ import annotations

import pytest

from custom_components.ocea_smart_building.ocea import OCEAAddress, OCEADwelling
from custom_components.ocea_smart_building.presentation import (
    format_dwelling_selection_label,
    format_dwelling_title,
)


@pytest.mark.parametrize(
    ("building", "floor", "door", "expected"),
    [
        (None, None, None, "Paris"),
        (" B ", None, "", "Paris — B"),
        (" ", "  02 ", None, "Paris — 02"),
        (None, None, " A  1 ", "Paris — A 1"),
        ("B", "02", "A1", "Paris — B / 02 / A1"),
    ],
)
def test_format_dwelling_title_with_available_location(
    building: str | None, floor: str | None, door: str | None, expected: str,
) -> None:
    dwelling = OCEADwelling(
        "local",
        OCEAAddress(city="Paris"),
        (),
        building=building,
        floor=floor,
        door_number=door,
    )
    assert format_dwelling_title(
        dwelling,
        no_address="",
    ) == expected


def test_format_dwelling_title_includes_full_address() -> None:
    dwelling = OCEADwelling(
        "local",
        OCEAAddress(
            street_number="12 rue Exemple",
            complement="Unit A",
            postal_code="75000",
            city="Paris",
            country="France",
        ),
        (),
        building="B",
        floor="02",
        door_number="A1",
    )

    assert format_dwelling_title(dwelling, no_address="") == (
        "12 rue Exemple, Unit A, 75000 Paris, France — B / 02 / A1"
    )


def test_format_dwelling_title_uses_translated_fallback_without_location_labels() -> None:
    dwelling = OCEADwelling("local", OCEAAddress(), (), floor="02", door_number="A1")

    assert format_dwelling_title(
        dwelling,
        no_address="Adresse indisponible",
    ) == "Adresse indisponible — 02 / A1"


@pytest.mark.parametrize(
    ("status_label", "expected"),
    [
        (None, "2. Paris"),
        ("Occupation en cours", "2. Paris — Occupation en cours"),
    ],
)
def test_format_dwelling_selection_label(
    status_label: str | None, expected: str
) -> None:
    assert format_dwelling_selection_label(2, "Paris", status_label) == expected
