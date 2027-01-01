import copy
import json
import re
import types
from collections.abc import Callable, Iterable
from dataclasses import MISSING, dataclass, is_dataclass
from dataclasses import fields as dataclass_fields
from datetime import date, datetime
from enum import Enum
from typing import (
    Any,
    NoReturn,
    Union,
    get_args,
    get_origin,
    get_type_hints,
)

from ..exceptions.custom_exceptions import ValidationError

_GVIZ_DATE = re.compile(
    r"^Date\((\d{1,4}),(\d{1,2}),(\d{1,2})"
    r"(?:,(\d{1,2}),(\d{1,2}),(\d{1,2})(?:,(\d{1,3}))?)?\)$"
)


def _parse_gviz_date(value: str) -> date | None:
    """Parse gviz's Date(...) literal (its month is 0-indexed) into date/datetime."""
    if "Date(" not in value:
        return None
    match = _GVIZ_DATE.fullmatch(value.strip())
    if not match:
        return None
    year, month, day, hour, minute, second, millisecond = match.groups()
    month_number = int(month) + 1
    if hour is None:
        return date(int(year), month_number, int(day))
    microsecond = int(millisecond or 0) * 1000
    return datetime(
        int(year), month_number, int(day), int(hour), int(minute), int(second), microsecond
    )


class FieldType(Enum):
    """Column data types."""

    STRING = "string"
    INTEGER = "integer"
    FLOAT = "float"
    BOOLEAN = "boolean"
    DATE = "date"
    DATETIME = "datetime"
    JSON = "json"
    ENCRYPTED = "encrypted"

    # Enum hashes a member's name in Python code, on every converter lookup.
    __hash__ = object.__hash__


@dataclass
class ValidationRule:
    """Defines a validation rule for a field."""

    condition: Callable[[Any], bool]
    error_message: str


@dataclass
class Field:
    """One column in a `Schema`."""

    name: str
    field_type: FieldType
    required: bool = True
    unique: bool = False
    primary_key: bool = False
    default: Any = None
    default_factory: Callable[[], Any] | None = None
    min_length: int | None = None
    max_length: int | None = None
    pattern: str | None = None
    min_value: int | float | None = None
    max_value: int | float | None = None
    validation_rules: list[ValidationRule] | None = None
    encrypted: bool = False

    def __post_init__(self):
        if self.primary_key:
            self.required = True
            self.unique = True
        if self.field_type == FieldType.ENCRYPTED:
            self.encrypted = True
        self.validation_rules = list(self.validation_rules or [])
        self._add_default_validations()

    @property
    def has_default(self) -> bool:
        """Whether this field supplies a default value or factory when omitted."""
        return self.default is not None or self.default_factory is not None

    def resolve_default(self) -> Any:
        """Return a fresh default value for one record (invoking default_factory per row)."""
        try:
            if self.default_factory is not None:
                return self.default_factory()
            return copy.deepcopy(self.default)
        except Exception as e:
            raise_hiding_secret(self, "Could not build the default for", e)

    def _add_default_validations(self):
        if self.min_length is not None:
            self.validation_rules.append(
                ValidationRule(
                    lambda x: len(str(x)) >= self.min_length,
                    f"Value must be at least {self.min_length} characters long",
                )
            )

        if self.max_length is not None:
            self.validation_rules.append(
                ValidationRule(
                    lambda x: len(str(x)) <= self.max_length,
                    f"Value must be at most {self.max_length} characters long",
                )
            )

        if self.pattern is not None:
            self.validation_rules.append(
                ValidationRule(
                    lambda x: bool(re.fullmatch(self.pattern, str(x))),
                    f"Value must match pattern: {self.pattern}",
                )
            )

        if self.min_value is not None:
            self.validation_rules.append(
                ValidationRule(
                    lambda x: x >= self.min_value,
                    f"Value must be greater than or equal to {self.min_value}",
                )
            )

        if self.max_value is not None:
            self.validation_rules.append(
                ValidationRule(
                    lambda x: x <= self.max_value,
                    f"Value must be less than or equal to {self.max_value}",
                )
            )


def _strip_optional(annotation: Any) -> tuple[Any, bool]:
    """Return ``(inner annotation, was_optional)`` for Optional/union annotations."""
    origin = get_origin(annotation)
    if origin not in (Union, types.UnionType):
        return annotation, False
    args = get_args(annotation)
    inner = [arg for arg in args if arg is not types.NoneType]
    if len(inner) == len(args):
        return annotation, False
    if len(inner) != 1:
        raise ValidationError(
            "Only Optional[T] unions are supported in schema builders; "
            f"got {annotation!r}. Use one concrete type."
        )
    return inner[0], True


