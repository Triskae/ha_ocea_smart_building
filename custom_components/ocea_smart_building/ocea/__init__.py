"""OCEA resident API client and data models."""

from .client import OCEAApiClient
from .exceptions import OCEAApiError, OCEAAuthError, OCEAResidentIdentityError
from .models import (
    OccupationStatus,
    OCEAAddress,
    OCEADwelling,
    OCEADwellingDetails,
    OCEADwellingReference,
    OCEAMeter,
    OCEAPds,
    OCEAResident,
)

__all__ = [
    "OCEAAddress",
    "OCEAApiClient",
    "OCEAApiError",
    "OCEAAuthError",
    "OCEADwelling",
    "OCEADwellingDetails",
    "OCEADwellingReference",
    "OCEAMeter",
    "OCEAPds",
    "OCEAResident",
    "OCEAResidentIdentityError",
    "OccupationStatus",
]
