"""Translate Google API errors into friendly GSAB exceptions, with retry/backoff.

``execute()`` wraps a Google API request: it retries transient failures (429, 403
rate limits and 5xx) with exponential backoff, then maps any remaining error to a
GSAB exception whose message tells the user — or an LLM agent — what to do next.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import logging
import random
import socket
import threading
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httplib2
from google.auth.credentials import Credentials as GoogleCredentials
from google.auth.exceptions import RefreshError, TransportError
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.errors import HttpError
from googleapiclient.http import build_http

from ..exceptions.custom_exceptions import (
    APIError,
    AuthError,
    GSABError,
    NotFoundError,
    PermissionDeniedError,
    QuotaExceededError,
    ValidationError,
)
from ..exceptions.custom_exceptions import ConnectionError as GSABConnectionError

logger = logging.getLogger(__name__)

# Statuses worth retrying: rate limiting and transient server errors.
RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})

_NETWORK_ERRORS = [
    ConnectionError,
    TimeoutError,
    socket.timeout,
    TransportError,
    http.client.IncompleteRead,
]
try:
    from httplib2 import ServerNotFoundError

    _NETWORK_ERRORS.append(ServerNotFoundError)
except ImportError:  # pragma: no cover - httplib2 is normally present with googleapiclient
    pass

# Transient transport failures worth retrying — a dropped connection or a timeout
# while waiting for data, not a permanent error.
_RETRYABLE_NETWORK = tuple(_NETWORK_ERRORS)

# googleapiclient request objects share an httplib2.Http instance, which is not safe
# to drive concurrently from worker threads. Real authorized requests get a per-call
# AuthorizedHttp (the pattern recommended by google-api-python-client). Plain test doubles
# have no shared transport to protect; the lock only covers a real unauthenticated
# httplib2 transport.
_EXECUTE_THREAD_LOCK = threading.Lock()


def error_for_status(status: int, detail: str) -> GSABError:
    """Map an HTTP status (from Sheets or gviz) to the closest GSAB exception."""
    low = detail.lower()
    if status == 401:
        return AuthError(
            f"Not authenticated with Google ({detail}). Run `gsab auth login` to sign in again."
        )
    if status == 403:
        if "quota" in low or "rate limit" in low or "ratelimit" in low:
            return QuotaExceededError(f"Google API quota exceeded ({detail}). Wait, then retry.")
        return PermissionDeniedError(
            f"Access denied ({detail}). Check this account can open the spreadsheet "
            "and that the needed scopes were granted at login."
        )
    if status == 404:
        return NotFoundError(
            f"Spreadsheet or tab not found ({detail}). Check the sheet id and tab name."
        )
    if status == 429:
        return QuotaExceededError(
            f"Rate limited by Google ({detail}). Retried with backoff — try again shortly."
        )
    if status == 400:
        return ValidationError(f"Google rejected the request ({detail}).")
    return APIError(f"Google Sheets API error {status or '?'}: {detail}")


def _status(error: HttpError) -> int:
    try:
        return int(error.resp.status)
    except (AttributeError, TypeError, ValueError):
        return 0


def _payload(error: HttpError) -> dict:
    try:
        content = error.content
        if isinstance(content, bytes):
            content = content.decode("utf-8")
        payload = json.loads(content)
        return payload if isinstance(payload, dict) else {}
    except (ValueError, AttributeError, TypeError, UnicodeDecodeError):
        return {}


def _detail(error: HttpError) -> str:
    """Pull Google's human-readable message out of the JSON error body."""
    try:
        return _payload(error)["error"]["message"]
    except KeyError:
        return str(error)


def _reasons(error: HttpError) -> set[str]:
    """Machine-readable Google error reasons, when the body supplies them."""
    try:
        errors = _payload(error)["error"]["errors"]
        return {str(item.get("reason", "")) for item in errors if isinstance(item, dict)}
    except KeyError:
        return set()


def _is_rate_limit_403(error: HttpError) -> bool:
    """Whether a 403 is a per-minute rate-limit error (worth retrying)."""
    if _status(error) != 403:
        return False
    reasons = {reason.lower() for reason in _reasons(error)}
    if {"ratelimitexceeded", "userratelimitexceeded"} & reasons:
        return True
    compact = "".join(ch for ch in _detail(error).lower() if ch.isalnum())
    return "ratelimitexceeded" in compact or "userratelimitexceeded" in compact


