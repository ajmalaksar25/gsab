"""Join two read() results in memory."""

from typing import Any, Literal

from ..exceptions.custom_exceptions import ValidationError

_Row = dict[str, Any]


def _key(row: _Row, field: str, side: str) -> tuple[type, Any] | None:
    if field not in row:
        raise ValidationError(f"Missing {side} join field {field!r}. Include it in read().")
    value = row[field]
    if value is None or value == "":
        return None
    try:
        hash(value)
    except TypeError as e:
        raise ValidationError(
            f"Unhashable {side} join field {field!r}. Use a scalar key instead of a list or object."
        ) from e
    return type(value), value


def _right_names(
    left: list[_Row], right: list[_Row], shared: str | None, suffix: str
) -> dict[str, str]:
    left_names = {name for row in left for name in row}
    names = {name: name for row in right for name in row if name != shared}
    clashes = left_names.intersection(names)
    if clashes and not suffix:
        raise ValidationError(
            f"Both sides have fields {', '.join(sorted(clashes))}. "
            'Pass suffix="_customer" to rename them on the right.'
        )
    for name in clashes:
        target = name + suffix
        if target in left_names or target in names:
            raise ValidationError(f"Field {target!r} already exists. Choose a different suffix.")
        names[name] = target
    return names


def join(
    left: list[_Row],
    right: list[_Row],
    *,
    on: str | tuple[str, str],
    how: Literal["inner", "left"] = "inner",
    suffix: str = "",
) -> list[_Row]:
    """Combine two read() results without changing either input or calling Google.

    Args:
        left, right: Lists of row dictionaries.
        on: A shared field name or a (left, right) pair. Type and value must
            match. None and empty strings never match.
        how: "inner" returns matches. "left" keeps unmatched rows too, filling
            right fields with None. An empty right side contributes no fields.
        suffix: Append to conflicting right field names, except a shared key.

    Returns:
        New rows in left order, then right order within each match.

    Raises:
        ValidationError: For missing or unhashable keys, conflicting fields
            or invalid options.
    """
    keys = (on, on) if isinstance(on, str) else on
    if not isinstance(keys, tuple) or len(keys) != 2 or not all(isinstance(k, str) for k in keys):
        raise ValidationError("Pass on as a field name or a pair of field names.")
    if how not in ("inner", "left"):
        raise ValidationError('Choose how="inner" or how="left".')
    if not isinstance(suffix, str):
        raise ValidationError("Pass a string for suffix.")

    left_key, right_key = keys
    shared = left_key if left_key == right_key else None
    names = _right_names(left, right, shared, suffix)
    blank = dict.fromkeys(names.values())
    index: dict[tuple[type, Any], list[_Row]] = {}
    for row in right:
        key = _key(row, right_key, "right")
        if key is not None:
            fields = {names[k]: v for k, v in row.items() if k in names}
            index.setdefault(key, []).append(fields)

    result = []
    for row in left:
        key = _key(row, left_key, "left")
        matches = index.get(key) if key is not None else None
        if matches:
            result.extend(row | match for match in matches)
        elif how == "left":
            result.append(row | blank)
    return result
