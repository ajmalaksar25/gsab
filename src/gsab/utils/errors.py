"""Translate Google API errors into friendly GSAB exceptions, with retry/backoff."""

from __future__ import annotations

import asyncio
import http.client
import json
import logging
import random
import ssl
import threading
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httplib2
from google.auth.credentials import Credentials as GoogleCredentials
from google.auth.exceptions import RefreshError, TransportError
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.errors import HttpError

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

RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})

_RETRYABLE_NETWORK = (
    OSError,
    TransportError,
    http.client.IncompleteRead,
    httplib2.ServerNotFoundError,
)

_LOCAL_FILE_ERRORS = (FileNotFoundError, PermissionError, IsADirectoryError, NotADirectoryError)

_OPEN_HINT = (
    'If GSAB did not create this sheet, run `gsab open "LINK"` (over MCP, call open_sheet) '
    "and choose it in Google's window. With a service account, share the sheet with its email "
    "address instead."
)

# httplib2.Http is not thread-safe, and requests built from one service share it.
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
        if "has not been used in project" in low or "accessnotconfigured" in low:
            return APIError(f"This Google Cloud project cannot use the API yet: {detail}")
        return PermissionDeniedError(
            f"Access denied ({detail}). Check this account can open the spreadsheet "
            "and that the needed scopes were granted at login. "
            f"{_OPEN_HINT}"
        )
    if status == 404:
        return NotFoundError(
            f"Spreadsheet or tab not found ({detail}). Check the sheet id and tab name. "
            f"{_OPEN_HINT}"
        )
    if status == 429:
        return QuotaExceededError(
            f"Rate limited by Google ({detail}). Retried with backoff — try again shortly."
        )
    if status == 400:
        return ValidationError(f"Google rejected the request ({detail}).")
    return APIError(f"Google Sheets API error {status or '?'}: {detail}")


def refresh_error(error: RefreshError) -> AuthError:
    """Map a failed token refresh to the sign-in-again error."""
    return AuthError(
        f"Google session expired or was revoked ({error}). Run `gsab auth login` to sign in again."
    )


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
    delay = max(base_delay * 2**attempt, retry_after) + random.uniform(0, base_delay)
    logger.warning(
        "Google API %s failed (%s); retry %d/%d in %.1fs", op, why, attempt + 1, retries, delay
    )
    await asyncio.sleep(delay)


class _NoReplayHttp(httplib2.Http):
    """httplib2 resends any request, even a POST, when the link closes without a reply.

    Report that as a dropped connection instead, so only `execute` decides what to retry.
    """

    def _conn_request(self, conn, *args):
        read = conn.getresponse

        def getresponse():
            try:
                return read()
            except http.client.BadStatusLine as e:
                raise ConnectionResetError(f"connection closed without a reply ({e})") from e

        conn.getresponse = getresponse
        try:
            return super()._conn_request(conn, *args)
        finally:
            conn.getresponse = read


def _execute_blocking(request):
    """Run one blocking googleapiclient request with a thread-safe HTTP transport."""
    request_http = getattr(request, "http", None)
    credentials = getattr(request_http, "credentials", None)
    if isinstance(credentials, GoogleCredentials):
        return request.execute(http=AuthorizedHttp(credentials, http=_NoReplayHttp(timeout=60)))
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
    budget=None,
):
    """Run a Google API request, retrying transient errors with exponential backoff."""
    for attempt in range(retries + 1):
        if budget is not None:
            await budget.acquire()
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
            raise refresh_error(e) from e
        except ssl.SSLCertVerificationError as e:
            raise GSABConnectionError(
                f"Could not verify the server's TLS certificate during {op} ({e}). Check this "
                "machine's clock, its CA certificates, and any proxy that inspects HTTPS."
            ) from e
        except _LOCAL_FILE_ERRORS:
            raise
        except _RETRYABLE_NETWORK as e:
            if idempotent and attempt < retries:
                await _backoff(op, type(e).__name__, attempt, retries, base_delay)
                continue
            advice = (
                "Check your connection and try again."
                if idempotent
                else "Google may have applied it already: check the sheet before trying again."
            )
            raise GSABConnectionError(f"Network error during {op} ({e}). {advice}") from e