def _field_type_for_annotation(annotation: Any, owner: str, field_name: str) -> FieldType:
    """Map one Python annotation to a GSAB field type."""
    if annotation is Any:
        return FieldType.JSON
    origin = get_origin(annotation)
    if annotation in (dict, list) or origin in (dict, list):
        return FieldType.JSON
    simple = {
        str: FieldType.STRING,
        int: FieldType.INTEGER,
        float: FieldType.FLOAT,
        bool: FieldType.BOOLEAN,
        datetime: FieldType.DATETIME,
        date: FieldType.DATE,
    }
    field_type = simple.get(annotation)
    if field_type is not None:
        return field_type
    raise ValidationError(
        f"Cannot map {owner}.{field_name} annotation {annotation!r} to a GSAB field type. "
        "Use str, int, float, bool, date, datetime, dict, list, Any, or Optional[T]."
    )


def _name_set(values: str | Iterable[str] | None, label: str) -> set[str]:
    """Normalize a field-name iterable, accepting one string as a convenience."""
    if values is None:
        return set()
    if isinstance(values, str):
        return {values} if values else set()
    try:
        names = set(values)
    except TypeError as e:
        raise ValidationError(f"{label} must be a field name or an iterable of field names.") from e
    if not all(isinstance(name, str) for name in names):
        raise ValidationError(f"{label} must contain only field-name strings.")
    return names


def _check_builder_names(
    names: list[str], primary_key: str | None, unique: set[str], encrypted: set[str], owner: str
) -> None:
    known = set(names)
    if primary_key and primary_key not in known:
        raise ValidationError(f"{owner} has no field for primary_key: {primary_key}.")
    for label, values in (("unique", unique), ("encrypted", encrypted)):
        unknown = sorted(values - known)
        if unknown:
            raise ValidationError(
                f"{owner} has no field(s) named in {label}: {', '.join(unknown)}."
            )


def _model_field_base(
    field_name: str,
    annotation: Any,
    owner: str,
    primary_key: str | None,
    unique_names: set[str],
    encrypted_names: set[str],
) -> tuple[dict[str, Any], bool]:
    annotation, optional = _strip_optional(annotation)
    return (
        {
            "field_type": _field_type_for_annotation(annotation, owner, field_name),
            "primary_key": field_name == primary_key,
            "unique": field_name in unique_names,
            "encrypted": field_name in encrypted_names,
        },
        optional,
    )


def _finish_model_schema(
    schema_cls: type["Schema"],
    owner: str,
    name: str | None,
    primary_key: str | None,
    unique_names: set[str],
    encrypted_names: set[str],
    built: list[Field],
) -> "Schema":
    names = [field.name for field in built]
    _check_builder_names(names, primary_key, unique_names, encrypted_names, owner)
    return schema_cls(name or owner, built)


def _dataclass_field(
    dc_field,
    hints: dict[str, Any],
    owner: str,
    primary_key: str | None,
    unique_names: set[str],
    encrypted_names: set[str],
) -> Field:
    base, optional = _model_field_base(
        dc_field.name,
        hints.get(dc_field.name, dc_field.type),
        owner,
        primary_key,
        unique_names,
        encrypted_names,
    )
    has_default = dc_field.default is not MISSING
    default = dc_field.default if has_default else None
    factory = getattr(dc_field, "default_factory", MISSING)
    default_factory = None
    if factory is not MISSING:
        has_default = True
        default_factory = factory
    return Field(
        dc_field.name,
        required=not optional and not has_default,
        default=default,
        default_factory=default_factory,
        **base,
    )


def _pydantic_required(info: Any) -> bool:
    is_required = getattr(info, "is_required", None)
    if callable(is_required):
        return bool(is_required())
    return bool(is_required) if is_required is not None else False


def _pydantic_defaults(info: Any, required_by_model: bool) -> tuple[Any, Any]:
    if required_by_model:
        return None, None
    factory = getattr(info, "default_factory", None)
    if factory is not None:
        return None, factory
    return getattr(info, "default", None), None


def _tighter_bound(current, value, comparator):
    return value if current is None else comparator(current, value)


