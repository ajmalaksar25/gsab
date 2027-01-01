"""Server-side querying via the Google Visualization API (gviz)."""

from __future__ import annotations

import asyncio
import json
import math
import random
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from google.auth.exceptions import RefreshError, TransportError
from google.auth.transport.requests import AuthorizedSession
from requests.exceptions import ChunkedEncodingError, SSLError, Timeout
from requests.exceptions import ConnectionError as ReqConnError

from ..exceptions.custom_exceptions import APIError, AuthError, ValidationError
from ..exceptions.custom_exceptions import ConnectionError as GSABConnectionError
from ..utils.errors import (
    RETRYABLE_STATUSES,
    error_for_status,
    refresh_error,
    retry_after_seconds,
)
from ._rows import validate_count
from .schema import FieldType

if TYPE_CHECKING:
    from .sheet_manager import SheetManager

_GVIZ_URL = "https://docs.google.com/spreadsheets/d/{id}/gviz/tq"


def _looks_like_html(text: str) -> bool:
    head = text.lstrip()[:200].lower()
    return head.startswith(("<!doctype html", "<html", "<head", "<body"))


def _html_error(text: str, status_code: int = 0):
    """Build the right GSAB error for an HTML sign-in/error page."""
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


def parse_gviz_response(text: str) -> list[dict[str, Any]]:
    """Parse the JSONP-wrapped gviz payload into row dicts keyed by column label."""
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
        rows.append(
            {
                label: (cell.get("v") if cell else None)
                for label, cell in zip(cols, cells, strict=False)
            }
        )
    return rows


def build_gviz_url(
    spreadsheet_id: str, sql: str, *, sheet: str | None = None, headers: int = 1
) -> str:
    """Build the gviz request URL for a query."""
    params = {"tq": sql, "tqx": "out:json", "headers": str(headers)}
    if sheet:
        params["sheet"] = sheet
    query = "&".join(f"{k}={quote(str(v))}" for k, v in params.items())
    return f"{_GVIZ_URL.format(id=spreadsheet_id)}?{query}"


def _quote_text(value: str) -> str:
    # gviz strings have no escape sequences: text runs to the next matching quote.
    if "'" not in value:
        return f"'{value}'"
    if '"' not in value:
        return f'"{value}"'
    raise ValidationError(
        "The gviz query language cannot express text with both ' and \" in it. "
        "Use read() with a filter instead."
    )


