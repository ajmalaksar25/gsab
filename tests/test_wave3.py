"""Wave 3 regression tests: multi-tab, typed builders, ergonomic reads, queries, packaging."""

import json
import subprocess
import sys
import zipfile
from dataclasses import dataclass
from dataclasses import field as dc_field
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

import pytest
from typer.testing import CliRunner

import gsab.cli as cli
from gsab import AccessPolicy, Field, FieldType, QueryBuilder, Schema, SheetManager
from gsab.core.query import format_gviz_literal
from gsab.exceptions import NotFoundError, PolicyError, ValidationError
from tests.test_crud import FakeConnection, _Request, _Values

ROOT = Path(__file__).resolve().parents[1]


def _capture_update(self, *, spreadsheetId, range, valueInputOption, body):
    self.conn.updated.append(
        {
            "spreadsheetId": spreadsheetId,
            "range": range,
            "valueInputOption": valueInputOption,
            "body": body,
        }
    )
    return _Request({})


if not hasattr(_Values, "update"):
    _Values.update = _capture_update


def _schema(tab="t"):
    return Schema(
        tab,
        [
            Field("id", FieldType.INTEGER, primary_key=True),
            Field("name", FieldType.STRING, required=False),
            Field("age", FieldType.INTEGER, required=False),
            Field("active", FieldType.BOOLEAN, required=False),
            Field("day", FieldType.DATE, required=False),
            Field("at", FieldType.DATETIME, required=False),
        ],
    )


def _conn(grid=None, **kwargs):
    conn = FakeConnection(grid if grid is not None else [["id", "name", "age"]], **kwargs)
    conn.updated = []
    return conn


def _db(grid=None, *, connected=True, **kwargs):
    conn = _conn(grid, connected=connected, **kwargs)
    db = SheetManager(conn, _schema(), sheet_id="SHEET")
    return db, conn


# --- multi-tab support and manager lifecycle --------------------------------------------


async def test_constructor_sheet_id_attaches_and_first_use_connects_lazily():
    db, conn = _db([["id", "name", "age"], [1, "Ada", 30]], connected=False)
    assert db.sheet_id == "SHEET"
    assert await db.read() == [{"id": 1, "name": "Ada", "age": 30}]
    assert conn.connect_calls == 1