def _pydantic_constraints(info: Any) -> dict[str, Any]:
    constraints = {
        "min_length": None,
        "max_length": None,
        "pattern": None,
        "min_value": None,
        "max_value": None,
        "validation_rules": [],
    }
    for meta in getattr(info, "metadata", []) or []:
        if (value := getattr(meta, "min_length", None)) is not None:
            constraints["min_length"] = _tighter_bound(constraints["min_length"], value, max)
        if (value := getattr(meta, "max_length", None)) is not None:
            constraints["max_length"] = _tighter_bound(constraints["max_length"], value, min)
        if (value := getattr(meta, "pattern", None)) is not None:
            constraints["pattern"] = value
        if (value := getattr(meta, "ge", None)) is not None:
            constraints["min_value"] = _tighter_bound(constraints["min_value"], value, max)
        if (value := getattr(meta, "gt", None)) is not None:
            constraints["validation_rules"].append(
                ValidationRule(
                    lambda x, bound=value: x > bound, f"Value must be greater than {value}"
                )
            )
        if (value := getattr(meta, "le", None)) is not None:
            constraints["max_value"] = _tighter_bound(constraints["max_value"], value, min)
        if (value := getattr(meta, "lt", None)) is not None:
            constraints["validation_rules"].append(
                ValidationRule(lambda x, bound=value: x < bound, f"Value must be less than {value}")
            )
    return constraints


def _pydantic_field(
    field_name: str,
    info: Any,
    owner: str,
    primary_key: str | None,
    unique_names: set[str],
    encrypted_names: set[str],
) -> Field:
    base, optional = _model_field_base(
        field_name,
        getattr(info, "annotation", Any),
        owner,
        primary_key,
        unique_names,
        encrypted_names,
    )
    required_by_model = _pydantic_required(info)
    default, default_factory = _pydantic_defaults(info, required_by_model)
    return Field(
        field_name,
        required=not optional and required_by_model,
        default=default,
        default_factory=default_factory,
        **base,
        **_pydantic_constraints(info),
    )


def _convert_string(value: Any) -> str:
    # Sheets has one number type; gviz sends 30 as 30.0, which reads as "30" everywhere else.
    return str(int(value) if isinstance(value, float) and value.is_integer() else value)


