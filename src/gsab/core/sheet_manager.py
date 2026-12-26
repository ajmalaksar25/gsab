import asyncio
import contextlib
import inspect
import logging
import os
import threading
from collections.abc import Iterable, Sequence
from types import TracebackType
from typing import TYPE_CHECKING, Any

from googleapiclient.discovery import build

from ..exceptions.custom_exceptions import (
    APIError,
    EncryptionError,
    NotFoundError,
    QuotaExceededError,
    ValidationError,
)
from ..exceptions.custom_exceptions import ConnectionError as GSABConnectionError
from ..utils.encryption import Encryptor
from ..utils.errors import execute
from ._charts import _BASIC_CHARTS as _BASIC_CHARTS
from ._charts import _CHART_TYPES as _CHART_TYPES
from ._charts import add_chart_request, chart_spec, validate_chart_args
from ._rows import _OPERATORS as _OPERATORS
from ._rows import (
    PlannedWrite,
    _col_letter,
    _quote_tab,
    decode_cell,
    decode_grid_records,
    encode_cell,
    filter_fields,
    has_condition,
    infer_header_names,
    locate_columns,
    matches_filters,
    materialize_unique_defaults,
    normalize_projection,
    normalize_sort_keys,
    select_tab_properties,
    sort_records,
    typed_filters,
    update_field_cells,
    validate_count,
    validate_final_uniqueness,
)
from ._rows import _match_op as _match_op
from .connection import SheetConnection
from .policy import AccessPolicy
from .schema import Field, FieldType, Schema, _parse_gviz_date

if TYPE_CHECKING:
    from .query import QueryBuilder

logger = logging.getLogger(__name__)

_READ_OPTIONS = {
    "valueRenderOption": "UNFORMATTED_VALUE",
    "dateTimeRenderOption": "FORMATTED_STRING",
}