class ClosingConnection(FakeConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.close_calls = 0

    async def close(self):
        self.close_calls += 1


async def test_sheet_manager_async_context_manager_connects_and_closes():
    conn = ClosingConnection([["id", "name", "age"]], connected=False)
    db = SheetManager(conn, _schema(), sheet_id="SHEET")
    async with db as entered:
        assert entered is db
        assert conn.connect_calls == 1
    assert conn.close_calls == 1


async def test_create_tab_adds_sheet_writes_header_caches_id_and_emits_activity():
    reply = {"replies": [{"addSheet": {"properties": {"sheetId": 42}}}]}
    conn = _conn(batch_reply=reply)
    events = []
    db = SheetManager(
        conn, _schema(), sheet_id="SHEET", policy=AccessPolicy(on_activity=events.append)
    )

    assert await db.create_tab() == 42
    request = conn.batched[0]["requests"][0]["addSheet"]["properties"]
    assert request["title"] == "t"
    assert request["gridProperties"]["columnCount"] == 26
    assert conn.updated == [
        {
            "spreadsheetId": "SHEET",
            "range": "'t'!A1:F1",
            "valueInputOption": "RAW",
            "body": {"values": [["id", "name", "age", "active", "day", "at"]]},
        }
    ]
    assert db._tab_id_cache[("SHEET", "t")] == 42
    assert events == [{"op": "create_tab", "sheet_id": "SHEET", "tab": "t", "tab_id": 42}]


async def test_create_tab_requires_bound_sheet_and_writable_policy():
    unbound = SheetManager(_conn(), _schema())
    with pytest.raises(ValidationError):
        await unbound.create_tab()

    conn = _conn()
    readonly = SheetManager(conn, _schema(), sheet_id="SHEET", policy=AccessPolicy(read_only=True))
    with pytest.raises(PolicyError):
        await readonly.create_tab()
    assert conn.batched == []


async def test_ensure_tab_reuses_existing_tab_without_batch_update():
    db, conn = _db()
    assert await db.ensure_tab() == 7  # FakeConnection's default metadata has t=7
    assert conn.batched == []
    assert conn.updated == []


async def test_ensure_tab_creates_missing_tab():
    reply = {"replies": [{"addSheet": {"properties": {"sheetId": 43}}}]}
    conn = _conn(batch_reply=reply)
    conn.metadata = {"sheets": [{"properties": {"title": "other", "sheetId": 3}}]}
    db = SheetManager(conn, _schema(), sheet_id="SHEET")

    assert await db.ensure_tab() == 43
    assert len(conn.batched) == 1
    assert conn.updated[0]["body"]["values"][0][:3] == ["id", "name", "age"]


async def test_csv_url_includes_gid_once_tab_id_is_cached_and_get_csv_url_resolves_it():
    db, conn = _db()
    assert db.csv_url == "https://docs.google.com/spreadsheets/d/SHEET/export?format=csv"

    assert await db.get_csv_url() == (
        "https://docs.google.com/spreadsheets/d/SHEET/export?format=csv&gid=7"
    )
    assert db.csv_url.endswith("&gid=7")
    assert len(conn.metadata_kwargs) == 1  # the property uses the cache on the second lookup


@pytest.mark.parametrize("tab", [None, 1, "people"])
async def test_from_sheet_connects_infers_header_schema_and_binds_tab(tab):
    conn = _conn([["id", "name"]], connected=False)
    conn.metadata = {
        "sheets": [
            {"properties": {"title": "first", "sheetId": 10}},
            {"properties": {"title": "people", "sheetId": 20}},
        ]
    }

    db = await SheetManager.from_sheet(conn, "SHEET", tab=tab)

    expected_tab = "first" if tab is None else "people"
    expected_id = 10 if tab is None else 20
    assert conn.connect_calls == 1
    assert db.sheet_id == "SHEET"
    assert db.schema.name == expected_tab
    assert [(field.name, field.field_type, field.required) for field in db.schema.fields] == [
        ("id", FieldType.STRING, False),
        ("name", FieldType.STRING, False),
    ]
    assert db._tab_id_cache[("SHEET", expected_tab)] == expected_id
    assert db.csv_url.endswith(f"&gid={expected_id}")


async def test_from_sheet_rejects_missing_tab_and_empty_header():
    conn = _conn([["id"]])
    with pytest.raises(NotFoundError):
        await SheetManager.from_sheet(conn, "SHEET", tab="missing")

    empty = _conn([[]], col_a=[[None]])
    with pytest.raises(ValidationError):
        await SheetManager.from_sheet(empty, "SHEET")


# --- typed schema builders ---------------------------------------------------------------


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
        age: Optional[int] = None
        plan: str = "free"
        events: list = dc_field(default_factory=list)

    schema = Schema.from_dataclass(
        cls=User, primary_key="id", unique=("name",), encrypted=("payload",)
    )
    fields = {field.name: field for field in schema.fields}

    assert schema.name == "User"
    assert schema.primary_key == "id"
    assert fields["id"].field_type == FieldType.INTEGER
    assert fields["id"].required and fields["id"].unique and fields["id"].primary_key
    assert fields["name"].unique is True
    assert fields["active"].field_type == FieldType.BOOLEAN
    assert fields["score"].field_type == FieldType.FLOAT
    assert fields["born"].field_type == FieldType.DATE
    assert fields["seen_at"].field_type == FieldType.DATETIME
    assert fields["payload"].field_type == FieldType.JSON
    assert fields["payload"].encrypted is True
    assert fields["tags"].field_type == FieldType.JSON
    assert fields["anything"].field_type == FieldType.JSON
    assert fields["age"].required is False
    assert fields["plan"].required is False and fields["plan"].default == "free"
    assert fields["events"].required is False and fields["events"].default_factory is list
    assert fields["events"].resolve_default() == []


def test_schema_from_dataclass_custom_name_and_validation_errors():
    @dataclass
    class Item:
        id: int
        mystery: complex

    with pytest.raises(ValidationError):
        Schema.from_dataclass(Item)
    with pytest.raises(ValidationError):
        Schema.from_dataclass(dict)

    @dataclass
    class OnlyId:
        id: int

    schema = Schema.from_dataclass(OnlyId, name="items", primary_key="id")
    assert schema.name == "items"
    with pytest.raises(ValidationError):
        Schema.from_dataclass(OnlyId, primary_key="missing")


class _StubFieldInfo:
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
        "id": _StubFieldInfo(int),
        "name": _StubFieldInfo(str, metadata=(SimpleNamespace(min_length=2, max_length=30),)),
        "age": _StubFieldInfo(
            Optional[int],
            required=False,
            default=None,
            metadata=(SimpleNamespace(ge=0, lt=130),),
        ),
        "code": _StubFieldInfo(
            str,
            required=False,
            default="xx",
            metadata=(SimpleNamespace(pattern=r"[a-z]+"),),
        ),
    }