def _convert_integer(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("booleans are not integers")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        raise ValueError("floats are not integers")
    if isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
        return int(value.strip())
    raise ValueError("invalid integer")


def raise_hiding_secret(field: Field, problem: str, error: Exception) -> NoReturn:
    """Raise ``ValidationError``, leaving out the original error when the field is encrypted."""
    message = f"{problem} field '{field.name}'"
    if field.encrypted:
        raise ValidationError(f"{message}.") from None
    raise ValidationError(f"{message}: {error}") from error


def invalid_value(field: Field, value: Any) -> str:
    shown = "" if field.encrypted else f": {value}"
    return f"Invalid value for type {field.field_type}{shown}"


def _convert_float(value: Any) -> float:
    if isinstance(value, bool):
        raise ValueError("booleans are not floats")
    return float(value)


def _convert_boolean(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes"}:
            return True
        if normalized in {"false", "0", "no"}:
            return False
    raise ValueError("not a boolean")


def _convert_date(value: Any) -> date:
    if isinstance(value, datetime):
        raise ValueError("datetime is not a date")
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        gviz_value = _parse_gviz_date(value)
        if gviz_value is not None:
            return gviz_value.date() if isinstance(gviz_value, datetime) else gviz_value
        return date.fromisoformat(value)
    raise ValueError("Invalid date format")


def _convert_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        gviz_value = _parse_gviz_date(value)
        if gviz_value is not None:
            if isinstance(gviz_value, datetime):
                return gviz_value
            return datetime.combine(gviz_value, datetime.min.time())
        text = value[:-1] + "+00:00" if value.endswith("Z") else value
        return datetime.fromisoformat(text)
    raise ValueError("Invalid datetime format")


def _convert_json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


_CONVERTERS = {
    FieldType.STRING: _convert_string,
    FieldType.INTEGER: _convert_integer,
    FieldType.FLOAT: _convert_float,
    FieldType.BOOLEAN: _convert_boolean,
    FieldType.DATE: _convert_date,
    FieldType.DATETIME: _convert_datetime,
    FieldType.JSON: _convert_json,
}


_PRIMITIVE_CHECKS = {
    FieldType.INTEGER: lambda value: not isinstance(value, bool) and isinstance(value, int),
    FieldType.FLOAT: lambda value: not isinstance(value, bool) and isinstance(value, (int, float)),
    FieldType.BOOLEAN: lambda value: isinstance(value, bool),
    FieldType.STRING: lambda value: isinstance(value, str),
}


def _rule_errors(field: Field, value: Any) -> list[str]:
    errors = []
    for rule in field.validation_rules:
        try:
            if not rule.condition(value):
                errors.append(rule.error_message)
        except Exception as e:
            errors.append(rule.error_message if field.encrypted else f"Validation error: {e}")
    return errors


class Schema:
    """Defines the structure of a sheet."""

    def __init__(self, name: str, fields: list[Field]):
        self.name = name
        self.fields = fields
        self._validate_schema()
        self._field_map = {field.name: field for field in fields}
        pks = [field.name for field in fields if field.primary_key]
        self.primary_key: str | None = pks[0] if pks else None
        self.unique_fields: list[Field] = [field for field in fields if field.unique]

    @classmethod
    def from_dataclass(
        schema_cls: type["Schema"],
        cls: type,
        name: str | None = None,
        *,
        primary_key: str | None = None,
        unique: str | Iterable[str] = (),
        encrypted: str | Iterable[str] = (),
    ) -> "Schema":
        """Build a schema from a standard-library dataclass class."""
        if not isinstance(cls, type) or not is_dataclass(cls):
            raise ValidationError(
                "Schema.from_dataclass expects a class decorated with @dataclass."
            )
        owner = cls.__name__
        unique_names = _name_set(unique, "unique")
        encrypted_names = _name_set(encrypted, "encrypted")
        try:
            hints = get_type_hints(cls)
        except Exception:
            hints = {}
        built = [
            _dataclass_field(dc_field, hints, owner, primary_key, unique_names, encrypted_names)
            for dc_field in dataclass_fields(cls)
        ]
        return _finish_model_schema(
            schema_cls, owner, name, primary_key, unique_names, encrypted_names, built
        )

    @classmethod
    def from_pydantic(
        cls: type["Schema"],
        model_cls: type,
        name: str | None = None,
        *,
        primary_key: str | None = None,
        unique: str | Iterable[str] = (),
        encrypted: str | Iterable[str] = (),
    ) -> "Schema":
        """Build a schema from a Pydantic v2 model class, without importing pydantic."""
        model_fields = getattr(model_cls, "model_fields", None)
        if not isinstance(model_cls, type) or not isinstance(model_fields, dict):
            raise ValidationError(
                "Schema.from_pydantic expects a Pydantic v2 model class with model_fields."
            )
        owner = model_cls.__name__
        unique_names = _name_set(unique, "unique")
        encrypted_names = _name_set(encrypted, "encrypted")
        built = [
            _pydantic_field(field_name, info, owner, primary_key, unique_names, encrypted_names)
            for field_name, info in model_fields.items()
        ]
        return _finish_model_schema(
            cls, owner, name, primary_key, unique_names, encrypted_names, built
        )

    def _validate_schema(self) -> None:
        field_names = set()
        pks = []
        for field in self.fields:
            if field.name in field_names:
                raise ValidationError(f"Duplicate field name: {field.name}")
            field_names.add(field.name)
            if field.primary_key:
                pks.append(field.name)
        if len(pks) > 1:
            raise ValidationError(
                f"A schema can have at most one primary_key (got {pks}). "
                "Composite keys aren't supported — use a single key column."
            )

    def validate_value(self, field_name: str, value: Any) -> list[str]:
        """Validate one value against its field's type and constraints."""
        field = self._field_map.get(field_name)
        if not field:
            raise ValidationError(f"Unknown field: {field_name}")
        if value is None:
            if field.required and not field.has_default:
                return [f"Field {field_name} is required"]
            return []

        ft = field.field_type
        primitive_check = _PRIMITIVE_CHECKS.get(ft)
        if primitive_check is not None:
            if not primitive_check(value):
                return [invalid_value(field, value)]
        else:
            try:
                self._convert_value(value, field)
            except ValueError as e:
                return [str(e)]
        return _rule_errors(field, value)

    def _convert_value(self, value: Any, field: Field) -> Any:
        try:
            converter = _CONVERTERS.get(field.field_type)
            return converter(value) if converter else str(value)
        except Exception as e:
            raise ValidationError(invalid_value(field, value)) from (None if field.encrypted else e)

    def apply_defaults(self, data: dict[str, Any]) -> dict[str, Any]:
        """Return a copy of ``data`` with missing/None fields materialized from defaults."""
        out = dict(data)
        for field in self.fields:
            if out.get(field.name) is None and field.has_default:
                out[field.name] = field.resolve_default()
        return out

    def validate(self, data: dict[str, Any]) -> list[str]:
        """Validate a record against the schema (types + every field constraint)."""
        errors = []
        for field in self.fields:
            errors.extend(self.validate_value(field.name, data.get(field.name)))
        return errors

    def get_field(self, field_name: str) -> Field | None:
        """Return the named field, or None when absent."""
        return self._field_map.get(field_name)
