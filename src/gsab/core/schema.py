import json
import re
import types
from dataclasses import MISSING, dataclass, is_dataclass
from dataclasses import fields as dataclass_fields
from datetime import date, datetime
from enum import Enum
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    Optional,
    Set,
    Tuple,
    Type,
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


def _parse_gviz_date(value: str) -> Optional[date]:
    """Parse gviz's Date(...) literal (its month is 0-indexed) into date/datetime."""
    match = _GVIZ_DATE.fullmatch(value.strip())
    if not match:
        return None
    year, month, day, hour, minute, second, millisecond = match.groups()
    month_number = int(month) + 1  # JavaScript/gviz months are 0-indexed.
    if hour is None:
        return date(int(year), month_number, int(day))
    microsecond = int(millisecond or 0) * 1000
    return datetime(
        int(year), month_number, int(day), int(hour), int(minute), int(second), microsecond
    )


class FieldType(Enum):
    """Column data types.

    Values are converted and validated on every write and coerced back on read:
    ``INTEGER`` -> int, ``FLOAT`` -> float, ``BOOLEAN`` -> bool, ``DATE`` /
    ``DATETIME`` -> date/datetime, ``JSON`` -> parsed object, ``STRING`` -> str.
    ``ENCRYPTED`` is a legacy string type that implies ``encrypted=True``. A field
    with ``encrypted=True`` is sealed (Fernet) before it reaches the sheet.
    """

    STRING = "string"
    INTEGER = "integer"
    FLOAT = "float"
    BOOLEAN = "boolean"
    DATE = "date"
    DATETIME = "datetime"
    JSON = "json"
    ENCRYPTED = "encrypted"


@dataclass
class ValidationRule:
    """Defines a validation rule for a field."""

    condition: Callable[[Any], bool]
    error_message: str


@dataclass
class Field:
    """One column in a `Schema`.

    Args:
        name: the column header.
        field_type: a `FieldType`.
        required: reject writes that omit this field. Defaults to True, but a field
            with a `default` is treated as optional (the default fills it in).
        unique: enforce that values stay unique. Checked on `insert`/`upsert` with a
            read-check-write (Sheets has no DB-level constraint), so a duplicate raises
            `DuplicateKeyError`; concurrent writes of the same new value can still race.
        primary_key: mark this field as the table's key. Implies `required` and `unique`,
            and is the default key `upsert()` matches on. At most one per schema.
        default: value used when the field is omitted on insert; setting it also makes
            the field optional.
        min_length / max_length: string-length bounds.
        pattern: a regex the value must fully satisfy.
        min_value / max_value: numeric bounds.
        validation_rules: extra `ValidationRule` checks.
        encrypted: seal the value with Fernet before writing; requires an
            `encryption_key` on the `SheetManager`.
    """

    name: str
    field_type: FieldType
    required: bool = True
    unique: bool = False
    primary_key: bool = False
    default: Any = None
    default_factory: Optional[Callable[[], Any]] = None
    min_length: Optional[int] = None
    max_length: Optional[int] = None
    pattern: Optional[str] = None
    min_value: Optional[Union[int, float]] = None
    max_value: Optional[Union[int, float]] = None
    validation_rules: Optional[List[ValidationRule]] = None
    encrypted: bool = False

    def __post_init__(self):
        if self.primary_key:
            # A primary key is required and unique by definition.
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
        if self.default_factory is not None:
            try:
                return self.default_factory()
            except Exception as e:
                raise ValidationError(
                    f"Could not build the default for field '{self.name}': {e}"
                ) from e
        if isinstance(self.default, (dict, list, set)):
            return (
                json.loads(json.dumps(self.default))
                if isinstance(self.default, (dict, list))
                else set(self.default)
            )
        return self.default

    def _add_default_validations(self):
        """Add default validation rules based on field type and constraints."""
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


_UNION_ORIGINS = {Union}
if hasattr(types, "UnionType"):
    _UNION_ORIGINS.add(types.UnionType)
_NONE_TYPE = type(None)


