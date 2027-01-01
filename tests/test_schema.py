import traceback
from dataclasses import dataclass
from dataclasses import field as dc_field
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from gsab import Field, FieldType, Schema, ValidationRule
from gsab.core._rows import encode_cell
from gsab.exceptions import ValidationError


def test_primary_key_constraints_and_schema_level_validation():
    schema = Schema("t", [Field("id", FieldType.INTEGER, primary_key=True)])
    assert schema.primary_key == "id"
    assert schema.get_field("id").required is True
    assert schema.get_field("id").unique is True
    assert [field.name for field in schema.unique_fields] == ["id"]
    with pytest.raises(ValueError, match="at most one primary_key"):
        Schema(
            "t",
            [
                Field("a", FieldType.INTEGER, primary_key=True),
                Field("b", FieldType.INTEGER, primary_key=True),
            ],
        )
    with pytest.raises(ValueError, match="Duplicate field"):
        Schema("t", [Field("a", FieldType.INTEGER), Field("a", FieldType.INTEGER)])


def test_field_flags_rules_and_defaults_are_independent_per_record():
    assert Field("ssn", FieldType.ENCRYPTED).encrypted is True
    caller_rules = [ValidationRule(lambda value: True, "never fails")]
    field = Field("name", FieldType.STRING, min_length=2, validation_rules=caller_rules)
    assert len(caller_rules) == 1
    assert len(field.validation_rules) == 2

    schema = Schema(
        "t",
        [
            Field("plan", FieldType.STRING, default="free"),
            Field("payload", FieldType.JSON, required=False, default={"a": []}),
            Field("items", FieldType.JSON, required=False, default_factory=list),
        ],
    )
    assert schema.validate({}) == []
    first = schema.get_field("payload").resolve_default()
    second = schema.get_field("payload").resolve_default()
    assert first == second == {"a": []}
    assert first is not second and first["a"] is not second["a"]
    assert schema.get_field("items").resolve_default() == []


def test_json_default_may_hold_a_date():
    default = {"since": date(2026, 1, 1)}
    schema = Schema("t", [Field("meta", FieldType.JSON, default=default)])
    assert schema.apply_defaults({}) == {"meta": default}


def test_schema_mistakes_raise_gsab_errors():
    field = Field("a", FieldType.INTEGER)
    with pytest.raises(ValidationError, match="Duplicate field"):
        Schema("t", [field, field])
    with pytest.raises(ValidationError, match="at most one primary_key"):
        Schema("t", [Field(name, FieldType.STRING, primary_key=True) for name in "ab"])
    with pytest.raises(ValidationError, match="Unknown field"):
        Schema("t", [field]).validate_value("b", 1)


@pytest.mark.parametrize(
    "field,value,valid",
    [
        (Field("age", FieldType.INTEGER, min_value=0, max_value=150), 30, True),
        (Field("age", FieldType.INTEGER, min_value=0, max_value=150), 200, False),
        (Field("age", FieldType.INTEGER, min_value=0), -5, False),
        (Field("age", FieldType.INTEGER), True, False),
        (Field("age", FieldType.INTEGER), 3.9, False),
        (Field("name", FieldType.STRING, min_length=2, max_length=5), "ok", True),
        (Field("name", FieldType.STRING, min_length=2, max_length=5), "x", False),
        (Field("name", FieldType.STRING, min_length=2, max_length=5), "toolong", False),
        (Field("email", FieldType.STRING, pattern=r"[^@]+@[^@]+\.[^@]+"), "a@b.io", True),
        (Field("email", FieldType.STRING, pattern=r"[^@]+@[^@]+\.[^@]+"), "nope", False),
        (Field("code", FieldType.STRING, pattern=r"abc"), "abc", True),
        (Field("code", FieldType.STRING, pattern=r"abc"), "abc trailing", False),
    ],
)
def test_field_type_and_constraint_validation(field, value, valid):
    schema = Schema("t", [field])
    assert (schema.validate_value(field.name, value) == []) is valid