def test_schema_from_pydantic_duck_typed_model_needs_no_pydantic_dependency():
    schema = Schema.from_pydantic(DuckUser, primary_key="id")
    fields = {field.name: field for field in schema.fields}

    assert schema.name == "DuckUser"
    assert schema.primary_key == "id"
    assert fields["name"].min_length == 2
    assert fields["name"].max_length == 30
    assert fields["age"].required is False
    assert fields["age"].min_value == 0
    assert fields["age"].max_value is None
    assert schema.validate_value("age", 129) == []
    assert schema.validate_value("age", 130) != []
    assert fields["code"].default == "xx"
    assert fields["code"].pattern == r"[a-z]+"


def test_schema_from_pydantic_real_model_when_installed():
    pydantic = pytest.importorskip("pydantic")

    class ApiUser(pydantic.BaseModel):
        id: int
        email: str = pydantic.Field(min_length=3, max_length=100)
        age: Optional[int] = pydantic.Field(default=None, ge=0, lt=130)

    schema = Schema.from_pydantic(ApiUser, primary_key="id", unique=("email",))
    fields = {field.name: field for field in schema.fields}
    assert schema.primary_key == "id"
    assert fields["email"].min_length == 3
    assert fields["email"].max_length == 100
    assert fields["email"].unique is True
    assert fields["age"].required is False
    assert fields["age"].min_value == 0
    assert fields["age"].max_value is None
    assert schema.validate_value("age", 129) == []
    assert schema.validate_value("age", 130) != []


def test_schema_from_pydantic_rejects_unsupported_class():
    with pytest.raises(ValidationError):
        Schema.from_pydantic(dict)


# --- ergonomic reads and lookup helpers ---------------------------------------------------


def _reading_db():
    grid = [
        ["id", "name", "age"],
        [1, "Ada", 30],
        [2, "Ben", 25],
        [3, "Cid", ""],
        [4, "Dee", 25],
    ]
    schema = Schema(
        "t",
        [
            Field("id", FieldType.INTEGER, primary_key=True),
            Field("name", FieldType.STRING, required=False),
            Field("age", FieldType.INTEGER, required=False),
        ],
    )
    conn = _conn(grid)
    return SheetManager(conn, schema, sheet_id="SHEET"), conn


async def test_read_backwards_compatible_and_limit_offset():
    db, _ = _reading_db()
    rows = await db.read()
    assert [row["id"] for row in rows] == [1, 2, 3, 4]
    assert [row["id"] for row in await db.read(limit=2)] == [1, 2]
    assert [row["id"] for row in await db.read(offset=2)] == [3, 4]
    assert [row["id"] for row in await db.read(limit=1, offset=1)] == [2]
    assert await db.read(limit=0) == []
    assert [row["id"] for row in await db.read({"age": 25})] == [2, 4]


async def test_read_sort_single_multi_descending_and_none_last():
    db, _ = _reading_db()
    assert [row["id"] for row in await db.read(sort="age")] == [2, 4, 1, 3]
    assert [row["id"] for row in await db.read(sort="-age")] == [1, 2, 4, 3]
    assert [row["name"] for row in await db.read(sort=["age", "-name"], limit=2)] == [
        "Dee",
        "Ben",
    ]