def _strip_optional(annotation: Any) -> Tuple[Any, bool]:
    """Return ``(inner annotation, was_optional)`` for Optional/union annotations."""
    origin = get_origin(annotation)
    if origin not in _UNION_ORIGINS:
        return annotation, False
    args = get_args(annotation)
    inner = [arg for arg in args if arg is not _NONE_TYPE]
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


def _name_set(values: Union[str, Iterable[str], None], label: str) -> Set[str]:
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
    names: List[str], primary_key: Optional[str], unique: Set[str], encrypted: Set[str], owner: str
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


def _default_from_factory(factory: Callable[[], Any], owner: str, field_name: str) -> Any:
    try:
        return factory()
    except Exception as e:
        raise ValidationError(f"Could not build the default for {owner}.{field_name}: {e}") from e


class Schema:
    """Defines the structure of a sheet."""

    def __init__(self, name: str, fields: List[Field]):
        self.name = name
        self.fields = fields
        self._validate_schema()
        self._field_map = {field.name: field for field in fields}
        # The primary-key field name (or None), and every uniqueness-enforced field.
        pks = [field.name for field in fields if field.primary_key]
        self.primary_key: Optional[str] = pks[0] if pks else None
        self.unique_fields: List[Field] = [field for field in fields if field.unique]

    @classmethod
    def from_dataclass(
        schema_cls: Type["Schema"],
        cls: type,
        name: Optional[str] = None,
        *,
        primary_key: Optional[str] = None,
        unique: Union[str, Iterable[str]] = (),
        encrypted: Union[str, Iterable[str]] = (),
    ) -> "Schema":
        """Build a schema from a standard-library dataclass class.

        Type annotations map to field types: str, int, float, bool, date, datetime;
        dict, list and Any become JSON. Optional[T] is optional. A dataclass default
        (or default_factory) becomes the field default and makes it optional.

        Args:
            cls: a class decorated with ``@dataclass``.
            name: tab/schema name (defaults to the dataclass name).
            primary_key: field to mark as the primary key.
            unique: field name(s) to enforce as unique.
            encrypted: field name(s) to encrypt.

        Returns:
            A Schema with one Field per dataclass field, in declaration order.

        Raises:
            ValidationError: the class is not a dataclass, an annotation is unsupported,
                or primary_key/unique/encrypted names a missing field.
        """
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

        built = []
        for dc_field in dataclass_fields(cls):
            annotation = hints.get(dc_field.name, dc_field.type)
            annotation, optional = _strip_optional(annotation)
            field_type = _field_type_for_annotation(annotation, owner, dc_field.name)

            has_default = dc_field.default is not MISSING
            default = dc_field.default if has_default else None
            factory = getattr(dc_field, "default_factory", MISSING)
            default_factory = None
            if factory is not MISSING:
                has_default = True
                default_factory = factory
            built.append(
                Field(
                    dc_field.name,
                    field_type,
                    required=not optional and not has_default,
                    primary_key=dc_field.name == primary_key,
                    unique=dc_field.name in unique_names,
                    default=default,
                    default_factory=default_factory,
                    encrypted=dc_field.name in encrypted_names,
                )
            )
        names = [field.name for field in built]
        _check_builder_names(names, primary_key, unique_names, encrypted_names, owner)
        return schema_cls(name or owner, built)

    @classmethod
    def from_pydantic(
        cls: Type["Schema"],
        model_cls: type,
        name: Optional[str] = None,
        *,
        primary_key: Optional[str] = None,
        unique: Union[str, Iterable[str]] = (),
        encrypted: Union[str, Iterable[str]] = (),
    ) -> "Schema":
        """Build a schema from a Pydantic v2 model class, without importing pydantic.

        Uses the model's ``model_fields`` duck type. Types and defaults map the same way
        as ``from_dataclass``; field constraints in metadata (min_length, max_length,
        pattern, ge/gt/le/lt) are carried onto the GSAB fields.

        Args:
            model_cls: a Pydantic v2 BaseModel class (or a duck-typed equivalent).
            name: tab/schema name (defaults to the model name).
            primary_key: field to mark as the primary key.
            unique: field name(s) to enforce as unique.
            encrypted: field name(s) to encrypt.

        Returns:
            A Schema with one Field per model field.

        Raises:
            ValidationError: the class does not expose v2-style ``model_fields``, an
                annotation is unsupported, or primary_key/unique/encrypted is unknown.
        """
        model_fields = getattr(model_cls, "model_fields", None)
        if not isinstance(model_cls, type) or not isinstance(model_fields, dict):
            raise ValidationError(
                "Schema.from_pydantic expects a Pydantic v2 model class with model_fields."
            )
        owner = model_cls.__name__
        unique_names = _name_set(unique, "unique")
        encrypted_names = _name_set(encrypted, "encrypted")

        built = []
        for field_name, info in model_fields.items():
            annotation = getattr(info, "annotation", Any)
            annotation, optional = _strip_optional(annotation)
            field_type = _field_type_for_annotation(annotation, owner, field_name)

            is_required = getattr(info, "is_required", None)
            if callable(is_required):
                required_by_model = bool(is_required())
            else:
                required_by_model = bool(is_required) if is_required is not None else False
            default = None
            default_factory = None
            has_default = not required_by_model
            if has_default:
                factory = getattr(info, "default_factory", None)
                if factory is not None:
                    default_factory = factory
                else:
                    default = getattr(info, "default", None)

            min_length = max_length = None
            pattern = None
            min_value = max_value = None
            extra_rules: List[ValidationRule] = []
            for meta in getattr(info, "metadata", []) or []:
                value = getattr(meta, "min_length", None)
                if value is not None:
                    min_length = value if min_length is None else max(min_length, value)
                value = getattr(meta, "max_length", None)
                if value is not None:
                    max_length = value if max_length is None else min(max_length, value)
                value = getattr(meta, "pattern", None)
                if value is not None:
                    pattern = value
                ge_value = getattr(meta, "ge", None)
                if ge_value is not None:
                    min_value = ge_value if min_value is None else max(min_value, ge_value)
                gt_value = getattr(meta, "gt", None)
                if gt_value is not None:
                    extra_rules.append(
                        ValidationRule(
                            lambda x, bound=gt_value: x > bound,
                            f"Value must be greater than {gt_value}",
                        )
                    )
                le_value = getattr(meta, "le", None)
                if le_value is not None:
                    max_value = le_value if max_value is None else min(max_value, le_value)
                lt_value = getattr(meta, "lt", None)
                if lt_value is not None:
                    extra_rules.append(
                        ValidationRule(
                            lambda x, bound=lt_value: x < bound,
                            f"Value must be less than {lt_value}",
                        )
                    )

            built.append(
                Field(
                    field_name,
                    field_type,
                    required=not optional and required_by_model,
                    primary_key=field_name == primary_key,
                    unique=field_name in unique_names,
                    default=default,
                    default_factory=default_factory,
                    min_length=min_length,
                    max_length=max_length,
                    pattern=pattern,
                    min_value=min_value,
                    max_value=max_value,
                    validation_rules=extra_rules,
                    encrypted=field_name in encrypted_names,
                )
            )
        names = [field.name for field in built]
        _check_builder_names(names, primary_key, unique_names, encrypted_names, owner)
        return cls(name or owner, built)

    def _validate_schema(self) -> None:
        """Validate schema definition."""
        field_names = set()
        pks = []
        for field in self.fields:
            if field.name in field_names:
                raise ValueError(f"Duplicate field name: {field.name}")
            field_names.add(field.name)
            if field.primary_key:
                pks.append(field.name)
        if len(pks) > 1:
            raise ValueError(
                f"A schema can have at most one primary_key (got {pks}). "
                "Composite keys aren't supported — use a single key column."
            )

    def validate_value(self, field_name: str, value: Any) -> List[str]:
        """Validate one value against its field's type and constraints.

        Checks the type, then every constraint on the field — ``min_value`` /
        ``max_value``, ``min_length`` / ``max_length``, ``pattern`` and any custom
        ``validation_rules`` (all carried as the field's ``validation_rules``).

        Args:
            field_name: Name of the field.
            value: Value to validate.

        Returns:
            List of validation error messages (empty if valid).
        """
        field = self._field_map.get(field_name)
        if not field:
            raise ValueError(f"Unknown field: {field_name}")

        # Missing / explicit None — required unless a default fills it on write.
        if value is None:
            if field.required and not field.has_default:
                return [f"Field {field_name} is required"]
            return []

        ft = field.field_type
        # Type checks: a bool is not a number, a number is not a bool, etc.
        if ft == FieldType.INTEGER:
            if isinstance(value, bool) or not isinstance(value, int):
                return [f"Invalid value for type {ft}: {value}"]
        elif ft == FieldType.FLOAT:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return [f"Invalid value for type {ft}: {value}"]
        elif ft == FieldType.BOOLEAN:
            if not isinstance(value, bool):
                return [f"Invalid value for type {ft}: {value}"]
        elif ft == FieldType.STRING:
            if not isinstance(value, str):
                return [f"Invalid value for type {ft}: {value}"]
        else:
            # DATE / DATETIME / JSON / ENCRYPTED — validate by coercion.
            try:
                self._convert_value(value, ft)
            except ValueError as e:
                return [str(e)]

        # Constraint + custom rules (min/max, lengths, pattern, validation_rules).
        errors = []
        for rule in field.validation_rules:
            try:
                if not rule.condition(value):
                    errors.append(rule.error_message)
            except Exception as e:
                errors.append(f"Validation error: {str(e)}")
        return errors

    def _convert_value(self, value: Any, field_type: FieldType) -> Any:
        """Convert and validate value type."""
        try:
            if field_type == FieldType.INTEGER:
                if isinstance(value, bool):
                    raise ValueError("booleans are not integers")
                if isinstance(value, int):
                    return value
                if isinstance(value, float):
                    raise ValueError("floats are not integers")
                if isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
                    return int(value.strip())
                raise ValueError("invalid integer")
            elif field_type == FieldType.FLOAT:
                if isinstance(value, bool):
                    raise ValueError("booleans are not floats")
                return float(value)
            elif field_type == FieldType.BOOLEAN:
                if isinstance(value, bool):
                    return value
                if isinstance(value, str):
                    normalized = value.strip().lower()
                    if normalized in {"true", "1", "yes"}:
                        return True
                    if normalized in {"false", "0", "no"}:
                        return False
                raise ValidationError(f"Invalid value for type {field_type}: {value}")
            elif field_type == FieldType.DATE:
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
            elif field_type == FieldType.DATETIME:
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
            elif field_type == FieldType.JSON:
                # Decode a stored JSON string back to an object; pass objects through.
                return json.loads(value) if isinstance(value, str) else value
            else:
                return str(value)
        except ValidationError:
            raise
        except Exception as e:
            raise ValidationError(f"Invalid value for type {field_type}: {value}") from e

    def apply_defaults(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Return a copy of ``data`` with missing/None fields materialized from defaults."""
        out = dict(data)
        for field in self.fields:
            if out.get(field.name) is None and field.has_default:
                out[field.name] = field.resolve_default()
        return out

    def validate(self, data: Dict[str, Any]) -> List[str]:
        """Validate a record against the schema (types + every field constraint).

        A field with a `default` is optional — the default fills it on write, so
        its absence is never an error.

        Args:
            data: Dictionary of field values to validate.

        Returns:
            List of validation error messages (empty if valid).
        """
        errors = []
        for field in self.fields:
            errors.extend(self.validate_value(field.name, data.get(field.name)))
        return errors

    def get_field(self, field_name: str) -> Optional[Field]:
        """
        Get field by name.

        Args:
            field_name: Name of the field to retrieve

        Returns:
            Field object if found, None otherwise
        """
        return self._field_map.get(field_name)
