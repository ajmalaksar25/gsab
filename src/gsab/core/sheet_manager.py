import asyncio
import inspect
import json
import logging
import os
import re
import threading
from datetime import date, datetime
from functools import cmp_to_key
from types import TracebackType
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence, Tuple, Type, Union

from googleapiclient.discovery import build

from ..exceptions.custom_exceptions import (
    APIError,
    DuplicateKeyError,
    EncryptionError,
    NotFoundError,
    QuotaExceededError,
    ValidationError,
)
from ..exceptions.custom_exceptions import ConnectionError as GSABConnectionError
from ..utils.encryption import Encryptor
from ..utils.errors import execute
from .connection import SheetConnection
from .policy import AccessPolicy
from .schema import Field, FieldType, Schema

if TYPE_CHECKING:
    from .query import QueryBuilder

logger = logging.getLogger(__name__)

_OPERATORS = (
    "$eq",
    "$ne",
    "$gt",
    "$gte",
    "$lt",
    "$lte",
    "$in",
    "$nin",
    "$contains",
    "$regex",
)

# Google chart types: `basicChart` covers most; PIE uses its own spec.
_BASIC_CHARTS = frozenset({"COLUMN", "BAR", "LINE", "AREA", "SCATTER", "COMBO", "STEPPED_AREA"})
_CHART_TYPES = _BASIC_CHARTS | {"PIE"}


def _col_letter(idx: int) -> str:
    """Return the A1 column letters for a 0-based column index (0 -> A, 26 -> AA)."""
    if idx < 0:
        raise ValidationError(f"Column index must be non-negative, got {idx}.")
    letters = ""
    while True:
        idx, rem = divmod(idx, 26)
        letters = chr(ord("A") + rem) + letters
        if idx == 0:
            return letters
        idx -= 1


def _quote_tab(tab: str) -> str:
    """Quote a tab name for A1 notation, escaping embedded single quotes."""
    return "'" + tab.replace("'", "''") + "'"


def _match_op(actual: Any, op: str, target: Any) -> bool:
    """Evaluate a single filter operator against a record value."""
    try:
        if op == "$eq":
            return actual == target
        if op == "$ne":
            return actual != target
        if op == "$gt":
            return actual is not None and actual > target
        if op == "$gte":
            return actual is not None and actual >= target
        if op == "$lt":
            return actual is not None and actual < target
        if op == "$lte":
            return actual is not None and actual <= target
        if op == "$in":
            return actual in target
        if op == "$nin":
            return actual not in target
        if op == "$contains":
            return actual is not None and target is not None and str(target) in str(actual)
        if op == "$regex":
            if actual is None:
                return False
            try:
                return re.search(target, str(actual)) is not None
            except re.error as e:
                raise ValidationError(f"Invalid $regex pattern {target!r}: {e}") from e
    except TypeError:
        return False
    raise ValidationError(f"Unknown filter operator: {op}. Use one of: {', '.join(_OPERATORS)}.")


