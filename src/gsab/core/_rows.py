"""Internal row encoding, filtering, sorting and uniqueness helpers."""

import contextlib
import itertools
import json
import operator
import re
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from functools import cmp_to_key
from typing import Any, NamedTuple

from ..exceptions.custom_exceptions import (
    DuplicateKeyError,
    EncryptionError,
    NotFoundError,
    ValidationError,
)
from .schema import _CONVERTERS, Field, FieldType, Schema, invalid_value, raise_hiding_secret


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


def locate_columns(names: Iterable[str], headers: Sequence[Any]) -> dict[str, int]:
    """Map each field to its live column; fields with no header go after the last one."""
    live = {header: index for index, header in enumerate(headers)}
    end = itertools.count(len(headers))
    return {name: live[name] if name in live else next(end) for name in names}


def _regex_match(actual: Any, target: Any) -> bool:
    if actual is None:
        return False
    try:
        return re.search(target, str(actual)) is not None
    except re.error as e:
        raise ValidationError(f"Invalid $regex pattern {target!r}: {e}") from e


def _ordered(compare: Callable[[Any, Any], bool]) -> Callable[[Any, Any], bool]:
    """Order values, comparing text with a number numerically ("9" is less than 10)."""

    def check(actual: Any, target: Any) -> bool:
        if isinstance(actual, str) and isinstance(target, (int, float)):
            try:
                actual = float(actual)
            except ValueError:
                return False
        return compare(actual, target)

    return check


_OPERATOR_CHECKS: dict[str, Callable[[Any, Any], bool]] = {
    "$eq": lambda actual, target: actual == target,
    "$ne": lambda actual, target: actual != target,
    "$gt": _ordered(operator.gt),
    "$gte": _ordered(operator.ge),
    "$lt": _ordered(operator.lt),
    "$lte": _ordered(operator.le),
    "$in": lambda actual, target: actual in target,
    "$nin": lambda actual, target: actual not in target,
    "$contains": lambda actual, target: (
        actual is not None and target is not None and str(target) in str(actual)
    ),
    "$regex": _regex_match,
}
_OPERATORS = tuple(_OPERATOR_CHECKS)


def _match_op(actual: Any, op: str, target: Any) -> bool:
    """Evaluate a single filter operator against a record value."""
    check = _OPERATOR_CHECKS.get(op)
    if check is None:
        raise ValidationError(
            f"Unknown filter operator: {op}. Use one of: {', '.join(_OPERATORS)}."
        )
    try:
        return check(actual, target)
    except TypeError:
        return False


def _typed_operand(schema: Schema, field: Field, op: str, target: Any) -> Any:
    if op in ("$in", "$nin"):
        if isinstance(target, (list, tuple, set, frozenset)):
            items = [_typed_operand(schema, field, "$eq", item) for item in target]
            cells_are_hashable = field.field_type != FieldType.JSON
            if cells_are_hashable:
                with contextlib.suppress(TypeError):
                    return frozenset(items)
            return items
        return target
    is_order = op in ("$gt", "$gte", "$lt", "$lte")
    if (
        target is None
        or op in ("$contains", "$regex")
        or (is_order and field.field_type == FieldType.STRING and isinstance(target, (int, float)))
    ):
        return target
    try:
        return schema._convert_value(target, field)
    except ValidationError:
        return target


def _or_branches(cond: Any) -> Sequence[dict[str, Any]]:
    """The filters listed under ``$or``."""
    if not isinstance(cond, (list, tuple)) or not all(isinstance(item, dict) for item in cond):
        raise ValidationError(f"$or expects a list of filter dicts, got {cond!r}.")
    return cond


def filter_fields(filters: dict[str, Any]) -> Iterable[str]:
    """Every field a filter names, including those inside ``$or``."""
    for name, cond in filters.items():
        if name == "$or":
            for branch in _or_branches(cond):
                yield from filter_fields(branch)
        else:
            yield name


def has_condition(filters: dict[str, Any]) -> bool:
    """False when nothing in the filter narrows the rows, as in ``{}`` or ``{"$or": [{}]}``."""
    return any(
        all(has_condition(branch) for branch in _or_branches(cond)) if name == "$or" else cond != {}
        for name, cond in filters.items()
    )


def typed_filters(schema: Schema, filters: dict[str, Any] | None) -> dict[str, Any]:
    """Convert filter values to their column's type, so "1" and 1 find the same row."""
    typed = {}
    for name, cond in (filters or {}).items():
        if name == "$or":
            typed[name] = [typed_filters(schema, branch) for branch in _or_branches(cond)]
            continue
        field = schema.get_field(name)
        if field is None:
            typed[name] = cond
        elif isinstance(cond, dict):
            typed[name] = {op: _typed_operand(schema, field, op, v) for op, v in cond.items()}
        else:
            typed[name] = _typed_operand(schema, field, "$eq", cond)
    return typed