class SheetManager:
    """Async CRUD over one Google Sheet tab, driven by a `Schema`."""

    def __init__(
        self,
        connection: SheetConnection,
        schema: Schema,
        encryption_key: str | None = None,
        *,
        policy: AccessPolicy | None = None,
        sheet_id: str | None = None,
    ):
        self.connection = connection
        self.schema = schema
        self._sheet_id = None
        self._tab_id_cache: dict[tuple[str, str], int] = {}
        self._headers: list[Any] = []  # row 1 as last read; empty until then
        self._drive_service = None
        self._drive_lock = threading.Lock()
        self.policy = policy or AccessPolicy()
        self._created_ids: set[str] = set()
        self.sheet_id = sheet_id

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
    def _field_map(self) -> dict[str, Field]:
        return self.schema._field_map

    @property
    def sheet_id(self) -> str | None:
        """The bound spreadsheet id."""
        return self._sheet_id

    @sheet_id.setter
    def sheet_id(self, value: str | None) -> None:
        # Tab ids and headers belong to one spreadsheet. Changing the binding must never
        # reuse metadata fetched for the previous one.
        if value != self._sheet_id:
            self._tab_id_cache.clear()
            self._headers = []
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

    def _spreadsheets(self):
        return self.connection.service.spreadsheets()

    def _values(self):
        return self._spreadsheets().values()

    async def _batch_update(self, requests, *, op: str, idempotent: bool = True):
        return await execute(
            self._spreadsheets().batchUpdate(
                spreadsheetId=self.sheet_id, body={"requests": requests}
            ),
            op=op,
            idempotent=idempotent,
        )

    async def _batch_values(self, data, *, op: str):
        return await execute(
            self._values().batchUpdate(
                spreadsheetId=self.sheet_id,
                body={"valueInputOption": "RAW", "data": data},
            ),
            op=op,
        )

    async def _read_values(self, cells: str = "", *, op: str = "read") -> list[list[Any]]:
        """Read the tab (or ``cells`` of it, from row 1) and note where each header is."""
        result = await execute(
            self._values().get(
                spreadsheetId=self.sheet_id,
                range=_quote_tab(self.schema.name) + cells,
                **_READ_OPTIONS,
            ),
            op=op,
        )
        values = result.get("values") or []
        self._headers = [str(header) for header in values[0]] if values else []
        if self._headers:
            # Columns with data but no header still count towards the tab's right end.
            width = max(len(row) for row in values)
            self._headers += [None] * (width - len(self._headers))
        return values

    def _columns(self) -> dict[str, int]:
        return locate_columns(self._field_map, self._headers)

    async def _refresh_headers(self) -> None:
        self._require_sheet()
        await self._ensure_connected()
        await self._read_values("!1:1")

    async def _write_columns(self) -> dict[str, int]:
        """Return each field's live column, first adding the headers the tab lacks."""
        if self._headers and not self._field_map.keys() <= set(self._headers):
            await self._read_values()
        headers = self._headers  # other tasks may re-read it while this one awaits
        missing = [name for name in self._field_map if name not in headers]
        if missing:
            await self._ensure_width(len(headers) + len(missing))
            await self._write_header(missing, after=headers)
        return locate_columns(self._field_map, headers + missing)

    async def _ensure_width(self, width: int) -> None:
        meta = await execute(
            self._spreadsheets().get(
                spreadsheetId=self.sheet_id,
                fields="sheets.properties(sheetId,title,gridProperties.columnCount)",
            ),
            op="metadata",
        )
        tab = select_tab_properties(meta["sheets"], self.schema.name, self.sheet_id)
        extra = width - tab.get("gridProperties", {}).get("columnCount", width)
        if extra > 0:
            grow = {"sheetId": tab["sheetId"], "dimension": "COLUMNS", "length": extra}
            await self._batch_update([{"appendDimension": grow}], op="add_columns")

    async def _write_header(self, names: list[str], after: Sequence[Any] = ()) -> None:
        """Write ``names`` into row 1, to the right of the ``after`` headers."""
        first = len(after)
        cells = f"{_col_letter(first)}1:{_col_letter(first + len(names) - 1)}1"
        await execute(
            self._values().update(
                spreadsheetId=self.sheet_id,
                range=f"{_quote_tab(self.schema.name)}!{cells}",
                valueInputOption="RAW",
                body={"values": [names]},
            ),
            op="write_header",
        )
        self._headers = [*after, *names]

    async def __aenter__(self) -> "SheetManager":
        """Connect the underlying connection and return this manager."""
        await self._ensure_connected()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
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
            with contextlib.suppress(AttributeError):
                self.connection._authorized_session = None
        return False

    async def create_sheet(self, title: str) -> str:
        """Create a new sheet with the defined schema."""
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
            self._spreadsheets().create(body=spreadsheet),
            op="create_sheet",
            idempotent=False,
        )
        self.sheet_id = result["spreadsheetId"]
        self._created_ids.add(self.sheet_id)
        self._headers = list(self._field_map)
        sheets = result.get("sheets") or []
        if sheets:
            created_tab_id = sheets[0].get("properties", {}).get("sheetId")
            if created_tab_id is not None:
                self._tab_id_cache[(self.sheet_id, self.schema.name)] = created_tab_id
        logger.info("Created new sheet with ID: %s", self.sheet_id)
        self.policy.emit({"op": "create_sheet", "sheet_id": self.sheet_id, "title": title})
        return self.sheet_id

    async def create_tab(self) -> int:
        """Create this schema's tab inside the already-bound spreadsheet."""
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
        result = await self._batch_update([request], op="create_tab", idempotent=False)
        properties = (result.get("replies") or [{}])[0].get("addSheet", {}).get("properties", {})
        tab_id = properties.get("sheetId")

        await self._write_header(list(self._field_map))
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
        await self._read_values("!1:1", op="ensure_tab")
        if not self._headers:
            await self._write_header(list(self._field_map))
        return tab_id

    @classmethod
    async def from_sheet(
        cls,
        connection: SheetConnection,
        sheet_id: str,
        *,
        tab: str | int | None = None,
        policy: AccessPolicy | None = None,
        encryption_key: str | None = None,
    ) -> "SheetManager":
        """Attach to an existing spreadsheet tab, inferring text fields from its header."""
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
        properties = select_tab_properties(sheets, tab, sheet_id)
        tab_title = properties.get("title")
        if not tab_title:
            raise NotFoundError(f"Spreadsheet {sheet_id} has no readable tab title.")

        result = await execute(
            connection.service.spreadsheets()
            .values()
            .get(spreadsheetId=sheet_id, range=f"{_quote_tab(tab_title)}!1:1", **_READ_OPTIONS),
            op="from_sheet",
        )
        headers = (result.get("values") or [[]])[0]
        names = infer_header_names(headers, tab_title, sheet_id)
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
        """Typed cell value for one field — encrypts flagged fields, keeps native types."""
        return encode_cell(self.schema, self.encryptor, field, value)

    def _encode_row(self, data: dict[str, Any]) -> list[Any]:
        """Validate one record and return its typed cell values."""
        errors = self.schema.validate(data)
        if errors:
            raise ValidationError(f"Validation errors: {', '.join(errors)}")
        return [self._cell(field, data.get(field.name)) for field in self.schema.fields]

    def _ensure_known_fields(self, values: Iterable[str], action: str) -> None:
        unknown = sorted(set(values) - set(self._field_map))
        if unknown:
            raise ValidationError(
                f"Unknown field(s) in {action}: {', '.join(unknown)}. "
                f"Fields: {', '.join(self._field_map)}."
            )

    def _validate_supplied_fields(
        self, values: dict[str, Any], *, reject_required_empty: bool = False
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

    def _check_final_unique(
        self,
        writes: list[PlannedWrite],
        all_records: list[dict[str, Any]],
        *,
        exclude_fields: set[str] | None = None,
    ) -> None:
        validate_final_uniqueness(self.schema, all_records, writes, exclude_fields=exclude_fields)

    def _decode_value(self, field, value: Any) -> Any:
        """Decrypt (if flagged) and convert a raw cell to the field's Python type."""
        return decode_cell(self.schema, self.encryptor, field, value)

    async def insert(self, data: dict[str, Any]) -> dict[str, Any]:
        """Insert a single record. Returns the stored row, as read() would give it."""
        return (await self.bulk_insert([data], returning=True))[0]

    async def bulk_insert(
        self, records: list[dict[str, Any]], *, returning: bool = False
    ) -> int | list[dict[str, Any]]:
        """Insert many records in a single append call.

        Returns the number inserted, or with ``returning=True`` the stored rows in input
        order, as read() would give them.
        """
        self._require_sheet()
        self.policy.ensure_writable("insert")
        await self._ensure_connected()
        materialized = [self.schema.apply_defaults(r) for r in records]
        rows = [self._encode_row(r) for r in materialized]
        if not rows:
            return [] if returning else 0
        await self._check_unique(materialized)
        if not self.schema.unique_fields:
            await self._refresh_headers()
        columns = await self._append_rows(rows)
        logger.info("Inserted %d row(s)", len(rows))
        self.policy.emit({"op": "insert", "sheet_id": self.sheet_id, "count": len(rows)})
        if not returning:
            return len(rows)
        return [self._stored_record(row, columns) for row in rows]

    def _stored_record(self, row: list[Any], columns: dict[str, int]) -> dict[str, Any]:
        """Decode written cells (schema field order) into a record in the sheet's column order."""
        cells = dict(zip(self._field_map, row, strict=True))
        return {
            name: self._decode_value(self._field_map[name], cells[name])
            for name in sorted(columns, key=columns.get)
        }

    async def _append_rows(self, rows: list[list[Any]]) -> dict[str, int]:
        """Append encoded rows (schema field order), each cell under its live header."""
        located = await self._write_columns()
        columns = list(located.values())
        lines = []
        for row in rows:
            line: list[Any] = [None] * (max(columns) + 1)  # None leaves other columns untouched
            for column, value in zip(columns, row, strict=True):
                line[column] = value
            lines.append(line)
        await execute(
            self._values().append(
                spreadsheetId=self.sheet_id,
                range=f"{_quote_tab(self.schema.name)}!A:A",
                valueInputOption="RAW",
                body={"values": lines},
            ),
            op="insert",
            idempotent=False,
        )
        return located

    async def _check_unique(self, records: list[dict[str, Any]]) -> None:
        """Reject a batch that would duplicate any `unique`/`primary_key` field."""
        existing = await self._read_indexed() if self.schema.unique_fields else []
        writes = [PlannedWrite(record, insert=True, context="insert") for record in records]
        self._check_final_unique(writes, existing)

    async def from_dataframe(self, df) -> int:
        """Insert every row of a pandas DataFrame in bulk. Returns the number inserted."""
        # astype(object) keeps pandas from turning None back into NaN/NaT; blanks become
        # empty cells.
        return await self.bulk_insert(df.astype(object).where(df.notna(), None).to_dict("records"))

    async def to_dataframe(self, filters: dict[str, Any] | None = None):
        """Read records into a pandas DataFrame (install the `pandas` extra)."""
        import pandas as pd

        return pd.DataFrame(await self.read(filters))

    def _create_header_row(self) -> list[dict]:
        """Create header row based on schema fields."""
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
        return validate_count(value, name)

    def _sort_keys(self, sort: str | Sequence[str] | None) -> list[tuple[str, bool]]:
        """Normalize read() sort input to ``[(field, descending), ...]``."""
        return normalize_sort_keys(sort, self._field_map)

    def _projection(self, fields: str | Sequence[str] | None) -> list[str] | None:
        """Normalize and validate the optional read() field projection."""
        return normalize_projection(fields, self._field_map)

    @staticmethod
    def _compare_scalar(left: Any, right: Any) -> int:
        from ._rows import compare_scalar

        return compare_scalar(left, right)

    def _sort_records(self, records: list[dict[str, Any]], keys: list[tuple[str, bool]]) -> None:
        """Stable multi-key sort; None values always sort last, even descending."""
        sort_records(records, keys)

    async def read(
        self,
        filters: dict[str, Any] | None = None,
        *,
        limit: int | None = None,
        offset: int = 0,
        sort: str | Sequence[str] | None = None,
        fields: str | Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Read records matching the filters, as dicts keyed by field name.

        Filters are ANDed: ``{"field": value}`` or ``{"field": {"$gt": value}}``. ``"$or"``
        takes a list of filters, at least one of which must match (an empty list matches
        nothing). update(), delete() and count() take the same filters.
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

    async def get(self, key_value: Any, *, key: str | None = None) -> dict[str, Any] | None:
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

    async def find_one(self, filters: dict[str, Any]) -> dict[str, Any] | None:
        """Return the first row matching the filters, else None."""
        rows = await self.read(filters, limit=1)
        return rows[0] if rows else None

    async def count(self, filters: dict[str, Any] | None = None) -> int:
        """Count rows matching the optional filters."""
        rows = await self._read_indexed(filters)
        count = len(rows)
        self.policy.emit({"op": "count", "sheet_id": self.sheet_id, "count": count})
        return count

    def select(self, *fields: str, native_dates: bool = False) -> "QueryBuilder":
        """Start an injection-safe server-side query for the selected fields."""
        from .query import QueryBuilder

        return QueryBuilder(self, fields, native_dates=native_dates)

    def _row_key(self, record: dict[str, Any], key: str | None) -> Any:
        """Identity for diffing in `watch()`: the key field, else the whole row."""
        if key:
            return record.get(key)
        # No key — fall back to the full row (stringified so it's hashable).
        return tuple(str(record.get(f.name)) for f in self.schema.fields)

    async def watch(
        self,
        *,
        interval: float = 2.0,
        filters: dict[str, Any] | None = None,
        key: str | None = None,
        emit_initial: bool = True,
    ):
        """Poll the tab and yield change events as rows are added/updated/removed."""
        self._require_sheet()
        key = key or self.schema.primary_key
        previous: dict[Any, dict[str, Any]] = {}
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

    async def _read_indexed(self, filters: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Read rows with their 0-based sheet row index for update/delete machinery."""
        self._require_sheet()
        await self._ensure_connected()
        return decode_grid_records(
            await self._read_values(),
            self._field_map,
            self._decode_value,
            typed_filters(self.schema, filters),
        )

    def column(self, field_name: str) -> str:
        """Return the spreadsheet column letter (A, B, …) for a schema field.

        Follows the live header once this manager has read the tab; schema order until then.
        """
        columns = self._columns()
        if field_name not in columns:
            raise ValidationError(f"Unknown field: {field_name}. Fields: {', '.join(columns)}.")
        return _col_letter(columns[field_name])

    async def query(self, sql: str) -> list[dict[str, Any]]:
        """Run a Google Visualization (gviz) query against this tab, server-side."""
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
                    elif field.field_type == FieldType.STRING and isinstance(value, str):
                        # A real date cell in a text column arrives as Date(2026,0,15).
                        parsed = _parse_gviz_date(value)
                        value = parsed.isoformat() if parsed else value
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
            self._spreadsheets().get(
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

    async def _write_changes(self, changes: list[tuple[int, dict[str, Any]]], *, op: str) -> None:
        """Write only the changed cells, so concurrent edits to other fields aren't clobbered."""
        columns = await self._write_columns()
        data: list[dict[str, Any]] = []
        for row_index, values in changes:
            data.extend(update_field_cells(self.schema, columns, row_index, values, self._cell))
        if data:
            await self._batch_values(data, op=op)

    def _require_condition(self, filters: dict[str, Any] | None, op: str) -> None:
        if not filters or not has_condition(filters):
            raise ValidationError(
                f"{op}() needs a filter with a condition; this one would {op} every row. "
                f"Leave out blank conditions, or call {op}_all() to {op} every row on purpose."
            )

    async def update(self, filters: dict[str, Any], updates: dict[str, Any]) -> int:
        """Update records matching the filters. Returns the number of rows updated."""
        self._require_condition(filters, "update")
        return await self._update(filters, updates)

    async def update_all(self, updates: dict[str, Any]) -> int:
        """Update every row. Returns the number of rows updated."""
        return await self._update({}, updates)

    async def _update(self, filters: dict[str, Any], updates: dict[str, Any]) -> int:
        self._require_sheet()
        self.policy.ensure_writable("update")
        self._ensure_known_fields(filter_fields(filters), "update filters")
        self._ensure_known_fields(updates, "update")
        self._validate_supplied_fields(updates, reject_required_empty=True)
        all_records = await self._read_indexed()
        typed = typed_filters(self.schema, filters)
        matching_records = [r for r in all_records if matches_filters(r, typed)]
        if not matching_records:
            logger.info("No rows found matching the filters")
            return 0
        planned_updates = materialize_unique_defaults(self.schema, updates)
        targets = tuple(record["_row_index"] for record in matching_records)
        self._check_final_unique(
            [PlannedWrite(planned_updates, targets, context="update")], all_records
        )

        await self._write_changes([(index, planned_updates) for index in targets], op="update")
        self.policy.emit(
            {"op": "update", "sheet_id": self.sheet_id, "count": len(matching_records)}
        )
        return len(matching_records)

    async def upsert(self, data: dict[str, Any], *, key: str | None = None) -> str:
        """Insert ``data``, or update the existing row with the same key."""
        result = await self.bulk_upsert([data], key=key)
        return "updated" if result["updated"] else "inserted"

    async def bulk_upsert(
        self, records: list[dict[str, Any]], *, key: str | None = None
    ) -> dict[str, int]:
        """Insert-or-update many records keyed on ``key`` (default: the primary key)."""
        self._require_sheet()
        self.policy.ensure_writable("upsert")
        key, key_field = self._upsert_key(key)
        deduped = self._dedupe_upsert_records(records, key, key_field)
        if not deduped:
            return {"inserted": 0, "updated": 0}

        await self._ensure_connected()
        existing = await self._read_indexed()
        by_key: dict[Any, list[dict[str, Any]]] = {}
        for record in existing:
            by_key.setdefault(record.get(key), []).append(record)

        to_append, changes, writes = self._plan_upserts(deduped, by_key)
        self._check_final_unique(writes, existing, exclude_fields={key})
        if changes:
            await self._write_changes(changes, op="upsert")
        if to_append:
            await self._append_rows(to_append)
        logger.info("Upserted: %d inserted, %d updated", len(to_append), len(changes))
        self.policy.emit(
            {
                "op": "upsert",
                "sheet_id": self.sheet_id,
                "inserted": len(to_append),
                "updated": len(changes),
            }
        )
        return {"inserted": len(to_append), "updated": len(changes)}

    def _upsert_key(self, key: str | None):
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
        return key, self._field_map[key]

    def _dedupe_upsert_records(
        self, records: list[dict[str, Any]], key: str, key_field
    ) -> dict[Any, dict[str, Any]]:
        # Last write wins inside one batch.
        deduped: dict[Any, dict[str, Any]] = {}
        for record in records:
            self._ensure_known_fields(record, "upsert")
            value = record.get(key)
            if value in (None, ""):
                raise ValidationError(f"upsert requires a value for key field '{key}'.")
            deduped[self.schema._convert_value(value, key_field.field_type)] = record
        return deduped

    def _plan_upserts(
        self,
        deduped: dict[Any, dict[str, Any]],
        by_key: dict[Any, list[dict[str, Any]]],
    ) -> tuple[list[list[Any]], list[tuple[int, dict[str, Any]]], list[PlannedWrite]]:
        to_append: list[list[Any]] = []
        changes: list[tuple[int, dict[str, Any]]] = []
        writes: list[PlannedWrite] = []
        for key_value, record in deduped.items():
            matches = by_key.get(key_value)
            if matches:
                planned_record = materialize_unique_defaults(self.schema, record)
                self._validate_supplied_fields(planned_record, reject_required_empty=True)
                targets = tuple(row["_row_index"] for row in matches)
                writes.append(PlannedWrite(planned_record, targets, context="upsert"))
                changes.extend((index, planned_record) for index in targets)
            else:
                materialized = self.schema.apply_defaults(record)
                writes.append(PlannedWrite(materialized, insert=True, context="upsert"))
                to_append.append(self._encode_row(materialized))
        return to_append, changes, writes

    async def delete(self, filters: dict[str, Any], *, confirm: bool = False) -> int:
        """Delete rows matching the filters. Returns the number of rows deleted."""
        self._require_condition(filters, "delete")
        return await self._delete(filters, confirm)

    async def delete_all(self, *, confirm: bool = False) -> int:
        """Delete every row, keeping the header. Returns the number of rows deleted."""
        return await self._delete({}, confirm)

    async def _delete(self, filters: dict[str, Any], confirm: bool) -> int:
        self._require_sheet()
        self.policy.ensure_writable("delete")
        self.policy.ensure_destructive_ok("delete", confirm)
        self._ensure_known_fields(filter_fields(filters), "delete filters")
        rows = await self._read_indexed(filters)
        if not rows:
            return 0

        # Always resolve the live tab id before destructive row deletion so a tab
        # renamed/replaced in Google Sheets never deletes rows from the wrong tab.
        sheet_id = await self._tab_id(refresh=True)
        indices = sorted({record["_row_index"] for record in rows})
        ranges: list[list[int]] = []
        for i in indices:
            if ranges and ranges[-1][1] == i:
                ranges[-1][1] = i + 1
            else:
                ranges.append([i, i + 1])
        # Highest first so deleting a range never shifts the ones still to delete.
        requests = [
            {
                "deleteDimension": {
                    "range": {
                        "sheetId": sheet_id,
                        "dimension": "ROWS",
                        "startIndex": start,
                        "endIndex": end,
                    }
                }
            }
            for start, end in reversed(ranges)
        ]
        if not filters:
            # Google refuses to delete every unfrozen row, so leave a blank one.
            spare = {"sheetId": sheet_id, "dimension": "ROWS", "length": 1}
            requests.insert(0, {"appendDimension": spare})
        await self._batch_update(requests, op="delete", idempotent=False)
        self.policy.emit({"op": "delete", "sheet_id": self.sheet_id, "count": len(indices)})
        return len(indices)

    async def _grid_extent(self) -> tuple:
        """Return ``(sheetId, row_count)`` where row_count includes the header row."""
        sheet_id = await self._tab_id()
        # Reading the whole tab (not A:A) counts rows whose key column is blank but which
        # have data in another column, so charts don't silently truncate their source range.
        return sheet_id, len(await self._read_values(op="extent"))

    async def chart(
        self,
        *,
        x: str,
        y: str | list[str],
        kind: str = "COLUMN",
        title: str = "",
        anchor_col: int | None = None,
    ) -> int:
        """Embed a native chart in the spreadsheet (no extra dependencies)."""
        self._require_sheet()
        self.policy.ensure_writable("chart")
        kind, y_fields = validate_chart_args(kind, x, y, self._field_map)
        await self._ensure_connected()
        sheet_id, rows = await self._grid_extent()
        if rows <= 1:
            raise ValidationError("No data rows to chart — insert records first.")

        index = self._columns()
        spec = chart_spec(
            kind,
            title,
            self.schema.name,
            sheet_id,
            rows,
            index[x],
            [index[name] for name in y_fields],
        )
        anchor = anchor_col if anchor_col is not None else len(self.schema.fields) + 1
        request = add_chart_request(spec, sheet_id, anchor)
        result = await self._batch_update([request], op="chart", idempotent=False)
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
        await self._batch_update([request], op="rename")
        logger.info("Renamed sheet to: %s", new_title)
        self.policy.emit({"op": "rename_sheet", "sheet_id": self.sheet_id, "title": new_title})

    def _drive(self):
        """Return the cached Drive v3 client for ownership-level ops on sheets GSAB created."""
        with self._drive_lock:
            if self._drive_service is None:
                # MemoryConnection brings its own.
                self._drive_service = getattr(self.connection, "drive_service", None) or build(
                    "drive", "v3", credentials=self.connection.credentials
                )
            return self._drive_service

    async def _drive_async(self):
        """Build/reuse the Drive client without blocking the event loop."""
        return await asyncio.to_thread(self._drive)

    @property
    def csv_url(self) -> str:
        """CSV-export URL for this tab when its numeric id is already known."""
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

    async def share(self, *, role: str | None = None) -> str:
        """Make this spreadsheet accessible to anyone with the link; return its URL."""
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
            self._values().clear(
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