def retry_after_seconds(value) -> float:
    """Parse a Retry-After value (seconds or HTTP date) into a non-negative delay."""
    if isinstance(value, bytes):
        value = value.decode("ascii", errors="ignore")
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        pass
    try:
        date = parsedate_to_datetime(str(value))
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return max(0.0, (date - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError):
        return 0.0


def _retry_after(error: HttpError) -> float:
    """Seconds requested by a Retry-After response header, or 0 when absent/invalid."""
    try:
        headers = getattr(error.resp, "headers", error.resp)
        value = headers.get("retry-after") or headers.get("Retry-After")
    except AttributeError:
        return 0.0
    return retry_after_seconds(value)


def to_gsab_error(error: HttpError) -> GSABError:
    """Map a Google ``HttpError`` to the closest GSAB exception."""
    if _is_rate_limit_403(error):
        return QuotaExceededError(
            f"Google API rate limit exceeded ({_detail(error)}). "
            "Retried with backoff — try again shortly."
        )
    return error_for_status(_status(error), _detail(error))


async def _backoff(
    op: str, why: object, attempt: int, retries: int, base_delay: float, retry_after: float = 0.0
) -> None:
    # Exponential backoff plus bounded random jitter avoids a thundering herd. A
    # Retry-After header is a floor, never shortened by the exponential calculation.
    delay = max(base_delay * 2**attempt, retry_after) + random.uniform(0, base_delay)
    logger.warning(
        "Google API %s failed (%s); retry %d/%d in %.1fs", op, why, attempt + 1, retries, delay
    )
    await asyncio.sleep(delay)


def _execute_blocking(request):
    """Run one blocking googleapiclient request with a thread-safe HTTP transport."""
    request_http = getattr(request, "http", None)
    credentials = getattr(request_http, "credentials", None)
    if isinstance(credentials, GoogleCredentials):
        return request.execute(http=AuthorizedHttp(credentials, http=build_http()))
    if isinstance(request_http, httplib2.Http):
        with _EXECUTE_THREAD_LOCK:
            return request.execute()
    return request.execute()


async def execute(
    request,
    *,
    op: str = "request",
    retries: int = 5,
    base_delay: float = 0.5,
    idempotent: bool = True,
):
    """Run a Google API request, retrying transient errors with exponential backoff.

    The blocking ``request.execute()`` runs in a worker thread, so awaiting this never
    stalls the asyncio event loop. Real authorized googleapiclient requests are executed
    with a per-call authorized HTTP transport because their shared httplib2 transport is
    not thread-safe. Retries 429/5xx responses, 403 rate-limit errors, and transient
    network failures (dropped connection, timeout, incomplete read) for idempotent ops.
    For non-idempotent writes (``idempotent=False``, e.g. append or row deletion), only
    pre-commit rate limits (429 / rate-limit 403) are retried — truncated responses or
    5xx errors are never replayed so a committed write cannot apply twice.
    ``Retry-After`` is honored and jitter is added to exponential backoff. Maps anything
    that finally fails to a friendly GSAB exception, and a failed token refresh to
    ``AuthError``.

    Args:
        request: a built Google API request (anything with ``.execute()``).
        op: short label for logs, e.g. ``"read"`` or ``"insert"``.
        retries: max retry attempts for transient failures.
        base_delay: first backoff delay in seconds (doubles each attempt).
        idempotent: whether replaying the request is safe after a network/5xx error.

    Returns:
        The request's parsed response.

    Raises:
        GSABError: a friendly, mapped exception on non-retryable or final failure.
    """
    for attempt in range(retries + 1):
        try:
            return await asyncio.to_thread(_execute_blocking, request)
        except HttpError as e:
            status = _status(e)
            is_rate_limit = status == 429 or _is_rate_limit_403(e)
            retryable = is_rate_limit or (idempotent and status in RETRYABLE_STATUSES)
            if retryable and attempt < retries:
                await _backoff(op, status, attempt, retries, base_delay, _retry_after(e))
                continue
            raise to_gsab_error(e) from e
        except RefreshError as e:
            raise AuthError(
                f"Google session expired or was revoked ({e}). "
                "Run `gsab auth login` to sign in again."
            ) from e
        except _RETRYABLE_NETWORK as e:
            if idempotent and attempt < retries:
                await _backoff(op, type(e).__name__, attempt, retries, base_delay)
                continue
            raise GSABConnectionError(
                f"Network error during {op} ({e}). Check your connection and try again."
            ) from e