def _to_json(field: Field, value: Any, sort_keys: bool = False) -> str:
    try:
        return json.dumps(value, sort_keys=sort_keys, default=str)
    except Exception as e:
        raise_hiding_secret(field, "JSON cannot hold the value of", e)


def comparable(schema: Schema, field: Field, value: Any) -> Any:
    """A form of ``value`` that is equal for two cells only when they hold the same thing."""
    if value is None:
        return None
    if field.field_type == FieldType.JSON:
        return _to_json(field, value, sort_keys=True)
    if value == "":
        return None
    return _typed_operand(schema, field, "$eq", value)


def matches_filters(record: dict[str, Any], filters: dict[str, Any]) -> bool:
    """Check whether a record matches all filters (equality, operator dicts or ``$or``)."""
    for field, cond in filters.items():
        actual = record.get(field)
        if field == "$or":
            if not any(matches_filters(record, branch) for branch in cond):
                return False
        elif isinstance(cond, dict):
            if not all(_match_op(actual, op, target) for op, target in cond.items()):
                return False
        elif actual != cond:
            return False
    return True


def encode_cell(schema: Schema, encryptor, field: Field, value: Any) -> Any:
    """Return one typed cell value, encrypting flagged fields."""
    if value is None:
        value = field.resolve_default()
    if value is None or value == "":
        return ""
    value = schema._convert_value(value, field)
    if field.field_type == FieldType.JSON:
        value = _to_json(field, value)
    if isinstance(value, (date, datetime)):
        value = value.isoformat()
    if field.encrypted:
        if encryptor is None:
            raise EncryptionError(f"Field '{field.name}' requires an encryption key.")
        return encryptor.encrypt(value)
    return value


def _can_fail(field: Field) -> bool:
    """Whether decoding a cell of this field can raise, rather than fall back to its text."""
    return field.encrypted or field.field_type == FieldType.BOOLEAN


def cell_decoder(encryptor, field: Field) -> Callable[[Any], Any]:
    """Return a function that decrypts and converts one raw cell of ``field``."""
    convert = _CONVERTERS.get(field.field_type, str)
    encrypted, is_boolean = field.encrypted, field.field_type == FieldType.BOOLEAN

    def decode(value: Any) -> Any:
        if value is None or value == "":
            return None
        if encrypted:
            if encryptor is None:
                raise EncryptionError(f"Field '{field.name}' requires an encryption key.")
            try:
                value = encryptor.decrypt(value)
            except EncryptionError:
                raise
            except Exception as e:
                raise EncryptionError(f"Failed to decrypt field '{field.name}'.") from e
        try:
            return convert(value)
        except Exception:
            if is_boolean:
                raise ValidationError(invalid_value(field, value)) from None
            return str(value)

    return decode


class GridColumn(NamedTuple):
    """A sheet column that holds a schema field."""

    index: int
    name: str
    can_fail: bool
    decode: Callable[[Any], Any]


class GridRow(NamedTuple):
    """A matching row: its 0-based sheet row, raw cells, and the fields decoded so far."""

    index: int
    cells: list[Any]
    decoded: dict[str, Any]


def grid_columns(
    headers: Sequence[Any], field_map: Mapping[str, Field], encryptor
) -> list[GridColumn]:
    """Return the columns that hold a schema field, in sheet order."""
    names = ["" if header is None else str(header) for header in headers]
    return [
        GridColumn(
            index, name, _can_fail(field_map[name]), cell_decoder(encryptor, field_map[name])
        )
        for index, name in enumerate(names)
        if name in field_map
    ]


def scan_grid(
    values: list[list[Any]],
    columns: list[GridColumn],
    filters: dict[str, Any],
    fields: Iterable[str] = (),
) -> Iterator[GridRow]:
    """Yield each row that matches, with the filter's fields and ``fields`` decoded.

    Fields that can fail to decode are decoded in every row, so an unreadable cell is
    reported even when its row does not match.
    """
    first = {*filter_fields(filters), *fields}
    early = [
        (column.index, column.name, column.decode)
        for column in columns
        if column.can_fail or column.name in first
    ]
    width = len(values[0]) if values else 0
    if not width:
        return
    for row_index, cells in enumerate(values[1:], start=1):
        if not any(cells) and all(cell in (None, "") for cell in cells):
            continue
        if len(cells) < width:
            cells = cells + [""] * (width - len(cells))
        decoded = {name: decode(cells[index]) for index, name, decode in early}
        if not filters or matches_filters(decoded, filters):
            yield GridRow(row_index, cells, decoded)