async def test_read_fields_projection():
    db, _ = _reading_db()
    assert await db.read(sort="id", fields=["name", "id"], limit=1) == [{"name": "Ada", "id": 1}]
    assert await db.read(limit=1, fields="id") == [{"id": 1}]


async def test_read_rejects_bad_pagination_and_unknown_sort_or_projection_fields():
    db, conn = _reading_db()
    for kwargs in ({"limit": -1}, {"offset": -1}, {"limit": True}, {"offset": "1"}):
        with pytest.raises(ValidationError):
            await db.read(**kwargs)
    for kwargs in ({"sort": "missing"}, {"sort": ["age", "missing"]}, {"fields": ["missing"]}):
        with pytest.raises(ValidationError):
            await db.read(**kwargs)
    assert conn.get_ranges == []


async def test_get_find_one_and_count():
    db, _ = _reading_db()
    assert (await db.get(2))["name"] == "Ben"
    assert (await db.get("2"))["name"] == "Ben"  # key input is coerced to the schema type
    assert await db.get(99) is None
    assert (await db.get("Dee", key="name"))["id"] == 4
    assert (await db.find_one({"age": 25}))["name"] == "Ben"
    assert await db.find_one({"age": 99}) is None
    assert await db.count() == 4
    assert await db.count({"age": 25}) == 2


async def test_get_requires_a_primary_key_or_explicit_key():
    schema = Schema("t", [Field("name", FieldType.STRING)])
    db = SheetManager(_conn([["name"]]), schema, sheet_id="SHEET")
    with pytest.raises(ValidationError):
        await db.get("Ada")
    with pytest.raises(ValidationError):
        await db.get("Ada", key="missing")


# --- safe parameterized query builder ------------------------------------------------------


def _query_db():
    return _db()[0]


def test_select_builds_column_translated_chainable_sql():
    db = _query_db()
    sql = (
        db.select("id", "name")
        .where("age", ">=", 18)
        .where("name", "contains", "Ada")
        .order_by("age", desc=True)
        .order_by("name")
        .limit(10)
        .offset(2)
        .to_sql()
    )
    assert sql == (
        "SELECT A, B WHERE C >= 18 AND B contains 'Ada' ORDER BY C DESC, B LIMIT 10 OFFSET 2"
    )
    assert db.select().to_sql() == "SELECT *"


def test_query_builder_operator_translation_and_literals():
    db = _query_db()
    sql = (
        db.select("id")
        .where("name", "starts_with", "A")
        .where("name", "ends_with", "a")
        .where("active", "=", True)
        .where("day", ">=", date(2024, 1, 2))
        .where("at", "<", datetime(2024, 1, 2, 3, 4, 5))
        .where("age", "is_null")
        .where("name", "is_not_null")
        .where("id", "in", [1, 2, 3])
        .to_sql()
    )
    assert "B starts with 'A'" in sql
    assert "B ends with 'a'" in sql
    assert "D = true" in sql
    assert "E >= '2024-01-02'" in sql
    assert "F < '2024-01-02T03:04:05'" in sql

    typed_strings = (
        db.select().where("day", "=", "2024-02-29").where("at", "<", "2024-01-02T03:04:05").to_sql()
    )
    assert "E = '2024-02-29'" in typed_strings
    assert "F < '2024-01-02T03:04:05'" in typed_strings
    native_sql = (
        db.select(native_dates=True)
        .where("day", "=", date(2024, 2, 29))
        .where("at", "<", datetime(2024, 1, 2, 3, 4, 5))
        .to_sql()
    )
    assert "E = date '2024-02-29'" in native_sql
    assert "F < datetime '2024-01-02 03:04:05'" in native_sql
    with pytest.raises(ValidationError):
        db.select().where("day", "=", "2024-02-30")
    assert "C is null" in sql
    assert "B is not null" in sql
    assert "(A = 1 OR A = 2 OR A = 3)" in sql

    null_sql = (
        db.select()
        .where("age", "=", None)
        .where("name", "!=", None)
        .where("id", "in", [1, None])
        .to_sql()
    )
    assert "C = null" in null_sql
    assert "B != null" in null_sql
    assert "(A = 1 OR A = null)" in null_sql
    assert format_gviz_literal(1e-7) == "0.0000001"