def test_custom_validation_rules_and_unknown_field():
    schema = Schema(
        "t",
        [
            Field(
                "rank",
                FieldType.INTEGER,
                validation_rules=[ValidationRule(lambda x: x % 2 == 0, "even")],
            )
        ],
    )
    assert schema.validate({"rank": 2}) == []
    assert schema.validate({"rank": 3}) == ["even"]
    with pytest.raises(ValueError):
        schema.validate_value("missing", 1)


@pytest.mark.parametrize(
    "raw,expected",
    [
        (True, True),
        (False, False),
        ("true", True),
        ("TRUE", True),
        (" 1 ", True),
        ("yes", True),
        ("false", False),
        ("FALSE", False),
        (" 0 ", False),
        ("no", False),
    ],
)
def test_boolean_conversion_accepts_only_explicit_values(raw, expected):
    schema = Schema("t", [Field("flag", FieldType.BOOLEAN, required=False)])
    assert schema._convert_value(raw, Field("x", FieldType.BOOLEAN)) is expected


@pytest.mark.parametrize("raw", ["2", "truthy", "", None, 1])
def test_boolean_conversion_rejects_ambiguous_values(raw):
    schema = Schema("t", [Field("flag", FieldType.BOOLEAN, required=False)])
    with pytest.raises(ValidationError):
        schema._convert_value(raw, Field("x", FieldType.BOOLEAN))


def test_integer_float_date_datetime_and_json_conversion_edges():
    schema = Schema("t", [Field("n", FieldType.INTEGER, required=False)])
    assert schema._convert_value("42", Field("x", FieldType.INTEGER)) == 42
    for value in (3.9, 3.0, True):
        with pytest.raises(ValueError):
            schema._convert_value(value, Field("x", FieldType.INTEGER))
    assert schema._convert_value("1.5", Field("x", FieldType.FLOAT)) == 1.5
    with pytest.raises(ValueError):
        schema._convert_value(datetime(2024, 1, 2, 3, 4, 5), Field("x", FieldType.DATE))
    assert schema._convert_value("2024-01-02", Field("x", FieldType.DATE)) == date(2024, 1, 2)
    assert schema._convert_value("Date(2024,0,2)", Field("x", FieldType.DATE)) == date(2024, 1, 2)
    assert schema._convert_value(
        "Date(2024,10,3,4,5,6)", Field("x", FieldType.DATETIME)
    ) == datetime(2024, 11, 3, 4, 5, 6)
    assert schema._convert_value(
        "2024-01-02T03:04:05Z", Field("x", FieldType.DATETIME)
    ).isoformat() == ("2024-01-02T03:04:05+00:00")
    assert schema._convert_value('{"a": 1}', Field("x", FieldType.JSON)) == {"a": 1}
    assert schema._convert_value({"a": 1}, Field("x", FieldType.JSON)) == {"a": 1}


def test_schema_from_dataclass_maps_types_defaults_optional_and_flags():
    @dataclass
    class User:
        id: int
        name: str
        active: bool
        score: float
        born: date
        seen_at: datetime
        payload: dict
        tags: list
        anything: Any
        age: int | None = None
        plan: str = "free"
        events: list = dc_field(default_factory=list)

    schema = Schema.from_dataclass(User, primary_key="id", unique=("name",), encrypted=("payload",))
    fields = {field.name: field for field in schema.fields}
    expected = {
        "id": FieldType.INTEGER,
        "name": FieldType.STRING,
        "active": FieldType.BOOLEAN,
        "score": FieldType.FLOAT,
        "born": FieldType.DATE,
        "seen_at": FieldType.DATETIME,
        "payload": FieldType.JSON,
        "tags": FieldType.JSON,
        "anything": FieldType.JSON,
        "age": FieldType.INTEGER,
        "plan": FieldType.STRING,
        "events": FieldType.JSON,
    }
    assert schema.name == "User"
    assert schema.primary_key == "id"
    assert {name: field.field_type for name, field in fields.items()} == expected
    assert fields["name"].unique is True
    assert fields["payload"].encrypted is True
    assert fields["age"].required is False
    assert fields["plan"].default == "free"
    assert fields["events"].default_factory is list
    assert fields["events"].resolve_default() == []