def build_record(
    columns: list[GridColumn], cells: list[Any], decoded: Mapping[str, Any]
) -> dict[str, Any]:
    """Return one row's values for ``columns``, decoding those not ``decoded`` yet."""
    return {
        name: decoded[name] if name in decoded else decode(cells[index])
        for index, name, _, decode in columns
    }


def select_tab_properties(
    sheets: list[dict[str, Any]], tab: str | int | None, sheet_id: str, *, gid: int | None = None
) -> dict[str, Any]:
    """Select spreadsheet tab metadata by position, title, gid, or the default first tab."""
    properties = None
    if tab is None and gid is None:
        properties = sheets[0].get("properties", {})
    elif isinstance(tab, int) and not isinstance(tab, bool):
        if 0 <= tab < len(sheets):
            properties = sheets[tab].get("properties", {})
    elif tab is None or isinstance(tab, str):
        key, wanted = ("sheetId", gid) if tab is None else ("title", tab)
        for sheet in sheets:
            candidate = sheet.get("properties", {})
            if candidate.get(key) == wanted:
                properties = candidate
                break
    else:
        raise ValidationError("tab must be a tab title string, a zero-based index, or None.")
    if properties is not None:
        return properties
    available = ", ".join(str(sheet.get("properties", {}).get("title", "?")) for sheet in sheets)
    raise NotFoundError(
        f"Tab {gid if tab is None else tab!r} not found in spreadsheet {sheet_id}. "
        f"Available tabs: {available}."
    )


def infer_header_names(headers: list[Any], tab_title: str, sheet_id: str) -> list[str]:
    """Validate a header row and return its non-empty field names."""
    names = [str(header) for header in headers if header not in (None, "")]
    if not names:
        raise ValidationError(
            f"Tab '{tab_title}' in spreadsheet {sheet_id} has no header row to infer a schema from."
        )
    if len(names) != len(headers):
        raise ValidationError(
            f"Tab '{tab_title}' has a blank header cell; fill or remove it before attaching."
        )
    if len(set(names)) != len(names):
        raise ValidationError(f"Tab '{tab_title}' has duplicate header names.")
    return names


