"""Internal row encoding, filtering, sorting and uniqueness helpers."""

import itertools
import json
import operator
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from functools import cmp_to_key
from typing import Any

from ..exceptions.custom_exceptions import (
    DuplicateKeyError,
    EncryptionError,
    NotFoundError,
    ValidationError,
)
from .schema import Field, FieldType, Schema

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
            return [_typed_operand(schema, field, "$eq", item) for item in target]
        return target
    is_order = op in ("$gt", "$gte", "$lt", "$lte")
    if (
        target is None
        or op in ("$contains", "$regex")
        or (is_order and field.field_type == FieldType.STRING and isinstance(target, (int, float)))
    ):
        return target
    try:
        return schema._convert_value(target, field.field_type)
    except ValidationError:
        return target  # e.g. 1.5 or "abc" against an integer column: equals nothing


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
    value = schema._convert_value(value, field.field_type)
    if field.field_type == FieldType.JSON:
        value = json.dumps(value, default=str)
    if isinstance(value, (date, datetime)):
        value = value.isoformat()
    if field.encrypted:
        if encryptor is None:
            raise EncryptionError(f"Field '{field.name}' requires an encryption key.")
        return encryptor.encrypt(value)
    return value


def decode_cell(schema: Schema, encryptor, field: Field, value: Any) -> Any:
    """Decrypt and convert one raw cell to the field's Python type."""
    if value is None or value == "":
        return None
    if field.encrypted:
        if encryptor is None:
            raise EncryptionError(f"Field '{field.name}' requires an encryption key.")
        try:
            value = encryptor.decrypt(value)
        except EncryptionError:
            raise
        except Exception as e:
            raise EncryptionError(f"Failed to decrypt field '{field.name}'.") from e
    try:
        return schema._convert_value(value, field.field_type)
    except ValidationError:
        if field.field_type == FieldType.BOOLEAN:
            raise
        return str(value)


