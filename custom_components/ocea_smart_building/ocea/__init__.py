"""OCEA resident API client and data models."""

from .client import OCEAApiClient
from .exceptions import (
    OCEAApiError,
    OCEAAuthError,
    OCEADataError,
    OCEAResidentIdentityError,
    is_temporary_api_error,
)
from .models import (
    OccupationStatus,
    OCEAAddress,
    OCEADevice,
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
    "OCEADataError",
    "OCEADevice",
    "OCEADwelling",
    "OCEADwellingDetails",
    "OCEADwellingReference",
    "OCEAMeter",
    "OCEAPds",
    "OCEAResident",
    "OCEAResidentIdentityError",
    "OccupationStatus",
    "is_temporary_api_error",
]
