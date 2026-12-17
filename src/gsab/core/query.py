"""Server-side querying via the Google Visualization API (gviz).

Pushes filtering, sorting and aggregation to Google's servers using the
Visualization API Query Language (a SQL subset) instead of fetching every row.
"""

from __future__ import annotations

import asyncio
import json
import random
from typing import Any, Optional
from urllib.parse import quote

_GVIZ_URL = "https://docs.google.com/spreadsheets/d/{id}/gviz/tq"


def _looks_like_html(text: str) -> bool:
    head = text.lstrip()[:200].lower()
    return head.startswith(("<!doctype html", "<html", "<head", "<body"))


def _html_error(text: str, status_code: int = 0):
    """Build the right GSAB error for an HTML sign-in/error page."""
    from ..exceptions.custom_exceptions import APIError, AuthError

    low = text[:5000].lower()
    if status_code in (401, 403) or "accounts.google" in low or "sign in" in low or "login" in low:
        return AuthError(
            "Google returned a sign-in page instead of query results. Your session is "
            "missing, expired, or cannot access this spreadsheet — run `gsab auth login` "
            "or check the account/share settings."
        )
    return APIError(
        f"Google returned an HTML error page instead of query results"
        f"{f' (HTTP {status_code})' if status_code else ''}."
    )


def parse_gviz_response(text: str) -> list:
    """Parse the JSONP-wrapped gviz payload into row dicts keyed by column label."""
    from ..exceptions.custom_exceptions import ValidationError

    if _looks_like_html(text):
        raise _html_error(text)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise ValidationError(f"Unexpected gviz response: {text[:120]!r}")
    try:
        payload = json.loads(text[start : end + 1])
    except json.JSONDecodeError as e:
        raise ValidationError(f"Unexpected gviz response: {text[:120]!r}") from e
    if payload.get("status") == "error":
        err = (payload.get("errors") or [{}])[0]
        msg = err.get("detailed_message") or err.get("message") or "invalid query"
        raise ValidationError(f"Query rejected by Google: {msg}. Columns are referenced by letter.")
    table = payload.get("table", {})
    cols = [(c.get("label") or c.get("id") or f"c{i}") for i, c in enumerate(table.get("cols", []))]
    rows = []
    for r in table.get("rows", []):
        cells = r.get("c") or []
        rows.append({label: (cell.get("v") if cell else None) for label, cell in zip(cols, cells)})
    return rows


def build_gviz_url(
    spreadsheet_id: str, sql: str, *, sheet: Optional[str] = None, headers: int = 1
) -> str:
    """Build the gviz request URL for a query."""
    params = {"tq": sql, "tqx": "out:json", "headers": str(headers)}
    if sheet:
        params["sheet"] = sheet
    query = "&".join(f"{k}={quote(str(v))}" for k, v in params.items())
    return f"{_GVIZ_URL.format(id=spreadsheet_id)}?{query}"


def _is_rate_limit_response(resp) -> bool:
    if resp.status_code == 429:
        return True
    if resp.status_code != 403:
        return False
    compact = "".join(ch for ch in resp.text.lower() if ch.isalnum())
    return "ratelimitexceeded" in compact or "userratelimitexceeded" in compact


def _response_retry_after(resp) -> float:
    try:
        value = resp.headers.get("Retry-After") or resp.headers.get("retry-after")
    except AttributeError:
        return 0.0
    from ..utils.errors import retry_after_seconds

    return retry_after_seconds(value)


async def run_gviz_query(
    credentials: Any,
    spreadsheet_id: str,
    sql: str,
    *,
    sheet: Optional[str] = None,
    retries: int = 4,
    base_delay: float = 0.5,
    timeout: float = 30,
    session: Any = None,
) -> list:
    """Execute a gviz query against a spreadsheet tab and return row dicts.

    The blocking HTTP call runs off the event loop. Transient network failures and
    429/5xx responses are retried with jittered exponential backoff, honoring a
    ``Retry-After`` response header when Google sends one. A final failure maps to a
    friendly GSAB exception.

    Pass ``session`` to reuse a persistent ``AuthorizedSession``; one is created for
    backwards compatibility when it is omitted.
    """
    from google.auth.transport.requests import AuthorizedSession
    from requests.exceptions import ChunkedEncodingError, Timeout
    from requests.exceptions import ConnectionError as ReqConnError

    from ..exceptions.custom_exceptions import ConnectionError as GSABConnectionError
    from ..utils.errors import RETRYABLE_STATUSES, error_for_status

    url = build_gviz_url(spreadsheet_id, sql, sheet=sheet)
    session = session or AuthorizedSession(credentials)
    transient = (ReqConnError, Timeout, ChunkedEncodingError)
    for attempt in range(retries + 1):
        try:
            resp = await asyncio.to_thread(session.get, url, timeout=timeout)
        except transient as e:
            if attempt < retries:
                await asyncio.sleep(base_delay * 2**attempt + random.uniform(0, base_delay))
                continue
            raise GSABConnectionError(
                f"Network error running query ({e}). Check your connection and try again."
            ) from e
        retry_after = _response_retry_after(resp)
        retryable_status = resp.status_code in RETRYABLE_STATUSES or _is_rate_limit_response(resp)
        if retryable_status and attempt < retries:
            delay = max(base_delay * 2**attempt, retry_after) + random.uniform(0, base_delay)
            await asyncio.sleep(delay)
            continue
        if resp.status_code >= 400:
            if _looks_like_html(resp.text):
                raise _html_error(resp.text, resp.status_code)
            raise error_for_status(resp.status_code, resp.text[:200].strip() or resp.reason)
        if _looks_like_html(resp.text):
            raise _html_error(resp.text, resp.status_code)
        return parse_gviz_response(resp.text)
    return []  # unreachable, but keeps the control flow explicit