class SheetManager:
    """Async CRUD over one Google Sheet tab, driven by a `Schema`.

    Binds a `SheetConnection` to a `Schema` (one tab = one table) and exposes
    create / insert / read / update / delete / `upsert()`, server-side `query()`,
    reactive `watch()` (Experimental polling), one-call public `share()`, the pandas
    bridge (`to_dataframe()` / `from_dataframe()`) and native `chart()`.
    Validation runs on every write; fields flagged `encrypted=True` are sealed
    before they reach the sheet and decrypted on read. A `unique`/`primary_key`
    field is enforced on insert/upsert (read-check-write; `DuplicateKeyError`).

    Args:
        connection: a `SheetConnection` (connected lazily on first use).
        schema: the `Schema` describing the tab.
        encryption_key: Fernet key; required only if the schema has encrypted fields.
        policy: optional AccessPolicy guardrails.
        sheet_id: optional existing spreadsheet id to attach immediately.

    Example:
        db = SheetManager(connection, schema, encryption_key=key)
        await db.create_sheet("My App DB")
        await db.insert({"id": 1, "name": "Ada"})
        rows = await db.read({"id": {"$gte": 1}})

    Every method raises a subclass of `GSABError` on failure — `ValidationError`
    for bad input, `NotFoundError` for a missing sheet, `QuotaExceededError` when
    rate-limited. Transient errors (429/5xx, dropped connections) are retried
    automatically with backoff.
    """

    def __init__(
        self,
        connection: SheetConnection,
        schema: Schema,
        encryption_key: Optional[str] = None,
        *,
        policy: Optional[AccessPolicy] = None,
        sheet_id: Optional[str] = None,
    ):
        """Initialize sheet manager."""
        self.connection = connection
        self.schema = schema
        self._sheet_id = None
        self._tab_id_cache: Dict[Tuple[str, str], int] = {}
        self._drive_service = None
        self._drive_lock = threading.Lock()
        self.policy = policy or AccessPolicy()
        self._created_ids: set[str] = set()
        self._field_map = {field.name: field for field in self.schema.fields}
        self.sheet_id = sheet_id

        # Initialize encryptor only if we have encrypted fields
        has_encrypted_fields = any(field.encrypted for field in self.schema.fields)
        if has_encrypted_fields:
            key = encryption_key or os.environ.get("ENCRYPTION_KEY")
            if not key:
                raise EncryptionError(
                    "This schema has encrypted fields but no encryption key was provided. "
                    "Pass encryption_key=... or set ENCRYPTION_KEY; refusing to write plaintext."
                )
            self.encryptor = Encryptor(key)
        else:
            self.encryptor = None

    @property
    def sheet_id(self) -> Optional[str]:
        """The bound spreadsheet id."""
        return self._sheet_id

    @sheet_id.setter
    def sheet_id(self, value: Optional[str]) -> None:
        # Tab numeric ids are only valid for a particular spreadsheet. Changing the
        # binding must never reuse metadata fetched for the previous spreadsheet.
        if value != self._sheet_id:
            self._tab_id_cache.clear()
        self._sheet_id = value

    def _require_sheet(self) -> None:
        """Ensure a spreadsheet is bound (and policy-allowed) before an operation runs."""
        if not self.sheet_id:
            raise ValidationError(
                "No spreadsheet bound. Call `await db.create_sheet(title)` first, "
                "or set `db.sheet_id` to an existing spreadsheet id."
            )
        if self.sheet_id not in self._created_ids:
            self.policy.ensure_sheet_allowed(self.sheet_id)

    async def _ensure_connected(self) -> None:
        if not self.connection.is_connected():
            await self.connection.connect()

    async def __aenter__(self) -> "SheetManager":
        """Connect the underlying connection and return this manager."""
        await self._ensure_connected()
        return self

    async def __aexit__(
        self,
        exc_type: Optional[Type[BaseException]],
        exc: Optional[BaseException],
        traceback: Optional[TracebackType],
    ) -> bool:
        """Close connection resources owned by the manager; never deletes sheet data."""
        closer = getattr(self.connection, "aclose", None)
        if not callable(closer):
            closer = getattr(self.connection, "close", None)
        if callable(closer):
            result = closer()
            if inspect.isawaitable(result):
                await result
            return False

        # Duck-typed/test connections may not expose close(). Close the persistent
        # authorized gviz session directly when one is visible.
        session = getattr(self.connection, "_authorized_session", None)
        if session is not None:
            close = getattr(session, "close", None)
            if callable(close):
                result = close()
                if inspect.isawaitable(result):
                    await result
            try:
                self.connection._authorized_session = None
            except AttributeError:
                pass
        return False

    async def create_sheet(self, title: str) -> str:
        """
        Create a new sheet with the defined schema.

        Args:
            title: Name of the sheet

        Returns:
            Sheet ID
        """
        self.policy.ensure_writable("create_sheet")
        await self._ensure_connected()
        spreadsheet = {
            "properties": {"title": title},
            "sheets": [
                {
                    "properties": {
                        "title": self.schema.name,
                        # Sheets default to 26 columns; size wide grids up front so schemas
                        # beyond Z accept writes, with two spare columns for chart anchoring.
                        "gridProperties": {"columnCount": max(26, len(self.schema.fields) + 2)},
                    },
                    "data": [{"rowData": {"values": self._create_header_row()}}],
                }
            ],
        }
        result = await execute(
            self.connection.service.spreadsheets().create(body=spreadsheet),
            op="create_sheet",
            idempotent=False,
        )
        self.sheet_id = result["spreadsheetId"]
        self._created_ids.add(self.sheet_id)
        sheets = result.get("sheets") or []
        if sheets:
            created_tab_id = sheets[0].get("properties", {}).get("sheetId")
            if created_tab_id is not None:
                self._tab_id_cache[(self.sheet_id, self.schema.name)] = created_tab_id
        logger.info("Created new sheet with ID: %s", self.sheet_id)
        self.policy.emit({"op": "create_sheet", "sheet_id": self.sheet_id, "title": title})
        return self.sheet_id

    async def create_tab(self) -> int:
        """Create this schema's tab inside the already-bound spreadsheet.

        Adds a tab named ``schema.name`` with enough columns for the schema, writes the
        header row, caches the tab's numeric sheetId, and returns that id. The manager
        must already be bound to a spreadsheet (``sheet_id`` or ``create_sheet()``).

        Raises:
            ValidationError: no spreadsheet is bound.
            PolicyError: the policy is read-only.
            GSABError: the API rejects the tab (for example, a duplicate title).
        """
        self._require_sheet()
        self.policy.ensure_writable("create_tab")
        await self._ensure_connected()
        request = {
            "addSheet": {
                "properties": {
                    "title": self.schema.name,
                    "gridProperties": {"columnCount": max(26, len(self.schema.fields) + 2)},
                }
            }
        }
        result = await execute(
            self.connection.service.spreadsheets().batchUpdate(
                spreadsheetId=self.sheet_id, body={"requests": [request]}
            ),
            op="create_tab",
            idempotent=False,
        )
        properties = (result.get("replies") or [{}])[0].get("addSheet", {}).get("properties", {})
        tab_id = properties.get("sheetId")

        last_col = _col_letter(max(0, len(self.schema.fields) - 1))
        await execute(
            self.connection.service.spreadsheets()
            .values()
            .update(
                spreadsheetId=self.sheet_id,
                range=f"{_quote_tab(self.schema.name)}!A1:{last_col}1",
                valueInputOption="RAW",
                body={"values": [[field.name for field in self.schema.fields]]},
            ),
            op="create_tab",
        )
        # Cache only after both tab creation and header initialization succeed.
        if tab_id is not None:
            self._tab_id_cache[(self.sheet_id, self.schema.name)] = tab_id
        else:
            # Some test doubles and older client responses omit the reply; resolve by title.
            tab_id = await self._tab_id()
        logger.info("Created tab %s in sheet %s", self.schema.name, self.sheet_id)
        self.policy.emit(
            {
                "op": "create_tab",
                "sheet_id": self.sheet_id,
                "tab": self.schema.name,
                "tab_id": tab_id,
            }
        )
        return tab_id

    async def ensure_tab(self) -> int:
        """Return this tab's numeric id, creating it (or repairing an empty header) first."""
        self._require_sheet()
        self.policy.ensure_writable("create_tab")
        await self._ensure_connected()
        try:
            tab_id = await self._tab_id()
        except NotFoundError:
            return await self.create_tab()
        # If an earlier create_tab() failed after adding the grid, row 1 may still be empty.
        header_res = await execute(
            self.connection.service.spreadsheets()
            .values()
            .get(spreadsheetId=self.sheet_id, range=f"{_quote_tab(self.schema.name)}!1:1"),
            op="ensure_tab",
        )
        headers = (header_res.get("values") or [[]])[0]
        if not headers:
            last_col = _col_letter(max(0, len(self.schema.fields) - 1))
            await execute(
                self.connection.service.spreadsheets()
                .values()
                .update(
                    spreadsheetId=self.sheet_id,
                    range=f"{_quote_tab(self.schema.name)}!A1:{last_col}1",
                    valueInputOption="RAW",
                    body={"values": [[field.name for field in self.schema.fields]]},
                ),
                op="create_tab",
            )
        return tab_id

    @classmethod
    async def from_sheet(
        cls,
        connection: SheetConnection,
        sheet_id: str,
        *,
        tab: Optional[Union[str, int]] = None,
        policy: Optional[AccessPolicy] = None,
        encryption_key: Optional[str] = None,
    ) -> "SheetManager":
        """Attach to an existing spreadsheet tab, inferring text fields from its header.

        Args:
            connection: a SheetConnection (connected here when needed).
            sheet_id: the spreadsheet id to attach.
            tab: tab title or zero-based tab index; defaults to tab 0.
            policy: optional AccessPolicy guardrails.
            encryption_key: Fernet key for schemas with encrypted fields.

        Returns:
            A bound SheetManager whose schema has one optional STRING field per header cell.

        Raises:
            ValidationError: the sheet has no usable header row or headers are duplicated.
            NotFoundError: the spreadsheet or requested tab does not exist.
            PolicyError: the sheet is outside the policy allowlist.
        """
        if not sheet_id:
            raise ValidationError("from_sheet requires a spreadsheet id.")
        policy_obj = policy or AccessPolicy()
        policy_obj.ensure_sheet_allowed(sheet_id)
        if not connection.is_connected():
            await connection.connect()

        meta = await execute(
            connection.service.spreadsheets().get(
                spreadsheetId=sheet_id, fields="sheets.properties(sheetId,title)"
            ),
            op="from_sheet",
        )
        sheets = meta.get("sheets") or []
        if not sheets:
            raise NotFoundError(f"Spreadsheet {sheet_id} has no tabs, or was not found.")

        properties = None
        if tab is None:
            properties = sheets[0].get("properties", {})
        elif isinstance(tab, int) and not isinstance(tab, bool):
            if 0 <= tab < len(sheets):
                properties = sheets[tab].get("properties", {})
        elif isinstance(tab, str):
            for sheet in sheets:
                candidate = sheet.get("properties", {})
                if candidate.get("title") == tab:
                    properties = candidate
                    break
        else:
            raise ValidationError("tab must be a tab title string, a zero-based index, or None.")
        if properties is None:
            available = ", ".join(
                str(sheet.get("properties", {}).get("title", "?")) for sheet in sheets
            )
            raise NotFoundError(
                f"Tab {tab!r} not found in spreadsheet {sheet_id}. Available tabs: {available}."
            )

        tab_title = properties.get("title")
        if not tab_title:
            raise NotFoundError(f"Spreadsheet {sheet_id} has no readable tab title.")
        result = await execute(
            connection.service.spreadsheets()
            .values()
            .get(spreadsheetId=sheet_id, range=f"{_quote_tab(tab_title)}!1:1"),
            op="from_sheet",
        )
        headers = (result.get("values") or [[]])[0]
        names = [str(header) for header in headers if header not in (None, "")]
        if not names:
            raise ValidationError(
                f"Tab '{tab_title}' in spreadsheet {sheet_id} has no header row "
                "to infer a schema from."
            )
        if len(names) != len(headers):
            raise ValidationError(
                f"Tab '{tab_title}' has a blank header cell; fill or remove it before attaching."
            )
        if len(set(names)) != len(names):
            raise ValidationError(f"Tab '{tab_title}' has duplicate header names.")

        schema = Schema(
            tab_title, [Field(name, FieldType.STRING, required=False) for name in names]
        )
        manager = cls(
            connection,
            schema,
            encryption_key=encryption_key,
            policy=policy_obj,
            sheet_id=sheet_id,
        )
        if properties.get("sheetId") is not None:
            manager._tab_id_cache[(sheet_id, tab_title)] = properties["sheetId"]
        return manager

    def _cell(self, field, value: Any) -> Any:
        """Typed cell value for one field — encrypts flagged fields, keeps native types.

        Numbers and booleans are written as their JSON types so Google stores them
        as real numbers (enabling server-side numeric queries via ``query()``).
        Strings stay strings under ``RAW`` input, so a leading ``=`` is inert text,
        never an executable formula. Dates are stored as ISO text.
        """
        if value is None:
            value = field.resolve_default()
        if value is None or value == "":
            return ""
        value = self.schema._convert_value(value, field.field_type)
        if field.field_type == FieldType.JSON:
            # Store JSON as a serialized string (so it round-trips back to an object).
            value = json.dumps(value, default=str)
        if isinstance(value, (date, datetime)):
            value = value.isoformat()
        if field.encrypted:
            if self.encryptor is None:
                raise EncryptionError(f"Field '{field.name}' requires an encryption key.")
            return self.encryptor.encrypt(value)
        return value

    def _encode_row(self, data: Dict[str, Any]) -> List[Any]:
        """Validate one record and return its typed cell values."""
        errors = self.schema.validate(data)
        if errors:
            raise ValidationError(f"Validation errors: {', '.join(errors)}")
        return [self._cell(field, data.get(field.name)) for field in self.schema.fields]

    def _ensure_known_fields(self, values: Dict[str, Any], action: str) -> None:
        unknown = sorted(set(values) - set(self._field_map))
        if unknown:
            raise ValidationError(
                f"Unknown field(s) in {action}: {', '.join(unknown)}. "
                f"Fields: {', '.join(self._field_map)}."
            )

    def _validate_supplied_fields(
        self, values: Dict[str, Any], *, reject_required_empty: bool = False
    ) -> None:
        errors = []
        for name, value in values.items():
            field = self._field_map[name]
            if (
                reject_required_empty
                and value in (None, "")
                and (field.required or field.primary_key)
            ):
                errors.append(f"Field {name} is required")
                continue
            errors.extend(self.schema.validate_value(name, value))
        if errors:
            raise ValidationError(f"Validation errors: {', '.join(errors)}")

    def _check_update_unique(
        self,
        updates: Dict[str, Any],
        matching_records: List[Dict[str, Any]],
        all_records: List[Dict[str, Any]],
    ) -> None:
        for field in self.schema.unique_fields:
            if field.name not in updates:
                continue
            raw = updates[field.name]
            if raw is None and field.has_default:
                raw = field.resolve_default()
            if raw in (None, ""):
                continue
            if len(matching_records) > 1:
                raise DuplicateKeyError(
                    f"Cannot set unique field '{field.name}' on {len(matching_records)} rows "
                    "to the same value. Narrow the filters or omit that field."
                )
            typed = self.schema._convert_value(raw, field.field_type)
            row_index = matching_records[0]["_row_index"]
            if any(
                row["_row_index"] != row_index and row.get(field.name) == typed
                for row in all_records
            ):
                raise DuplicateKeyError(
                    f"Duplicate value for unique field '{field.name}': {typed!r} already exists."
                )

    def _check_upsert_unique(
        self,
        deduped: Dict[Any, Dict[str, Any]],
        by_key: Dict[Any, List[Dict[str, Any]]],
        key: str,
    ) -> None:
        unique_fields = [field for field in self.schema.unique_fields if field.name != key]
        if not unique_fields:
            return

        existing = [row for rows in by_key.values() for row in rows]
        updates_by_row = {
            row["_row_index"]: record
            for key_value, record in deduped.items()
            for row in by_key.get(key_value, [])
        }
        assignments: Dict[str, List[tuple]] = {field.name: [] for field in unique_fields}
        for key_value, record in deduped.items():
            matches = by_key.get(key_value, [])
            for field in unique_fields:
                if field.name in record:
                    raw = record[field.name]
                    if raw is None and field.default is not None:
                        raw = field.default
                elif not matches and field.default is not None:
                    raw = field.default
                else:
                    continue
                if raw in (None, ""):
                    continue
                typed = self.schema._convert_value(raw, field.field_type)
                if len(matches) > 1:
                    raise DuplicateKeyError(
                        f"Cannot set unique field '{field.name}' on {len(matches)} rows "
                        "to the same value. Resolve the duplicate key rows first."
                    )
                assignments[field.name].append((typed, key_value, matches))

        for field in unique_fields:
            seen = set()
            for typed, _, matches in assignments[field.name]:
                if typed in seen:
                    raise DuplicateKeyError(
                        f"Duplicate value for unique field '{field.name}': {typed!r} "
                        "appears more than once in this batch."
                    )
                seen.add(typed)
                own_rows = {row["_row_index"] for row in matches}
                for row in existing:
                    if row["_row_index"] in own_rows:
                        continue
                    updating = updates_by_row.get(row["_row_index"])
                    if updating and field.name in updating:
                        final_raw = updating[field.name]
                        if final_raw is None and field.default is not None:
                            final_raw = field.default
                    else:
                        final_raw = row.get(field.name)
                    if final_raw in (None, ""):
                        continue
                    final = self.schema._convert_value(final_raw, field.field_type)
                    if final == typed:
                        raise DuplicateKeyError(
                            f"Duplicate value for unique field '{field.name}': {typed!r} "
                            "already exists."
                        )

    def _decode_value(self, field, value: Any) -> Any:
        """Decrypt (if flagged) and convert a raw cell to the field's Python type."""
        if value is None or value == "":
            return None
        if field.encrypted:
            if self.encryptor is None:
                raise EncryptionError(f"Field '{field.name}' requires an encryption key.")
            try:
                value = self.encryptor.decrypt(value)
            except EncryptionError:
                raise
            except Exception as e:
                raise EncryptionError(f"Failed to decrypt field '{field.name}'.") from e
        try:
            return self.schema._convert_value(value, field.field_type)
        except ValidationError:
            if field.field_type == FieldType.BOOLEAN:
                raise
            return str(value)

    async def insert(self, data: Dict[str, Any]) -> None:
        """Insert a single record.

        Args:
            data: field name -> value; validated against the schema first.
                Missing optional fields use their ``default`` (or an empty cell).

        Raises:
            ValidationError: the record fails schema validation, or no sheet is bound.
            GSABError: on an API failure (e.g. NotFoundError, QuotaExceededError).
        """
        await self.bulk_insert([data])

    async def bulk_insert(self, records: List[Dict[str, Any]]) -> int:
        """Insert many records in a single append call. Returns the number inserted.

        If the schema declares any `unique` / `primary_key` field, the batch is
        checked against the existing rows (and itself) first and a clashing key
        raises `DuplicateKeyError` — use `upsert()` to insert-or-update instead.
        That check is a read-check-write, so two concurrent inserts of the same new
        key can still both land; schemas with no unique field skip the read entirely.
        """
        self._require_sheet()
        self.policy.ensure_writable("insert")
        await self._ensure_connected()
        materialized = [self.schema.apply_defaults(r) for r in records]
        rows = [self._encode_row(r) for r in materialized]
        if not rows:
            return 0
        await self._check_unique(materialized)
        await self._append_rows(rows)
        logger.info("Inserted %d row(s)", len(rows))
        self.policy.emit({"op": "insert", "sheet_id": self.sheet_id, "count": len(rows)})
        return len(rows)

    async def _append_rows(self, rows: List[List[Any]]) -> None:
        """Append already-encoded rows to the tab (no validation or uniqueness check)."""
        await execute(
            self.connection.service.spreadsheets()
            .values()
            .append(
                spreadsheetId=self.sheet_id,
                range=f"{_quote_tab(self.schema.name)}!A:A",
                valueInputOption="RAW",
                body={"values": rows},
            ),
            op="insert",
            idempotent=False,
        )

    async def _check_unique(self, records: List[Dict[str, Any]]) -> None:
        """Reject a batch that would duplicate any `unique`/`primary_key` field.

        Compares incoming values (in their schema type) against the values already
        in the sheet and against earlier records in the same batch. No-ops when the
        schema has no unique field, so the common insert path stays read-free.
        """
        if not self.schema.unique_fields:
            return
        existing = await self._read_indexed()
        for field in self.schema.unique_fields:
            seen = {r.get(field.name) for r in existing if r.get(field.name) not in (None, "")}
            for record in records:
                value = record.get(field.name)
                if value in (None, ""):
                    continue
                typed = self.schema._convert_value(value, field.field_type)
                if typed in seen:
                    raise DuplicateKeyError(
                        f"Duplicate value for unique field '{field.name}': {typed!r} "
                        f"already exists. Use upsert() to insert-or-update, or change it."
                    )
                seen.add(typed)

    async def from_dataframe(self, df) -> int:
        """Insert every row of a pandas DataFrame in bulk. Returns the number inserted."""
        return await self.bulk_insert(df.to_dict("records"))

    async def to_dataframe(self, filters: Optional[Dict[str, Any]] = None):
        """Read records into a pandas DataFrame (install the `pandas` extra)."""
        import pandas as pd

        return pd.DataFrame(await self.read(filters))

    def _create_header_row(self) -> List[Dict]:
        """
        Create header row based on schema fields.

        Returns:
            List of cell values for the header row
        """
        return [
            {
                "userEnteredValue": {"stringValue": field.name},
                "userEnteredFormat": {
                    "backgroundColor": {"red": 0.9, "green": 0.9, "blue": 0.9},
                    "textFormat": {"bold": True},
                    "horizontalAlignment": "CENTER",
                },
            }
            for field in self.schema.fields
        ]

    @staticmethod
    def _validate_count(value: Any, name: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValidationError(f"{name} must be a non-negative integer.")
        return value

    def _sort_keys(self, sort: Optional[Union[str, Sequence[str]]]) -> List[Tuple[str, bool]]:
        """Normalize read() sort input to ``[(field, descending), ...]``."""
        if sort is None:
            return []
        if isinstance(sort, str):
            raw_keys = [sort]
        else:
            try:
                raw_keys = list(sort)
            except TypeError as e:
                raise ValidationError(
                    "sort must be a field name or a sequence of field names."
                ) from e
        keys = []
        for item in raw_keys:
            if not isinstance(item, str) or not item:
                raise ValidationError("sort keys must be non-empty field-name strings.")
            descending = item.startswith("-")
            name = item[1:] if descending else item
            if not name:
                raise ValidationError("sort key '-' does not name a field.")
            if name not in self._field_map:
                raise ValidationError(
                    f"Unknown sort field '{name}'. Fields: {', '.join(self._field_map)}."
                )
            keys.append((name, descending))
        return keys

    def _projection(self, fields: Optional[Union[str, Sequence[str]]]) -> Optional[List[str]]:
        """Normalize and validate the optional read() field projection."""
        if fields is None:
            return None
        if isinstance(fields, str):
            projection = [fields]
        else:
            try:
                projection = list(fields)
            except TypeError as e:
                raise ValidationError(
                    "fields must be a field name or a sequence of field names."
                ) from e
        for name in projection:
            if not isinstance(name, str) or name not in self._field_map:
                raise ValidationError(
                    f"Unknown field '{name}' in fields. Fields: {', '.join(self._field_map)}."
                )
        return projection

    @staticmethod
    def _compare_scalar(left: Any, right: Any) -> int:
        try:
            return (left > right) - (left < right)
        except TypeError:
            left_text, right_text = str(left), str(right)
            return (left_text > right_text) - (left_text < right_text)

    def _sort_records(self, records: List[Dict[str, Any]], keys: List[Tuple[str, bool]]) -> None:
        """Stable multi-key sort; None values always sort last, even descending."""

        def compare(left: Dict[str, Any], right: Dict[str, Any]) -> int:
            for name, descending in keys:
                left_value = left.get(name)
                right_value = right.get(name)
                if left_value is None or right_value is None:
                    if left_value is None and right_value is None:
                        continue
                    return 1 if left_value is None else -1
                result = self._compare_scalar(left_value, right_value)
                if result:
                    return -result if descending else result
            return 0

        records.sort(key=cmp_to_key(compare))

    async def read(
        self,
        filters: Optional[Dict[str, Any]] = None,
        *,
        limit: Optional[int] = None,
        offset: int = 0,
        sort: Optional[Union[str, Sequence[str]]] = None,
        fields: Optional[Union[str, Sequence[str]]] = None,
    ) -> List[Dict[str, Any]]:
        """Read records matching the filters, as dicts keyed by field name.

        Filtering happens in Python (every row is fetched). For server-side
        filtering/sorting/aggregation use `query()` or `select()` instead.

        Args:
            filters: optional ``{field: value}`` (equality) or ``{field: {op: value}}``.
                Operators: ``$eq $ne $gt $gte $lt $lte $in $nin $contains $regex``.
                Omit to read every row.
            limit: maximum rows to return; ``0`` returns an empty list.
            offset: rows to skip after filtering and sorting.
            sort: a field name (prefix with ``-`` for descending) or a sequence of
                such keys. None values sort last in either direction.
            fields: optional field name(s) to project in the returned dicts.

        Returns:
            A list of dicts, one per matching row, with values in their schema
            types (encrypted fields are decrypted).

        Raises:
            ValidationError: no sheet is bound, pagination is negative, or sort/fields
                names an unknown field.
            GSABError: on an API failure (NotFoundError, PermissionDeniedError, …).
        """
        if limit is not None:
            self._validate_count(limit, "limit")
        self._validate_count(offset, "offset")
        sort_keys = self._sort_keys(sort)
        projection = self._projection(fields)
        self._require_sheet()
        if limit == 0:
            records = []
        else:
            records = await self._read_indexed(filters)
            for record in records:
                record.pop("_row_index", None)
        if sort_keys:
            self._sort_records(records, sort_keys)
        if offset:
            records = records[offset:]
        if limit is not None:
            records = records[:limit]
        if projection is not None:
            records = [{name: record.get(name) for name in projection} for record in records]
        self.policy.emit({"op": "read", "sheet_id": self.sheet_id, "count": len(records)})
        return records

    async def get(self, key_value: Any, *, key: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Return one row by primary key (or an explicit key field), else None."""
        key = key or self.schema.primary_key
        if not key:
            raise ValidationError(
                "get() needs a key. Declare one with Field(..., primary_key=True), "
                "or pass key='<field>'."
            )
        field = self._field_map.get(key)
        if field is None:
            raise ValidationError(
                f"Unknown key field '{key}'. Fields: {', '.join(self._field_map)}."
            )
        typed = key_value
        if key_value is not None:
            typed = self.schema._convert_value(key_value, field.field_type)
        rows = await self.read({key: typed}, limit=1)
        return rows[0] if rows else None

    async def find_one(self, filters: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Return the first row matching the filters, else None."""
        rows = await self.read(filters, limit=1)
        return rows[0] if rows else None

    async def count(self, filters: Optional[Dict[str, Any]] = None) -> int:
        """Count rows matching the optional filters."""
        rows = await self._read_indexed(filters)
        count = len(rows)
        self.policy.emit({"op": "count", "sheet_id": self.sheet_id, "count": count})
        return count

    def select(self, *fields: str, native_dates: bool = False) -> "QueryBuilder":
        """Start an injection-safe server-side query for the selected fields.

        Chain ``.where()``, ``.order_by()``, ``.limit()``, ``.offset()``, then inspect
        with ``.to_sql()`` or execute with ``await .run()``. With no fields, selects all.
        Pass ``native_dates=True`` when querying native Google Sheets date cells rather
        than GSAB's ISO-text DATE/DATETIME storage.
        """
        from .query import QueryBuilder

        return QueryBuilder(self, fields, native_dates=native_dates)

    def _row_key(self, record: Dict[str, Any], key: Optional[str]) -> Any:
        """Identity for diffing in `watch()`: the key field, else the whole row."""
        if key:
            return record.get(key)
        # No key — fall back to the full row (stringified so it's hashable).
        return tuple(str(record.get(f.name)) for f in self.schema.fields)

    async def watch(
        self,
        *,
        interval: float = 2.0,
        filters: Optional[Dict[str, Any]] = None,
        key: Optional[str] = None,
        emit_initial: bool = True,
    ):
        """Poll the tab and yield change events as rows are added/updated/removed.

        **Experimental — polling, not push.** Google Sheets has no change stream, so
        this re-reads every ``interval`` seconds, diffs against the previous snapshot,
        and yields a dict ``{"added": [...], "updated": [...], "removed": [...]}`` (rows
        keyed on ``key``, defaulting to the schema's primary key; without one, whole-row
        identity is used and duplicate rows collapse). It yields only when something
        changed — plus one initial snapshot (all rows as ``added``) if ``emit_initial``.

        Detects writes from anyone — this library, another connection, or a person
        editing in the Google Sheets UI. Run **one** watcher per sheet and fan its
        events out to many viewers (e.g. over SSE/WebSocket) rather than polling once
        per viewer, to stay well within the rate limit. Updates appear within ~``interval``
        seconds; pick a cadence that fits human-speed edits, not a high-frequency stream.

        Args:
            interval: seconds between polls.
            filters: optional ``read()`` filters to watch a subset.
            key: field to diff on (defaults to the schema's primary key).
            emit_initial: yield the current rows as ``added`` before watching for changes.

        Yields:
            ``{"added": list, "updated": list, "removed": list}`` change sets.
        """
        self._require_sheet()
        key = key or self.schema.primary_key
        previous: Dict[Any, Dict[str, Any]] = {}
        first = True
        while True:
            try:
                rows = await self.read(filters)
            except (GSABConnectionError, QuotaExceededError, APIError) as e:
                # A watcher should survive a dropped connection or a burst of rate limiting;
                # the retry layer has already backed off, so skip this poll and recover.
                logger.warning("watch poll failed transiently; retrying next interval: %s", e)
                await asyncio.sleep(interval)
                continue
            current = {}
            for record in rows:
                row_key = self._row_key(record, key)
                # Rows still being edited often have no key yet. They are incomplete input,
                # not one shared "" identity to diff against.
                if key and row_key in (None, ""):
                    continue
                current[row_key] = record
            if first:
                if emit_initial and current:
                    yield {"added": list(current.values()), "updated": [], "removed": []}
            else:
                added = [r for k, r in current.items() if k not in previous]
                removed = [r for k, r in previous.items() if k not in current]
                updated = [r for k, r in current.items() if k in previous and r != previous[k]]
                if added or updated or removed:
                    yield {"added": added, "updated": updated, "removed": removed}
            previous = current
            first = False
            await asyncio.sleep(interval)

    async def _read_indexed(self, filters: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        """Like :meth:`read`, but each record carries ``_row_index`` (its 0-based sheet
        row) for the update/delete machinery. Internal — public ``read`` strips it."""
        self._require_sheet()
        await self._ensure_connected()
        result = await execute(
            self.connection.service.spreadsheets()
            .values()
            .get(
                spreadsheetId=self.sheet_id,
                range=_quote_tab(self.schema.name),
                valueRenderOption="UNFORMATTED_VALUE",
                dateTimeRenderOption="FORMATTED_STRING",
            ),
            op="read",
        )

        values = result.get("values")
        if not values or len(values) <= 1:  # Missing or header-only
            return []

        headers = values[0]
        records = []
        for row_index, row in enumerate(values[1:], start=1):
            record = {}

            # Pad row with empty strings if necessary
            row_data = row + [""] * (len(headers) - len(row))

            for header, value in zip(headers, row_data):
                header_key = str(header) if header is not None else ""
                field = self._field_map.get(header_key)
                if field:
                    record[header_key] = self._decode_value(field, value)

            # 0-based sheet row index (header is row 0) — used by update/delete.
            record["_row_index"] = row_index

            if filters and not self._matches_filters(record, filters):
                continue

            records.append(record)

        return records

    def _matches_filters(self, record: Dict[str, Any], filters: Dict[str, Any]) -> bool:
        """Check whether a record matches all filters (equality or operator dicts).

        Operators: $eq $ne $gt $gte $lt $lte $in $nin $contains $regex.
        """
        for field, cond in filters.items():
            actual = record.get(field)
            if isinstance(cond, dict):
                if not all(_match_op(actual, op, target) for op, target in cond.items()):
                    return False
            elif actual != cond:
                return False
        return True

    def column(self, field_name: str) -> str:
        """Return the spreadsheet column letter (A, B, …) for a schema field."""
        names = [f.name for f in self.schema.fields]
        if field_name not in names:
            raise ValidationError(f"Unknown field: {field_name}. Fields: {', '.join(names)}.")
        return _col_letter(names.index(field_name))

    async def query(self, sql: str) -> List[Dict[str, Any]]:
        """Run a Google Visualization (gviz) query against this tab, server-side.

        Columns are referenced by letter — use ``column()`` to map a field name.
        Example::

            await db.query("SELECT A, D WHERE D = 'pro' ORDER BY A DESC LIMIT 10")

        Returns a list of dicts keyed by the sheet's header labels. Columns that
        map to a schema field come back in that field's Python type (and decrypted),
        matching ``read()``; aggregates like ``SUM(D)`` stay gviz-native. Filtering,
        sorting and aggregation run on Google's servers, not in Python.
        """
        self._require_sheet()
        await self._ensure_connected()
        from .query import run_gviz_query

        session = None
        authorized_session = getattr(self.connection, "authorized_session", None)
        if callable(authorized_session):
            session = authorized_session()
        rows = await run_gviz_query(
            self.connection.credentials, self.sheet_id, sql, sheet=self.schema.name, session=session
        )
        for row in rows:
            for key, value in row.items():
                field = self._field_map.get(key)
                if field is not None and value is not None:
                    if (
                        field.field_type == FieldType.INTEGER
                        and isinstance(value, float)
                        and value.is_integer()
                    ):
                        value = int(value)
                    row[key] = self._decode_value(field, value)
        self.policy.emit({"op": "query", "sheet_id": self.sheet_id, "count": len(rows)})
        return rows

    async def _tab_id(self, *, refresh: bool = False) -> int:
        """Return this tab's numeric ``sheetId`` (not the spreadsheet id), cached per binding."""
        cache_key = (self.sheet_id, self.schema.name)
        if not refresh and cache_key in self._tab_id_cache:
            return self._tab_id_cache[cache_key]
        await self._ensure_connected()
        meta = await execute(
            self.connection.service.spreadsheets().get(
                spreadsheetId=self.sheet_id, fields="sheets.properties(sheetId,title)"
            ),
            op="metadata",
        )
        for sheet in meta["sheets"]:
            if sheet["properties"]["title"] == self.schema.name:
                tab_id = sheet["properties"]["sheetId"]
                self._tab_id_cache[cache_key] = tab_id
                return tab_id
        self._tab_id_cache.pop(cache_key, None)
        raise NotFoundError(f"Tab '{self.schema.name}' not found in spreadsheet {self.sheet_id}.")

    def _update_field_cells(self, row_index: int, changes: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Build one ``values().batchUpdate`` data item per *changed* field of a row.

        Targeted per-cell writes — not the whole row — so two clients editing different
        fields of the same row don't clobber each other (only a true same-cell edit is
        last-write-wins; Sheets has no conditional write). Only fields present in
        ``changes`` are written; ``row_index`` is 0-based (header = 0). A1 ranges need no
        numeric tab id, so this write path avoids a metadata round-trip entirely.
        """
        data: List[Dict[str, Any]] = []
        row_number = row_index + 1
        for col_index, field in enumerate(self.schema.fields):
            if field.name not in changes:
                continue
            value = self._cell(field, changes[field.name])
            data.append(
                {
                    "range": f"{_quote_tab(self.schema.name)}!{_col_letter(col_index)}{row_number}",
                    "values": [[value]],
                }
            )
        return data

    async def update(self, filters: Dict[str, Any], updates: Dict[str, Any]) -> int:
        """Update records matching the filters. Returns the number of rows updated."""
        if not filters:
            raise ValidationError(
                "update() requires a non-empty filters dict; refusing to update every row."
            )
        self._require_sheet()
        self.policy.ensure_writable("update")
        self._ensure_known_fields(filters, "update filters")
        self._ensure_known_fields(updates, "update")
        self._validate_supplied_fields(updates, reject_required_empty=True)
        all_records = await self._read_indexed()
        matching_records = [r for r in all_records if self._matches_filters(r, filters)]
        if not matching_records:
            logger.info("No rows found matching the filters")
            return 0
        self._check_update_unique(updates, matching_records, all_records)

        # Write only the changed cells (not the whole row), so concurrent edits to different
        # fields of the same row don't clobber each other.
        data: List[Dict[str, Any]] = []
        for record in matching_records:
            data.extend(self._update_field_cells(record["_row_index"], updates))
        if data:
            await execute(
                self.connection.service.spreadsheets()
                .values()
                .batchUpdate(
                    spreadsheetId=self.sheet_id,
                    body={"valueInputOption": "RAW", "data": data},
                ),
                op="update",
            )
        self.policy.emit(
            {"op": "update", "sheet_id": self.sheet_id, "count": len(matching_records)}
        )
        return len(matching_records)

    async def upsert(self, data: Dict[str, Any], *, key: Optional[str] = None) -> str:
        """Insert ``data``, or update the existing row with the same key.

        The key defaults to the schema's `primary_key`; pass ``key="field"`` to match
        on another field instead. On a match the row is updated (fields you omit keep
        their current value); otherwise the record is inserted.

        Args:
            data: the record to insert or merge in; must include the key field.
            key: field to match on (defaults to the schema's primary key).

        Returns:
            ``"inserted"`` or ``"updated"``.

        Raises:
            ValidationError: no key is available, or ``data`` omits the key value.

        Note:
            This is a read-check-write — Google Sheets has no conditional write — so two
            concurrent upserts of the same new key can both insert (duplicate). Updates write
            only the fields you supply (one cell each), so concurrent edits to different fields
            of the same row are safe; only a same-cell edit is last-write-wins.
        """
        result = await self.bulk_upsert([data], key=key)
        return "updated" if result["updated"] else "inserted"

    async def bulk_upsert(
        self, records: List[Dict[str, Any]], *, key: Optional[str] = None
    ) -> Dict[str, int]:
        """Insert-or-update many records keyed on ``key`` (default: the primary key).

        Reads the tab once, then appends the new rows and updates the matching ones —
        at most one append plus one batched update. Within ``records``, the last entry
        for a given key wins. Returns ``{"inserted": n, "updated": m}`` (row counts).
        See `upsert()` for the race-window caveat.
        """
        self._require_sheet()
        self.policy.ensure_writable("upsert")
        key = key or self.schema.primary_key
        if not key:
            raise ValidationError(
                "upsert needs a key. Declare one with Field(..., primary_key=True), "
                "or pass key='<field>' to match on a specific field."
            )
        if key not in self._field_map:
            raise ValidationError(
                f"Unknown key field '{key}'. Fields: {', '.join(self._field_map)}."
            )

        field = self._field_map[key]
        # Last-write-wins within the batch; key the dict by the typed key value.
        deduped: Dict[Any, Dict[str, Any]] = {}
        for record in records:
            self._ensure_known_fields(record, "upsert")
            value = record.get(key)
            if value in (None, ""):
                raise ValidationError(f"upsert requires a value for key field '{key}'.")
            deduped[self.schema._convert_value(value, field.field_type)] = record
        if not deduped:
            return {"inserted": 0, "updated": 0}

        await self._ensure_connected()
        existing = await self._read_indexed()
        # Key value -> the existing records (a list, in case legacy data has duplicates).
        by_key: Dict[Any, List[Dict[str, Any]]] = {}
        for record in existing:
            by_key.setdefault(record.get(key), []).append(record)

        to_append: List[List[Any]] = []
        update_data: List[Dict[str, Any]] = []
        updated_rows = 0
        resolved_deduped: Dict[Any, Dict[str, Any]] = {}
        for key_value, record in deduped.items():
            matches = by_key.get(key_value)
            if matches:
                self._validate_supplied_fields(record, reject_required_empty=True)
                resolved_deduped[key_value] = record
                for existing_row in matches:
                    # Only the supplied fields are written (targeted cells); omitted fields
                    # keep their current value and aren't touched.
                    update_data.extend(self._update_field_cells(existing_row["_row_index"], record))
                    updated_rows += 1
            else:
                materialized = self.schema.apply_defaults(record)
                resolved_deduped[key_value] = materialized
                to_append.append(self._encode_row(materialized))

        self._check_upsert_unique(resolved_deduped, by_key, key)
        if update_data:
            await execute(
                self.connection.service.spreadsheets()
                .values()
                .batchUpdate(
                    spreadsheetId=self.sheet_id,
                    body={"valueInputOption": "RAW", "data": update_data},
                ),
                op="upsert",
            )
        if to_append:
            await self._append_rows(to_append)
        logger.info("Upserted: %d inserted, %d updated", len(to_append), updated_rows)
        self.policy.emit(
            {
                "op": "upsert",
                "sheet_id": self.sheet_id,
                "inserted": len(to_append),
                "updated": updated_rows,
            }
        )
        return {"inserted": len(to_append), "updated": updated_rows}

    async def delete(self, filters: Dict[str, Any], *, confirm: bool = False) -> int:
        """Delete rows matching the filters. Returns the number of rows deleted.

        Uses each record's true sheet row index (captured during ``read``), so
        duplicate rows are deleted correctly. Rows are removed bottom-up in one
        batch call so earlier indices stay valid. If the policy sets
        ``confirm_destructive``, pass ``confirm=True`` to proceed.
        """
        if not filters:
            raise ValidationError(
                "delete() requires a non-empty filters dict; refusing to delete every row."
            )
        self._require_sheet()
        self.policy.ensure_writable("delete")
        self.policy.ensure_destructive_ok("delete", confirm)
        self._ensure_known_fields(filters, "delete filters")
        rows = await self._read_indexed(filters)
        if not rows:
            return 0

        # Always resolve the live tab id before destructive row deletion so a tab
        # renamed/replaced in Google Sheets never deletes rows from the wrong tab.
        sheet_id = await self._tab_id(refresh=True)
        # Highest index first so deleting a row never shifts the ones still to delete.
        indices = sorted({record["_row_index"] for record in rows}, reverse=True)
        requests = [
            {
                "deleteDimension": {
                    "range": {
                        "sheetId": sheet_id,
                        "dimension": "ROWS",
                        "startIndex": i,
                        "endIndex": i + 1,
                    }
                }
            }
            for i in indices
        ]
        await execute(
            self.connection.service.spreadsheets().batchUpdate(
                spreadsheetId=self.sheet_id, body={"requests": requests}
            ),
            op="delete",
            idempotent=False,
        )
        self.policy.emit({"op": "delete", "sheet_id": self.sheet_id, "count": len(indices)})
        return len(indices)

    async def _grid_extent(self) -> tuple:
        """Return ``(sheetId, row_count)`` where row_count includes the header row."""
        sheet_id = await self._tab_id()
        result = await execute(
            self.connection.service.spreadsheets()
            .values()
            .get(spreadsheetId=self.sheet_id, range=_quote_tab(self.schema.name)),
            op="extent",
        )
        # Reading the whole tab (not A:A) counts rows whose key column is blank but which
        # have data in another column, so charts don't silently truncate their source range.
        return sheet_id, len(result.get("values", []))

    async def chart(
        self,
        *,
        x: str,
        y: Union[str, List[str]],
        kind: str = "COLUMN",
        title: str = "",
        anchor_col: Optional[int] = None,
    ) -> int:
        """Embed a native chart in the spreadsheet (no extra dependencies).

        Plots one or more ``y`` fields against the ``x`` field using Google's own
        charting. For Python-side plots, use ``to_dataframe()`` with matplotlib or
        Plotly instead.

        Args:
            x: field name for the domain (category / x-axis).
            y: field name, or list of field names, to plot as series.
            kind: COLUMN, BAR, LINE, AREA, SCATTER, COMBO, STEPPED_AREA or PIE.
            title: chart title (defaults to the tab name).
            anchor_col: column index to drop the chart at (defaults to just right
                of the data).

        Returns:
            The new chart's id.
        """
        self._require_sheet()
        self.policy.ensure_writable("chart")
        kind = kind.upper()
        if kind not in _CHART_TYPES:
            raise ValidationError(
                f"Unknown chart kind '{kind}'. Use one of: {', '.join(sorted(_CHART_TYPES))}."
            )
        y_fields = [y] if isinstance(y, str) else list(y)
        if not y_fields:
            raise ValidationError("chart() needs at least one y field to plot.")
        for name in [x, *y_fields]:
            if name not in self._field_map:
                raise ValidationError(
                    f"Unknown field '{name}'. Fields: {', '.join(self._field_map)}."
                )

        await self._ensure_connected()
        sheet_id, rows = await self._grid_extent()
        if rows <= 1:
            raise ValidationError("No data rows to chart — insert records first.")

        index = {field.name: i for i, field in enumerate(self.schema.fields)}

        def _source(col: int) -> Dict[str, Any]:
            return {
                "sources": [
                    {
                        "sheetId": sheet_id,
                        "startRowIndex": 0,
                        "endRowIndex": rows,
                        "startColumnIndex": col,
                        "endColumnIndex": col + 1,
                    }
                ]
            }

        if kind == "PIE":
            spec = {
                "title": title or self.schema.name,
                "pieChart": {
                    "legendPosition": "RIGHT_LEGEND",
                    "domain": {"sourceRange": _source(index[x])},
                    "series": {"sourceRange": _source(index[y_fields[0]])},
                },
            }
        else:
            spec = {
                "title": title or self.schema.name,
                "basicChart": {
                    "chartType": kind,
                    "legendPosition": "BOTTOM_LEGEND",
                    "headerCount": 1,
                    "domains": [{"domain": {"sourceRange": _source(index[x])}}],
                    "series": [
                        {"series": {"sourceRange": _source(index[name])}, "targetAxis": "LEFT_AXIS"}
                        for name in y_fields
                    ],
                },
            }

        anchor = anchor_col if anchor_col is not None else len(self.schema.fields) + 1
        request = {
            "addChart": {
                "chart": {
                    "spec": spec,
                    "position": {
                        "overlayPosition": {
                            "anchorCell": {
                                "sheetId": sheet_id,
                                "rowIndex": 0,
                                "columnIndex": anchor,
                            }
                        }
                    },
                }
            }
        }
        result = await execute(
            self.connection.service.spreadsheets().batchUpdate(
                spreadsheetId=self.sheet_id, body={"requests": [request]}
            ),
            op="chart",
            idempotent=False,
        )
        chart_id = result["replies"][0]["addChart"]["chart"]["chartId"]
        logger.info("Added %s chart %s", kind, chart_id)
        self.policy.emit(
            {"op": "chart", "sheet_id": self.sheet_id, "chart_id": chart_id, "kind": kind}
        )
        return chart_id

    async def rename_sheet(self, new_title: str) -> None:
        """Rename the spreadsheet."""
        self._require_sheet()
        self.policy.ensure_writable("rename_sheet")
        await self._ensure_connected()
        request = {
            "updateSpreadsheetProperties": {
                "properties": {"title": new_title},
                "fields": "title",
            }
        }
        await execute(
            self.connection.service.spreadsheets().batchUpdate(
                spreadsheetId=self.sheet_id, body={"requests": [request]}
            ),
            op="rename",
        )
        logger.info("Renamed sheet to: %s", new_title)
        self.policy.emit({"op": "rename_sheet", "sheet_id": self.sheet_id, "title": new_title})

    def _drive(self):
        """Return the cached Drive v3 client for ownership-level ops on sheets GSAB created."""
        with self._drive_lock:
            if self._drive_service is None:
                self._drive_service = build("drive", "v3", credentials=self.connection.credentials)
            return self._drive_service

    async def _drive_async(self):
        """Build/reuse the Drive client without blocking the event loop."""
        return await asyncio.to_thread(self._drive)

    @property
    def csv_url(self) -> str:
        """CSV-export URL for this tab when its numeric id is already known.

        A property cannot perform the metadata lookup needed to discover the tab id, so
        this includes ``gid`` only when the id is cached (after create_tab, from_sheet,
        a delete/chart operation, or get_csv_url). Use ``await get_csv_url()`` to always
        resolve the exact tab first. Anyone can fetch the URL once you call ``share()``.
        """
        self._require_sheet()
        url = f"https://docs.google.com/spreadsheets/d/{self.sheet_id}/export?format=csv"
        tab_id = self._tab_id_cache.get((self.sheet_id, self.schema.name))
        if tab_id is not None:
            url += f"&gid={tab_id}"
        return url

    async def get_csv_url(self) -> str:
        """Resolve this tab's numeric id and return its exact CSV-export URL."""
        self._require_sheet()
        await self._tab_id()
        return self.csv_url

    async def share(self, *, role: Optional[str] = None) -> str:
        """Make this spreadsheet accessible to anyone with the link; return its URL.

        Adds an "anyone with the link" permission via Drive. This works on the
        default ``drive.file`` scope — GSAB owns the sheets it creates, so no broader
        or sensitive scope is needed. Idempotent; revoke with ``unshare()``.

        Args:
            role: the access level for "anyone with the link" — ``"reader"`` (view-only),
                ``"commenter"``, or ``"writer"`` (anyone with the link can EDIT — use with
                care). The Sheets UI term "editor" is accepted as an alias for ``"writer"``.
                Defaults to the policy's ``default_share_role`` ("reader"); the policy's
                ``max_share_role`` caps how high it may go.

        Returns:
            The shareable spreadsheet URL.
        """
        self._require_sheet()
        self.policy.ensure_writable("share")
        role = self.policy.resolve_share_role(role)
        await self._ensure_connected()
        drive = await self._drive_async()
        await execute(
            drive.permissions().create(
                fileId=self.sheet_id, body={"type": "anyone", "role": role}, fields="id"
            ),
            op="share",
        )
        meta = await execute(
            drive.files().get(fileId=self.sheet_id, fields="webViewLink"), op="share"
        )
        url = meta.get("webViewLink", f"https://docs.google.com/spreadsheets/d/{self.sheet_id}")
        logger.info("Shared spreadsheet publicly (%s): %s", role, url)
        self.policy.emit({"op": "share", "sheet_id": self.sheet_id, "role": role, "url": url})
        return url

    async def unshare(self) -> None:
        """Revoke the public "anyone with the link" access added by ``share()``."""
        self._require_sheet()
        self.policy.ensure_writable("unshare")
        await self._ensure_connected()
        try:
            await execute(
                (await self._drive_async())
                .permissions()
                .delete(fileId=self.sheet_id, permissionId="anyoneWithLink"),
                op="unshare",
            )
            logger.info("Revoked public access: %s", self.sheet_id)
        except NotFoundError:
            pass  # already not shared — nothing to revoke
        self.policy.emit({"op": "unshare", "sheet_id": self.sheet_id})

    async def delete_sheet(self, confirm: bool = False) -> None:
        """Delete the entire spreadsheet via the Drive API (falls back to clearing rows)."""
        self._require_sheet()
        self.policy.ensure_writable("delete_sheet")
        self.policy.ensure_destructive_ok("delete_sheet", confirm)
        await self._ensure_connected()
        sheet_id = self.sheet_id
        drive_service = await self._drive_async()
        try:
            await execute(
                drive_service.files().delete(fileId=sheet_id, supportsAllDrives=True),
                op="delete_sheet",
            )
            logger.info("Deleted spreadsheet: %s", sheet_id)
            self.sheet_id = None
            self.policy.emit({"op": "delete_sheet", "sheet_id": sheet_id})
            return
        except Exception as drive_error:
            text = str(drive_error)
            if "accessNotConfigured" not in text and "has not been used" not in text:
                raise
            logger.warning("Drive API unavailable; clearing sheet contents instead.")

        # Fallback: clear all data rows when the Drive API isn't enabled.
        await execute(
            self.connection.service.spreadsheets()
            .values()
            .clear(
                spreadsheetId=sheet_id,
                range=(
                    f"{_quote_tab(self.schema.name)}!A2:"
                    f"{_col_letter(max(0, len(self.schema.fields) - 1))}"
                ),
            ),
            op="clear",
        )
        logger.info("Cleared sheet contents: %s", sheet_id)
        self.sheet_id = None
        self.policy.emit({"op": "delete_sheet", "sheet_id": sheet_id, "fallback": "clear"})
