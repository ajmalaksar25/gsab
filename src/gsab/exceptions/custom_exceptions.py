"""GSAB exception hierarchy."""


class GSheetsDBException(Exception):
    """Base exception for the GSAB library."""


GSABError = GSheetsDBException


class AuthError(GSABError):
    """Authentication or credential resolution failed (e.g. an expired login)."""


class ConnectionError(GSABError):
    """Could not reach or build the Google Sheets API service."""


class NotFoundError(GSABError):
    """The spreadsheet, tab or row does not exist."""


class PermissionDeniedError(GSABError):
    """The authenticated account is not allowed to access this spreadsheet."""


class QuotaExceededError(GSABError):
    """Google's rate limit or quota was hit; back off and retry later."""


class ValidationError(GSABError, ValueError):
    """A record, filter or argument was rejected before reaching the API."""


class DuplicateKeyError(GSABError):
    """A write would create a duplicate value in a `unique` / `primary_key` field."""


class ConflictError(GSABError):
    """A matched row differs from ``expect``. No rows were changed.

    ``conflicts`` holds each differing row's current checked values and its primary
    key (or filter fields if there is no key). Values may include decrypted data.
    """

    def __init__(self, conflicts: list[dict]):
        self.conflicts = conflicts
        super().__init__(
            f"Edit conflict in {len(conflicts)} row(s). Nothing was written. "
            "Re-read the matching rows and try again."
        )


class EncryptionError(GSABError):
    """An encryption or decryption operation failed."""


class APIError(GSABError):
    """The Google Sheets API returned an unexpected error."""


class PolicyError(GSABError):
    """An operation was blocked by an ``AccessPolicy`` guardrail."""
