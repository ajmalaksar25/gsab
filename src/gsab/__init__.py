"""GSAB — Google Sheets as a Backend."""

__version__ = "0.13.0"

from .auth import login, logout, resolve_credentials, status
from .core.connection import SheetConnection
from .core.join import join
from .core.memory import MemoryConnection
from .core.policy import AccessPolicy
from .core.query import QueryBuilder
from .core.schema import Field, FieldType, Schema, ValidationRule
from .core.sheet_manager import SheetManager
from .exceptions import (
    APIError,
    AuthError,
    ConflictError,
    ConnectionError,
    DuplicateKeyError,
    EncryptionError,
    GSABError,
    NotFoundError,
    PermissionDeniedError,
    PolicyError,
    QuotaExceededError,
    ValidationError,
)

__all__ = [
    "SheetConnection",
    "MemoryConnection",
    "join",
    "Schema",
    "Field",
    "FieldType",
    "ValidationRule",
    "QueryBuilder",
    "SheetManager",
    "AccessPolicy",
    "resolve_credentials",
    "login",
    "logout",
    "status",
    "GSABError",
    "AuthError",
    "ConnectionError",
    "NotFoundError",
    "PermissionDeniedError",
    "QuotaExceededError",
    "ValidationError",
    "DuplicateKeyError",
    "ConflictError",
    "EncryptionError",
    "APIError",
    "PolicyError",
]