def format_gviz_literal(value: Any) -> str:
    """Format one Python value as a safely quoted gviz literal."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, datetime):
        text = value.strftime("%Y-%m-%d %H:%M:%S")
        if value.microsecond:
            text += f".{value.microsecond // 1000:03d}"
        return f"datetime '{text}'"
    if isinstance(value, date):
        return f"date '{value.isoformat()}'"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValidationError("Cannot use NaN or infinity as a query literal.")
        # gviz numbers are decimal notation only — expand any exponent repr().
        return format(Decimal(repr(value)), "f")
    if isinstance(value, str):
        return _quote_text(value)
    raise ValidationError(
        f"Unsupported query literal type {type(value).__name__}. "
        "Use str, int, float, bool, date, datetime, or None."
    )


class QueryBuilder:
    """Injection-safe, chainable builder for server-side gviz queries."""

    _OPERATORS = {
        "=",
        "!=",
        "<",
        "<=",
        ">",
        ">=",
        "contains",
        "starts_with",
        "ends_with",
        "in",
        "is_null",
        "is_not_null",
    }
    _TEXT_OPERATORS = {
        "contains": "contains",
        "starts_with": "starts with",
        "ends_with": "ends with",
    }

    def __init__(
        self, manager: SheetManager, fields: tuple[str, ...] = (), *, native_dates: bool = False
    ):
        self._manager = manager
        self._fields = fields
        for field in fields:
            manager.column(field)
        self._native_dates = native_dates
        self._where: list[tuple[str, list[str]]] = []
        self._order: list[tuple[str, bool]] = []
        self._limit: int | None = None
        self._offset: int | None = None

    def _literal(self, field: str, value: Any) -> str:
        """Format one value matching GSAB's stored representation."""
        field_def = self._manager._field_map.get(field)
        if (
            field_def is not None
            and field_def.field_type in (FieldType.DATE, FieldType.DATETIME)
            and value is not None
        ):
            converted = self._manager.schema._convert_value(value, field_def.field_type)
            if self._native_dates:
                return format_gviz_literal(converted)
            return format_gviz_literal(converted.isoformat())
        return format_gviz_literal(value)

    def _refuse_encrypted(self, field: str) -> None:
        if self._manager._field_map[field].encrypted:
            raise ValidationError(
                f"Google cannot filter or sort encrypted field '{field}'. Use read() instead."
            )

    def where(self, field: str, op: str, value: Any = None) -> QueryBuilder:
        """Add an ANDed WHERE condition and return this builder."""
        self._manager.column(field)
        if not isinstance(op, str) or op not in self._OPERATORS:
            raise ValidationError(
                f"Unknown query operator {op!r}. Use one of: {', '.join(sorted(self._OPERATORS))}."
            )
        if op not in ("is_null", "is_not_null"):
            self._refuse_encrypted(field)
        if op in ("is_null", "is_not_null"):
            if value is not None:
                raise ValidationError(f"Operator {op} does not take a value.")
            tests = ["is not null" if op == "is_not_null" else "is null"]
        elif op == "in":
            if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple, set)):
                raise ValidationError("Operator 'in' expects a non-empty list, tuple or set.")
            values = list(value)
            if not values:
                raise ValidationError("Operator 'in' expects at least one value.")
            tests = [f"= {self._literal(field, v)}" for v in values]
        else:
            sql_op = self._TEXT_OPERATORS.get(op, op)
            literal = (
                format_gviz_literal(str(value))
                if op in self._TEXT_OPERATORS
                else self._literal(field, value)
            )
            tests = [f"{sql_op} {literal}"]
        self._where.append((field, tests))
        return self

    def _condition(self, field: str, tests: list[str]) -> str:
        column = self._manager.column(field)
        joined = " OR ".join(f"{column} {test}" for test in tests)
        return f"({joined})" if len(tests) > 1 else joined

    def order_by(self, field: str, desc: bool = False) -> QueryBuilder:
        """Add an ORDER BY key; ascending unless ``desc=True``."""
        if not isinstance(desc, bool):
            raise ValidationError("desc must be a boolean.")
        self._manager.column(field)
        self._refuse_encrypted(field)
        self._order.append((field, desc))
        return self

    def limit(self, n: int) -> QueryBuilder:
        """Limit the result count (0 is allowed)."""
        self._limit = validate_count(n, "limit")
        return self

    def offset(self, n: int) -> QueryBuilder:
        """Skip this many result rows."""
        self._offset = validate_count(n, "offset")
        return self

    def to_sql(self) -> str:
        """Render the chain as a gviz query string."""
        column = self._manager.column
        select = "SELECT " + (", ".join(map(column, self._fields)) or "*")
        parts = [select]
        if self._where:
            parts.append("WHERE " + " AND ".join(self._condition(*w) for w in self._where))
        if self._order:
            ordering = ", ".join(column(f) + (" DESC" if desc else "") for f, desc in self._order)
            parts.append("ORDER BY " + ordering)
        if self._limit is not None:
            parts.append(f"LIMIT {self._limit}")
        if self._offset is not None:
            parts.append(f"OFFSET {self._offset}")
        return " ".join(parts)

    async def run(self) -> list[dict[str, Any]]:
        """Execute the built query through the manager's server-side query path."""
        await self._manager._refresh_headers()
        return await self._manager.query(self.to_sql())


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
    return retry_after_seconds(value)


async def run_gviz_query(
    credentials: Any,
    spreadsheet_id: str,
    sql: str,
    *,
    sheet: str | None = None,
    retries: int = 4,
    base_delay: float = 0.5,
    timeout: float = 30,
    session: Any = None,
) -> list[dict[str, Any]]:
    """Execute a gviz query against a spreadsheet tab and return row dicts."""
    url = build_gviz_url(spreadsheet_id, sql, sheet=sheet)
    session = session or AuthorizedSession(credentials)
    transient = (ReqConnError, Timeout, ChunkedEncodingError, TransportError)
    for attempt in range(retries + 1):
        try:
            resp = await asyncio.to_thread(session.get, url, timeout=timeout)
        except RefreshError as e:
            raise refresh_error(e) from e
        except SSLError as e:
            raise GSABConnectionError(
                "Could not verify Google's TLS certificate for this query. Check the system clock, "
                "proxy and trusted certificates."
            ) from e
        except transient as e:
            if attempt < retries:
                await asyncio.sleep(base_delay * 2**attempt + random.uniform(0, base_delay))
                continue
            raise GSABConnectionError(
                "Could not reach Google to run this query. Check your connection and try again."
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
    return []
