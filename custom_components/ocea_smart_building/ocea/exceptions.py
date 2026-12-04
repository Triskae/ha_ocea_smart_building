"""Errors raised by the OCEA API client."""


class OCEAAuthError(Exception):
    """Authentication error."""


class OCEAApiError(Exception):
    """API communication error."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        """Keep the HTTP status separately from the error message."""
        super().__init__(message)
        self.status = status


class OCEADataError(OCEAApiError):
    """The API returned data that cannot be interpreted safely."""


def is_temporary_api_error(error: OCEAApiError) -> bool:
    """Return whether an API error can reasonably be retried."""
    if isinstance(error, OCEADataError):
        return False
    return (
        error.status is None
        or error.status in (408, 429)
        or error.status >= 500
    )


class OCEAResidentIdentityError(OCEADataError):
    """The resident response cannot establish a valid account identity."""