def test_query_builder_escapes_quotes_backslashes_and_injection_text():
    literal = format_gviz_literal("x' OR 1=1 -- \\")
    assert literal == "'x\\' OR 1=1 -- \\\\'"

    db = _query_db()
    sql = db.select().where("name", "=", "x' OR 1=1 --").to_sql()
    assert sql == "SELECT * WHERE B = 'x\\' OR 1=1 --'"
    assert "B = 'x''" not in sql


def test_query_builder_rejects_unknown_fields_operators_and_bad_arguments():
    db = _query_db()
    with pytest.raises(ValidationError):
        db.select("missing")
    with pytest.raises(ValidationError):
        db.select().where("missing", "=", 1)
    with pytest.raises(ValidationError):
        db.select().where("id", "drop_table", 1)
    with pytest.raises(ValidationError):
        db.select().where("id", ["="], 1)
    with pytest.raises(ValidationError):
        db.select().where("id", "in", [])
    with pytest.raises(ValidationError):
        db.select().where("id", "in", "123")
    with pytest.raises(ValidationError):
        db.select().where("id", "is_null", True)
    with pytest.raises(ValidationError):
        db.select().where("id", "=", object())
    with pytest.raises(ValidationError):
        db.select().where("id", "=", float("nan"))
    with pytest.raises(ValidationError):
        db.select().limit(-1)
    with pytest.raises(ValidationError):
        db.select().offset(True)


async def test_query_builder_run_executes_through_sheet_manager_query():
    db = _query_db()
    seen = {}

    async def fake_query(sql):
        seen["sql"] = sql
        return [{"id": 1}]

    original = db.query
    db.query = fake_query
    try:
        rows = await db.select("id").where("id", "=", 1).run()
    finally:
        db.query = original
    assert rows == [{"id": 1}]
    assert seen["sql"] == "SELECT A WHERE A = 1"


def test_query_builder_is_publicly_exported():
    assert QueryBuilder is not None


# --- PEP 561, pipe-friendly CLI and template/docs -----------------------------------------


def test_py_typed_is_included_in_built_wheel(tmp_path):
    pytest.importorskip("hatchling")
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            "--no-deps",
            "--no-build-isolation",
            "--wheel-dir",
            str(tmp_path),
            str(ROOT),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    wheels = list(tmp_path.glob("*.whl"))
    assert len(wheels) == 1
    with zipfile.ZipFile(wheels[0]) as wheel:
        assert "gsab/py.typed" in wheel.namelist()


def test_auth_status_json_is_machine_readable(monkeypatch):
    monkeypatch.setattr(
        cli,
        "_status",
        lambda: {
            "logged_in": True,
            "valid": True,
            "storage": "file",
            "token_cache": "/tmp/token.json",
            "service_account": None,
            "client_secrets": "/tmp/client.json",
            "adc_available": False,
        },
    )
    result = CliRunner().invoke(cli.app, ["auth", "status", "--json"])
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert data["logged_in"] is True
    assert data["valid"] is True


def test_doctor_json_is_machine_readable(monkeypatch):
    monkeypatch.setattr(
        cli,
        "_status",
        lambda: {
            "logged_in": False,
            "valid": False,
            "storage": "file",
            "token_cache": "/tmp/token.json",
            "service_account": None,
            "client_secrets": "/tmp/client.json",
            "adc_available": False,
        },
    )
    result = CliRunner().invoke(cli.app, ["doctor", "--json"])
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert data["version"]
    assert data["authenticated"] is False
    assert data["checks"]["oauth_client_available"]["ok"] is True
    assert data["live"] is None
    assert "Run `gsab doctor --live`" not in result.output