def validate_count(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValidationError(f"{name} must be a non-negative integer.")
    return value


def normalize_sort_keys(
    sort: str | Sequence[str] | None, field_map: Mapping[str, Field]
) -> list[tuple[str, bool]]:
    """Normalize read() sort input to ``[(field, descending), ...]``."""
    if sort is None:
        return []
    if isinstance(sort, str):
        raw_keys = [sort]
    else:
        try:
            raw_keys = list(sort)
        except TypeError as e:
            raise ValidationError("sort must be a field name or a sequence of field names.") from e
    keys = []
    for item in raw_keys:
        if not isinstance(item, str) or not item:
            raise ValidationError("sort keys must be non-empty field-name strings.")
        descending = item.startswith("-")
        name = item[1:] if descending else item
        if not name:
            raise ValidationError("sort key '-' does not name a field.")
        if name not in field_map:
            raise ValidationError(f"Unknown sort field '{name}'. Fields: {', '.join(field_map)}.")
        keys.append((name, descending))
    return keys


def normalize_projection(
    fields: str | Sequence[str] | None, field_map: Mapping[str, Field]
) -> list[str] | None:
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
        if not isinstance(name, str) or name not in field_map:
            raise ValidationError(
                f"Unknown field '{name}' in fields. Fields: {', '.join(field_map)}."
            )
    return projection


def compare_scalar(left: Any, right: Any) -> int:
    try:
        return (left > right) - (left < right)
    except TypeError:
        left_text, right_text = str(left), str(right)
        return (left_text > right_text) - (left_text < right_text)


def sort_rows(rows: list[GridRow], keys: list[tuple[str, bool]]) -> list[GridRow]:
    """Stable multi-key sort; None values always sort last, even descending."""

    def compare_mixed_types(left: GridRow, right: GridRow) -> int:
        for name, descending in keys:
            left_value = left.decoded.get(name)
            right_value = right.decoded.get(name)
            if left_value is None or right_value is None:
                if left_value is None and right_value is None:
                    continue
                return 1 if left_value is None else -1
            result = compare_scalar(left_value, right_value)
            if result:
                return -result if descending else result
        return 0

    ordered = rows
    try:
        for name, descending in reversed(keys):
            none_sorts_last = not descending
            ordered = sorted(
                ordered,
                key=lambda row, name=name, none_sorts_last=none_sorts_last: (
                    (row.decoded.get(name) is None) == none_sorts_last,
                    row.decoded.get(name),
                ),
                reverse=descending,
            )
    except TypeError:
        return sorted(rows, key=cmp_to_key(compare_mixed_types))
    return ordered


def materialize_unique_defaults(schema: Schema, values: Mapping[str, Any]) -> dict[str, Any]:
    """Resolve defaults for supplied unique fields once, before validation and writes."""
    materialized = dict(values)
    for field in schema.unique_fields:
        if (
            materialized.get(field.name) is None
            and field.name in materialized
            and field.has_default
        ):
            materialized[field.name] = field.resolve_default()
    return materialized


@dataclass(frozen=True)
class PlannedWrite:
    """One update/upsert write: values to apply and existing row indices it targets."""

    values: Mapping[str, Any]
    targets: tuple[int, ...] = ()
    insert: bool = False
    context: str = "update"


def _unique_assignments(
    schema: Schema, field: Field, writes: Sequence[PlannedWrite]
) -> list[tuple[Any, tuple[Any, ...], PlannedWrite]]:
    """Return ``(typed value or None, target rows, write)`` for each write that sets ``field``."""
    assignments = []
    for index, write in enumerate(writes):
        if field.name not in write.values:
            continue
        typed = write.values[field.name]
        if typed is None:
            typed = field.resolve_default()
        typed = None if typed in (None, "") else schema._convert_value(typed, field)
        tokens = (("insert", index),) if write.insert else write.targets
        assignments.append((typed, tokens, write))
    return assignments


def _multi_target_error(field: Field, count: int, context: str) -> DuplicateKeyError:
    remedy = (
        "Resolve the duplicate key rows first."
        if context == "upsert"
        else "Narrow the filters or omit that field."
    )
    return DuplicateKeyError(
        f"Cannot set unique field '{field.name}' on {count} rows to the same value. {remedy}"
    )


def _freeze_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        items = [(_freeze_value(key), _freeze_value(item)) for key, item in value.items()]
        return tuple(sorted(items, key=repr))
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_value(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(_freeze_value(item) for item in value)
    try:
        hash(value)
    except TypeError:
        return repr(value)
    return value


def _identity_key(value: Any) -> Any:
    try:
        hash(value)
    except TypeError:
        return (type(value), _freeze_value(value))
    return value


def _shown(field: Field, value: Any) -> str:
    return "the encrypted value" if field.encrypted else repr(value)


def _duplicate_batch_error(field: Field, typed: Any, context: str) -> DuplicateKeyError:
    if context == "insert":
        return DuplicateKeyError(
            f"Duplicate value for unique field '{field.name}': {_shown(field, typed)} "
            "already exists. Use upsert() to insert-or-update, or change it."
        )
    return DuplicateKeyError(
        f"Duplicate value for unique field '{field.name}': {_shown(field, typed)} "
        "appears more than once in this batch."
    )


def _duplicate_conflict_error(field: Field, typed: Any, context: str) -> DuplicateKeyError:
    detail = "already exists."
    if context == "insert":
        detail += " Use upsert() to insert-or-update, or change it."
    return DuplicateKeyError(
        f"Duplicate value for unique field '{field.name}': {_shown(field, typed)} {detail}"
    )


def _check_field_assignments(
    field: Field,
    assignments: list[tuple[Any, tuple[Any, ...], PlannedWrite]],
    existing: Mapping[int, Mapping[str, Any]],
) -> None:
    final = {index: row.get(field.name) for index, row in existing.items()}
    written = set()
    for typed, tokens, _ in assignments:
        final.update(dict.fromkeys(tokens, typed))
        if typed is not None:
            written.add(_identity_key(typed))
    holders: dict[Any, list[Any]] = {}
    for token, value in final.items():
        if value not in (None, "") and (key := _identity_key(value)) in written:
            holders.setdefault(key, []).append(token)

    seen = set()
    for typed, tokens, write in assignments:
        if typed is None:
            continue
        if len(tokens) > 1:
            raise _multi_target_error(field, len(tokens), write.context)
        key = _identity_key(typed)
        if key in seen:
            raise _duplicate_batch_error(field, typed, write.context)
        seen.add(key)
        if any(token not in tokens for token in holders.get(key, [])):
            raise _duplicate_conflict_error(field, typed, write.context)


def validate_final_uniqueness(
    schema: Schema,
    existing: Mapping[int, Mapping[str, Any]],
    writes: Sequence[PlannedWrite],
    *,
    exclude_fields: Collection[str] = (),
) -> None:
    """Validate uniqueness against the final row state produced by planned writes.

    ``existing`` maps each sheet row index to a record holding at least the unique fields.
    """
    checks = [
        (field, _unique_assignments(schema, field, writes))
        for field in schema.unique_fields
        if field.name not in exclude_fields
    ]
    for field, assignments in checks:
        if assignments:
            _check_field_assignments(field, assignments, existing)