def decode_grid_records(
    values: list[list[Any]],
    field_map: Mapping[str, Field],
    decoder: Callable[[Field, Any], Any],
    filters: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Decode grid rows and attach the 0-based sheet row index used by writes."""
    if not values or not values[0]:
        return []
    headers = values[0]
    records = []
    for row_index, row in enumerate(values[1:], start=1):
        if all(cell in (None, "") for cell in row):
            continue  # a cleared row is not a record
        row_data = row + [""] * (len(headers) - len(row))
        record = {}
        for header, value in zip(headers, row_data, strict=False):
            header_key = str(header) if header is not None else ""
            field = field_map.get(header_key)
            if field:
                record[header_key] = decoder(field, value)
        record["_row_index"] = row_index
        if filters and not matches_filters(record, filters):
            continue
        records.append(record)
    return records


def select_tab_properties(
    sheets: list[dict[str, Any]], tab: str | int | None, sheet_id: str
) -> dict[str, Any]:
    """Select spreadsheet tab metadata by position, title, or the default first tab."""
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
    if properties is not None:
        return properties
    available = ", ".join(str(sheet.get("properties", {}).get("title", "?")) for sheet in sheets)
    raise NotFoundError(
        f"Tab {tab!r} not found in spreadsheet {sheet_id}. Available tabs: {available}."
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


def sort_records(records: list[dict[str, Any]], keys: list[tuple[str, bool]]) -> None:
    """Stable multi-key sort; None values always sort last, even descending."""

    def compare(left: dict[str, Any], right: dict[str, Any]) -> int:
        for name, descending in keys:
            left_value = left.get(name)
            right_value = right.get(name)
            if left_value is None or right_value is None:
                if left_value is None and right_value is None:
                    continue
                return 1 if left_value is None else -1
            result = compare_scalar(left_value, right_value)
            if result:
                return -result if descending else result
        return 0

    records.sort(key=cmp_to_key(compare))


def update_field_cells(
    schema: Schema,
    columns: Mapping[str, int],
    row_index: int,
    changes: dict[str, Any],
    encode: Callable[[Field, Any], Any],
) -> list[dict[str, Any]]:
    """Build one batchUpdate data item per changed field of a row."""
    data = []
    for field in schema.fields:
        if field.name not in changes:
            continue
        cell = f"{_col_letter(columns[field.name])}{row_index + 1}"
        data.append(
            {
                "range": f"{_quote_tab(schema.name)}!{cell}",
                "values": [[encode(field, changes[field.name])]],
            }
        )
    return data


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


def _resolved_unique(schema: Schema, field: Field, raw: Any) -> tuple[bool, Any]:
    if raw is None and field.has_default:
        raw = field.resolve_default()
    if raw in (None, ""):
        return False, None
    return True, schema._convert_value(raw, field.field_type)


def _write_tokens(index: int, write: PlannedWrite) -> tuple[Any, ...]:
    if write.insert:
        return (("insert", index),)
    return write.targets


def _unique_assignments(
    schema: Schema,
    fields: list[Field],
    writes: Sequence[PlannedWrite],
) -> list[tuple[Field, Any, tuple[Any, ...], PlannedWrite]]:
    assignments = []
    for index, write in enumerate(writes):
        tokens = _write_tokens(index, write)
        for field in fields:
            if field.name not in write.values:
                continue
            present, typed = _resolved_unique(schema, field, write.values[field.name])
            assignments.append((field, typed if present else None, tokens, write))
    return assignments


def _final_unique_rows(
    existing: list[dict[str, Any]],
    assignments: list[tuple[Field, Any, tuple[Any, ...], PlannedWrite]],
) -> dict[Any, dict[str, Any]]:
    final = {row["_row_index"]: dict(row) for row in existing}
    for field, typed, tokens, _write in assignments:
        for token in tokens:
            final.setdefault(token, {})[field.name] = typed
    return final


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


def _final_value_index(field: Field, final: dict[Any, dict[str, Any]]) -> dict[Any, list[Any]]:
    values = {}
    for token, row in final.items():
        value = row.get(field.name)
        if value in (None, ""):
            continue
        values.setdefault(_identity_key(value), []).append(token)
    return values


def _duplicate_batch_error(field: Field, typed: Any, context: str) -> DuplicateKeyError:
    if context == "insert":
        return DuplicateKeyError(
            f"Duplicate value for unique field '{field.name}': {typed!r} "
            "already exists. Use upsert() to insert-or-update, or change it."
        )
    return DuplicateKeyError(
        f"Duplicate value for unique field '{field.name}': {typed!r} "
        "appears more than once in this batch."
    )


def _duplicate_conflict_error(field: Field, typed: Any, context: str) -> DuplicateKeyError:
    detail = "already exists."
    if context == "insert":
        detail += " Use upsert() to insert-or-update, or change it."
    return DuplicateKeyError(f"Duplicate value for unique field '{field.name}': {typed!r} {detail}")


def _check_field_assignments(
    field: Field,
    assignments: list[tuple[Field, Any, tuple[Any, ...], PlannedWrite]],
    final: dict[Any, dict[str, Any]],
) -> None:
    seen = set()
    final_values = _final_value_index(field, final)
    for assignment_field, typed, tokens, write in assignments:
        if assignment_field is not field or typed is None:
            continue
        if len(tokens) > 1:
            raise _multi_target_error(field, len(tokens), write.context)
        key = _identity_key(typed)
        if key in seen:
            raise _duplicate_batch_error(field, typed, write.context)
        seen.add(key)
        own_rows = set(tokens)
        if any(token not in own_rows for token in final_values.get(key, [])):
            raise _duplicate_conflict_error(field, typed, write.context)


def validate_final_uniqueness(
    schema: Schema,
    existing: list[dict[str, Any]],
    writes: Sequence[PlannedWrite],
    *,
    exclude_fields: set[str] | None = None,
) -> None:
    """Validate uniqueness against the final row state produced by planned writes."""
    excluded = exclude_fields or set()
    fields = [field for field in schema.unique_fields if field.name not in excluded]
    if not fields or not writes:
        return
    assignments = _unique_assignments(schema, fields, writes)
    final = _final_unique_rows(existing, assignments)

    for field in fields:
        _check_field_assignments(field, assignments, final)
