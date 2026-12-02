"""OCEA resident API client and data models."""

from .client import OCEAApiClient
from .exceptions import OCEAApiError, OCEAAuthError, OCEAResidentIdentityError
from .models import (
    Dwelling,
    OccupationStatus,
    OCEAAddress,
    OCEADwellingDetails,
    OCEADwellingReference,
    OCEAMeter,
    OCEAPds,
    OCEAResident,
)

__all__ = [
    "Dwelling",
    "OCEAAddress",
    "OCEAApiClient",
    "OCEAApiError",
    "OCEAAuthError",
    "OCEADwellingDetails",
    "OCEADwellingReference",
    "OCEAMeter",
    "OCEAPds",
    "OCEAResident",
    "OCEAResidentIdentityError",
    "OccupationStatus",
]