def test_fastapi_template_maps_wave3_error_types():
    source = (ROOT / "src" / "gsab" / "templates" / "fastapi" / "api.py").read_text(
        encoding="utf-8"
    )
    for name, status in (
        ("DuplicateKeyError", "409"),
        ("QuotaExceededError", "429"),
        ("PolicyError", "403"),
        ("EncryptionError", "500"),
    ):
        assert name in source
        assert f"{name}: {status}" in source


def test_reference_and_roadmap_document_wave3():
    reference = (ROOT / "src" / "gsab" / "skills" / "gsab" / "reference.md").read_text(
        encoding="utf-8"
    )
    roadmap = (ROOT / "ROADMAP.md").read_text(encoding="utf-8")
    for text in (
        "create_tab",
        "from_dataclass",
        "from_pydantic",
        "select(",
        "QueryBuilder",
        "py.typed",
    ):
        assert text in reference
    for text in ("Multi-tab", "Typed schema builders", "parameterized query builder"):
        assert text in roadmap


async def test_review_fixes_regressions():
    import http.client

    from gsab.exceptions import ConnectionError as GSABConnectionError
    from gsab.exceptions import DuplicateKeyError
    from gsab.utils.errors import execute

    # 1. Non-idempotent execute() must NOT replay after IncompleteRead.
    calls = 0

    class _Truncated:
        def execute(self):
            nonlocal calls
            calls += 1
            raise http.client.IncompleteRead(b"partial")

    with pytest.raises(GSABConnectionError):
        await execute(_Truncated(), op="insert", retries=3, base_delay=0.0, idempotent=False)
    assert calls == 1

    # 2. Numeric headers under UNFORMATTED_VALUE still map to string schema fields.
    num_schema = Schema("sales", [Field("2026", FieldType.INTEGER, required=False)])
    num_conn = _conn([[2026], [42]])
    num_db = SheetManager(num_conn, num_schema, sheet_id="SHEET")
    assert await num_db.read() == [{"2026": 42}]

    # 3. Updating optional unique field to None with a static default checks uniqueness.
    alias_schema = Schema(
        "users",
        [
            Field("id", FieldType.INTEGER, primary_key=True),
            Field("alias", FieldType.STRING, required=False, unique=True, default="guest"),
        ],
    )
    alias_conn = _conn([["id", "alias"], [1, "guest"], [2, "ada"]])
    alias_db = SheetManager(alias_conn, alias_schema, sheet_id="SHEET")
    with pytest.raises(DuplicateKeyError):
        await alias_db.update({"id": 2}, {"alias": None})

    # 4. Dataclass default_factory runs per inserted row, not once at schema build time.
    seq = iter(["tok-1", "tok-2", "tok-3"])

    @dataclass
    class Event:
        id: int
        token: str = dc_field(default_factory=lambda: next(seq))

    ev_schema = Schema.from_dataclass(Event, primary_key="id", unique=("token",))
    ev_conn = _conn([["id", "token"]])
    ev_db = SheetManager(ev_conn, ev_schema, sheet_id="SHEET")
    await ev_db.bulk_insert([{"id": 1}, {"id": 2}])
    assert ev_conn.appended == [[[1, "tok-1"], [2, "tok-2"]]]

    # 5. delete() refreshes tab_id instead of reusing a stale cached id after rename/replace.
    del_conn = _conn([["id", "name", "age"], [1, "Ada", 30]])
    del_db = SheetManager(del_conn, _schema(), sheet_id="SHEET")
    del_db._tab_id_cache[("SHEET", "t")] = 999  # stale old tab id
    assert await del_db.delete({"id": 1}) == 1
    assert del_conn.batched[-1]["requests"][0]["deleteDimension"]["range"]["sheetId"] == 7

    # 6. ensure_tab() initializes headers if an existing tab is blank (failed prior create_tab).
    blank_conn = _conn([])
    blank_db = SheetManager(blank_conn, _schema(), sheet_id="SHEET")
    assert await blank_db.ensure_tab() == 7
    assert blank_conn.updated[-1]["body"]["values"] == [
        ["id", "name", "age", "active", "day", "at"]
    ]