def test_schema_from_dataclass_rejects_bad_models_types_and_names():
    @dataclass
    class Item:
        id: int
        mystery: complex

    for args in ((Item,), (dict,)):
        with pytest.raises(ValidationError):
            Schema.from_dataclass(*args)

    @dataclass
    class OnlyId:
        id: int

    assert Schema.from_dataclass(OnlyId, name="items", primary_key="id").name == "items"
    for kwargs in ({"primary_key": "missing"}, {"unique": "missing"}, {"encrypted": "missing"}):
        with pytest.raises(ValidationError):
            Schema.from_dataclass(OnlyId, **kwargs)


class StubFieldInfo:
    def __init__(self, annotation, required=True, default=None, default_factory=None, metadata=()):
        self.annotation = annotation
        self._required = required
        self.default = default
        self.default_factory = default_factory
        self.metadata = list(metadata)

    def is_required(self):
        return self._required


class DuckUser:
    model_fields = {
        "id": StubFieldInfo(int),
        "name": StubFieldInfo(str, metadata=(SimpleNamespace(min_length=2, max_length=30),)),
        "age": StubFieldInfo(int | None, required=False, metadata=(SimpleNamespace(ge=0, lt=130),)),
        "code": StubFieldInfo(
            str, required=False, default="xx", metadata=(SimpleNamespace(pattern=r"[a-z]+"),)
        ),
    }


def assert_pydantic_shape(schema):
    fields = {field.name: field for field in schema.fields}
    assert schema.primary_key == "id"
    assert (fields["name"].min_length, fields["name"].max_length) == (2, 30)
    assert fields["age"].required is False
    assert fields["age"].min_value == 0
    assert fields["age"].max_value is None
    assert schema.validate_value("age", 129) == []
    assert schema.validate_value("age", 130) != []
    assert fields["code"].default == "xx"
    assert fields["code"].pattern == r"[a-z]+"


def test_schema_from_pydantic_duck_typed_model_needs_no_dependency():
    assert_pydantic_shape(Schema.from_pydantic(DuckUser, primary_key="id"))
    with pytest.raises(ValidationError):
        Schema.from_pydantic(dict)


def test_schema_from_pydantic_real_model_when_installed():
    pydantic = pytest.importorskip("pydantic")

    class ApiUser(pydantic.BaseModel):
        id: int
        name: str = pydantic.Field(min_length=2, max_length=30)
        age: int | None = pydantic.Field(default=None, ge=0, lt=130)
        code: str = pydantic.Field(default="xx", pattern=r"[a-z]+")

    schema = Schema.from_pydantic(ApiUser, primary_key="id", unique=("name",))
    assert_pydantic_shape(schema)
    assert schema.get_field("name").unique is True


def test_a_rule_that_raises_hides_only_encrypted_values():
    rule = ValidationRule(int, "digits only")
    plain = Field("pin", FieldType.STRING, validation_rules=[rule])
    hidden = Field("pin", FieldType.STRING, validation_rules=[rule], encrypted=True)
    assert "s3cret" in Schema("t", [plain]).validate({"pin": "s3cret"})[0]
    assert Schema("t", [hidden]).validate({"pin": "s3cret"}) == ["digits only"]


class Broken:
    def __str__(self):
        raise ValueError("s3cret")

    def __deepcopy__(self, memo):
        raise ValueError("s3cret")


@pytest.mark.parametrize(
    "options, value",
    [
        ({"default_factory": lambda: int("s3cret")}, None),
        ({"default": Broken()}, None),
        ({}, {"pin": Broken()}),
    ],
)
def test_a_value_that_cannot_be_built_or_stored_is_hidden_only_when_encrypted(options, value):
    def shown(encrypted):
        field = Field("pin", FieldType.JSON, encrypted=encrypted, **options)
        with pytest.raises(ValidationError, match="field 'pin'") as caught:
            encode_cell(Schema("t", [field]), None, field, value)
        return "".join(traceback.format_exception(caught.type, caught.value, caught.tb))

    assert "ValueError" in shown(False) and "s3cret" in shown(False)
    assert "ValueError" not in shown(True) and "s3cret" not in shown(True)
