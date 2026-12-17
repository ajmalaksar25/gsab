import inspect
from datetime import date, datetime
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

import gsab.core.sheet_manager as sheet_manager_module
from gsab import AccessPolicy, EncryptionError, GSABError
from gsab.core.schema import Field, FieldType, Schema, ValidationRule
from gsab.core.sheet_manager import SheetManager
from gsab.exceptions import DuplicateKeyError, PolicyError, ValidationError
from tests.test_crud import FakeConnection, _Request

ROOT = Path(__file__).resolve().parents[1]


def _basic_schema():
    return Schema(
        "t",
        [
            Field("id", FieldType.INTEGER, primary_key=True),
            Field("email", FieldType.STRING, required=False, unique=True),
            Field("age", FieldType.INTEGER, required=False, min_value=0),
            Field("name", FieldType.STRING, required=False),
        ],
    )


def _basic_db(grid):
    conn = FakeConnection(grid)
    db = SheetManager(conn, _basic_schema())
    db.sheet_id = "SHEET"
    return db, conn


async def test_read_requests_unformatted_values_with_formatted_datetimes():
    db, conn = _basic_db([["id", "email", "age", "name"], [1, "a@x", 20, "Ada"]])
    assert await db.read() == [{"id": 1, "email": "a@x", "age": 20, "name": "Ada"}]
    assert conn.get_kwargs[0] == {
        "valueRenderOption": "UNFORMATTED_VALUE",
        "dateTimeRenderOption": "FORMATTED_STRING",
    }


async def test_empty_cells_decode_as_none_not_empty_strings_or_false():
    schema = Schema(
        "t",
        [
            Field("id", FieldType.INTEGER, required=False),
            Field("active", FieldType.BOOLEAN, required=False),
            Field("name", FieldType.STRING, required=False),
            Field("day", FieldType.DATE, required=False),
        ],
    )
    db = SheetManager(FakeConnection([["id", "active", "name", "day"], [1, "", "", ""]]), schema)
    db.sheet_id = "SHEET"
    assert await db.read() == [{"id": 1, "active": None, "name": None, "day": None}]


async def test_boolean_cells_decode_safely_and_invalid_values_raise():
    schema = Schema("t", [Field("active", FieldType.BOOLEAN, required=False)])
    conn = FakeConnection([["active"], ["FALSE"], ["yes"], [True]])
    db = SheetManager(conn, schema)
    db.sheet_id = "SHEET"
    assert await db.read() == [
        {"active": False},
        {"active": True},
        {"active": True},
    ]
    conn.grid = [["active"], ["not-a-boolean"]]
    with pytest.raises(ValidationError):
        await db.read()


def test_boolean_conversion_accepts_only_explicit_boolean_strings():
    schema = Schema("t", [Field("flag", FieldType.BOOLEAN, required=False)])
    for value in (True, False):
        assert schema._convert_value(value, FieldType.BOOLEAN) is value
    for value in ("true", "TRUE", " 1 ", "yes"):
        assert schema._convert_value(value, FieldType.BOOLEAN) is True
    for value in ("false", "FALSE", " 0 ", "no"):
        assert schema._convert_value(value, FieldType.BOOLEAN) is False
    for value in ("2", "truthy", "", None, 1):
        with pytest.raises(ValidationError):
            schema._convert_value(value, FieldType.BOOLEAN)


def test_integer_validation_rejects_bool_and_float_without_truncating():
    schema = Schema("t", [Field("n", FieldType.INTEGER, required=False)])
    assert schema.validate_value("n", True)
    assert schema.validate_value("n", 3.9)
    for value in (3.9, 3.0, True):
        with pytest.raises(ValueError):
            schema._convert_value(value, FieldType.INTEGER)


def test_pattern_validation_requires_a_full_match():
    schema = Schema("t", [Field("code", FieldType.STRING, pattern=r"abc")])
    assert schema.validate_value("code", "abc") == []
    assert schema.validate_value("code", "abc trailing")


def test_date_rejects_datetime_and_datetime_accepts_trailing_z():
    schema = Schema(
        "t",
        [
            Field("day", FieldType.DATE, required=False),
            Field("at", FieldType.DATETIME, required=False),
        ],
    )
    with pytest.raises(ValueError):
        schema._convert_value(datetime(2024, 1, 2, 3, 4, 5), FieldType.DATE)
    assert schema.validate_value("day", datetime(2024, 1, 2, 3, 4, 5))
    converted = schema._convert_value("2024-01-02T03:04:05Z", FieldType.DATETIME)
    assert converted.isoformat() == "2024-01-02T03:04:05+00:00"


def test_field_copies_caller_validation_rules_before_adding_defaults():
    rules = [ValidationRule(lambda value: True, "never fails")]
    field = Field("name", FieldType.STRING, min_length=2, validation_rules=rules)
    assert len(rules) == 1
    assert len(field.validation_rules) == 2


def test_encryption_error_is_public_api():
    assert issubclass(EncryptionError, GSABError)


def test_encrypted_field_type_enables_encryption_flag():
    assert Field("ssn", FieldType.ENCRYPTED).encrypted is True


def test_encrypted_schema_requires_a_key_at_manager_construction(monkeypatch):
    monkeypatch.delenv("ENCRYPTION_KEY", raising=False)
    schema = Schema("t", [Field("secret", FieldType.STRING, encrypted=True)])
    with pytest.raises(EncryptionError):
        SheetManager(FakeConnection([["secret"]]), schema)
    monkeypatch.setenv("ENCRYPTION_KEY", "")
    with pytest.raises(EncryptionError):
        SheetManager(FakeConnection([["secret"]]), schema)


def test_encryption_key_env_var_is_used(monkeypatch):
    key = Fernet.generate_key().decode()
    monkeypatch.setenv("ENCRYPTION_KEY", key)
    schema = Schema("t", [Field("secret", FieldType.ENCRYPTED, required=False)])
    db = SheetManager(FakeConnection([["secret"]]), schema)
    assert db.encryptor is not None


async def test_encrypted_date_and_datetime_round_trip():
    key = Fernet.generate_key().decode()
    schema = Schema(
        "t",
        [
            Field("id", FieldType.INTEGER, primary_key=True),
            Field("day", FieldType.DATE, required=False, encrypted=True),
            Field("at", FieldType.DATETIME, required=False, encrypted=True),
        ],
    )
    conn = FakeConnection([["id", "day", "at"]])
    db = SheetManager(conn, schema, encryption_key=key)
    db.sheet_id = "SHEET"
    await db.insert({"id": 1, "day": date(2024, 1, 2), "at": datetime(2024, 1, 2, 3, 4, 5)})
    stored_day, stored_at = conn.appended[0][0][1:3]
    assert stored_day != "2024-01-02"
    assert stored_at != "2024-01-02T03:04:05"
    assert db.encryptor.decrypt(stored_day) == "2024-01-02"
    assert db.encryptor.decrypt(stored_at) == "2024-01-02T03:04:05"
    conn.grid = [["id", "day", "at"], [1, stored_day, stored_at]]
    assert await db.read() == [
        {"id": 1, "day": date(2024, 1, 2), "at": datetime(2024, 1, 2, 3, 4, 5)}
    ]


async def test_encrypted_field_type_actually_encrypts_values():
    key = Fernet.generate_key().decode()
    schema = Schema(
        "t",
        [
            Field("id", FieldType.INTEGER, primary_key=True),
            Field("secret", FieldType.ENCRYPTED, required=False),
        ],
    )
    conn = FakeConnection([["id", "secret"]])
    db = SheetManager(conn, schema, encryption_key=key)
    db.sheet_id = "SHEET"
    await db.insert({"id": 1, "secret": "hunter2"})
    assert conn.appended[0][0][1] != "hunter2"
    assert db.encryptor.decrypt(conn.appended[0][0][1]) == "hunter2"


def test_decryption_failure_raises_encryption_error():
    key = Fernet.generate_key().decode()
    schema = Schema("t", [Field("secret", FieldType.STRING, encrypted=True)])
    db = SheetManager(FakeConnection([["secret"]]), schema, encryption_key=key)
    with pytest.raises(EncryptionError):
        db._decode_value(schema.get_field("secret"), "not-ciphertext")


async def test_update_and_delete_reject_empty_filters():
    db, conn = _basic_db([["id", "email", "age", "name"], [1, "a@x", 20, "Ada"]])
    with pytest.raises(ValidationError):
        await db.update({}, {"age": 21})
    with pytest.raises(ValidationError):
        await db.delete({})
    assert conn.batched == []
    assert conn.value_batches == []


async def test_update_upsert_and_bulk_upsert_reject_unknown_fields():
    db, conn = _basic_db([["id", "email", "age", "name"], [1, "a@x", 20, "Ada"]])
    with pytest.raises(ValidationError):
        await db.update({"id": 1}, {"bogus": 21})
    with pytest.raises(ValidationError):
        await db.update({"bogus": 1}, {"age": 21})
    with pytest.raises(ValidationError):
        await db.upsert({"id": 2, "bogus": 21})
    with pytest.raises(ValidationError):
        await db.bulk_upsert([{"id": 2, "bogus": 21}])
    assert conn.value_batches == []
    assert conn.appended == []


async def test_update_validates_values_and_rejects_empty_required_fields():
    db, conn = _basic_db([["id", "email", "age", "name"], [1, "a@x", 20, "Ada"]])
    with pytest.raises(ValidationError):
        await db.update({"id": 1}, {"age": -1})
    with pytest.raises(ValidationError):
        await db.update({"id": 1}, {"age": "21"})
    with pytest.raises(ValidationError):
        await db.update({"id": 1}, {"id": ""})
    with pytest.raises(ValidationError):
        await db.update({"id": 1}, {"id": None})
    assert conn.value_batches == []


async def test_update_enforces_unique_fields_against_other_rows():
    grid = [
        ["id", "email", "age", "name"],
        [1, "a@x", 20, "Ada"],
        [2, "b@x", 30, "Ben"],
    ]
    db, conn = _basic_db(grid)
    with pytest.raises(DuplicateKeyError):
        await db.update({"id": 2}, {"email": "a@x"})
    assert conn.value_batches == []

    assert await db.update({"id": 2}, {"email": "b@x"}) == 1
    assert len(conn.value_batches) == 1


async def test_update_rejects_setting_one_unique_value_on_multiple_rows():
    grid = [
        ["id", "email", "age", "name"],
        [1, "a@x", 20, "Ada"],
        [2, "b@x", 30, "Ben"],
    ]
    db, conn = _basic_db(grid)
    with pytest.raises(DuplicateKeyError):
        await db.update({"age": {"$gte": 20}}, {"email": "same@x"})
    assert conn.value_batches == []


async def test_bulk_upsert_validates_update_fields():
    db, conn = _basic_db([["id", "email", "age", "name"], [1, "a@x", 20, "Ada"]])
    with pytest.raises(ValidationError):
        await db.bulk_upsert([{"id": 1, "age": -1}])
    with pytest.raises(ValidationError):
        await db.bulk_upsert([{"id": 1, "age": "21"}])
    assert conn.value_batches == []


async def test_bulk_upsert_enforces_non_primary_unique_insert_conflicts():
    db, conn = _basic_db([["id", "email", "age", "name"], [1, "a@x", 20, "Ada"]])
    with pytest.raises(DuplicateKeyError):
        await db.bulk_upsert([{"id": 2, "email": "a@x"}])
    assert conn.appended == []


async def test_bulk_upsert_enforces_non_primary_unique_intra_batch_duplicates():
    db, conn = _basic_db([["id", "email", "age", "name"]])
    with pytest.raises(DuplicateKeyError):
        await db.bulk_upsert(
            [
                {"id": 1, "email": "same@x"},
                {"id": 2, "email": "same@x"},
            ]
        )
    assert conn.appended == []


async def test_bulk_upsert_enforces_non_primary_unique_update_conflicts():
    grid = [
        ["id", "email", "age", "name"],
        [1, "a@x", 20, "Ada"],
        [2, "b@x", 30, "Ben"],
    ]
    db, conn = _basic_db(grid)
    with pytest.raises(DuplicateKeyError):
        await db.bulk_upsert([{"id": 1, "email": "b@x"}])
    assert conn.value_batches == []

    result = await db.bulk_upsert([{"id": 1, "email": "c@x"}])
    assert result == {"inserted": 0, "updated": 1}
    assert len(conn.value_batches) == 1


def test_policy_rejects_default_role_above_max_role():
    with pytest.raises(ValidationError):
        AccessPolicy(default_share_role="writer", max_share_role="reader")


def test_policy_rejects_bare_or_non_string_allowed_sheets(tmp_path):
    with pytest.raises(ValidationError):
        AccessPolicy(allowed_sheets="SHEET")
    with pytest.raises(ValidationError):
        AccessPolicy(allowed_sheets=["OK", 7])
    path = tmp_path / "policy.json"
    path.write_text('{"allowed_sheets": "SHEET"}', encoding="utf-8")
    with pytest.raises(ValidationError):
        AccessPolicy.load(str(path))


async def test_created_ids_do_not_follow_sheet_id_reassignment():
    db = SheetManager(
        FakeConnection([["id", "email", "age", "name"], [1, "a", 1, "n"]]),
        _basic_schema(),
        policy=AccessPolicy(allowed_sheets=["OTHER"]),
    )
    db._created_ids.add("MINE")
    db.sheet_id = "MINE"
    assert len(await db.read()) == 1
    db.sheet_id = "FOREIGN"
    with pytest.raises(PolicyError):
        await db.read()


async def test_policy_read_only_blocks_chart_rename_unshare_and_delete_sheet():
    db = SheetManager(
        FakeConnection([["id", "email", "age", "name"], [1, "a", 1, "n"]]),
        _basic_schema(),
        policy=AccessPolicy(read_only=True),
    )
    db.sheet_id = "SHEET"
    with pytest.raises(PolicyError):
        await db.chart(x="id", y="age")
    with pytest.raises(PolicyError):
        await db.rename_sheet("new")
    with pytest.raises(PolicyError):
        await db.unshare()
    with pytest.raises(PolicyError):
        await db.delete_sheet(confirm=True)


async def test_policy_allowlist_blocks_chart_rename_unshare_and_delete_sheet():
    db = SheetManager(
        FakeConnection([["id", "email", "age", "name"], [1, "a", 1, "n"]]),
        _basic_schema(),
        policy=AccessPolicy(allowed_sheets=["OTHER"]),
    )
    db.sheet_id = "SHEET"
    with pytest.raises(PolicyError):
        await db.chart(x="id", y="age")
    with pytest.raises(PolicyError):
        await db.rename_sheet("new")
    with pytest.raises(PolicyError):
        await db.unshare()
    with pytest.raises(PolicyError):
        await db.delete_sheet(confirm=True)


async def test_delete_sheet_requires_confirmation_when_policy_demands_it():
    db = SheetManager(
        FakeConnection([["id", "email", "age", "name"], [1, "a", 1, "n"]]),
        _basic_schema(),
        policy=AccessPolicy(confirm_destructive=True),
    )
    db.sheet_id = "SHEET"
    with pytest.raises(PolicyError):
        await db.delete_sheet()


async def test_chart_rename_unshare_and_delete_sheet_emit_activity(monkeypatch):
    events = []
    reply = {"replies": [{"addChart": {"chart": {"chartId": 99}}}]}
    conn = FakeConnection([["id", "email", "age", "name"], [1, "a", 1, "n"]], batch_reply=reply)
    db = SheetManager(conn, _basic_schema(), policy=AccessPolicy(on_activity=events.append))
    db.sheet_id = "SHEET"

    class FakeDrive:
        def files(self):
            return self

        def permissions(self):
            return self

        def delete(self, **kwargs):
            return _Request({})

    monkeypatch.setattr(db, "_drive", lambda: FakeDrive())
    assert await db.chart(x="id", y="age") == 99
    await db.rename_sheet("renamed")
    await db.unshare()
    await db.delete_sheet(confirm=True)
    assert [event["op"] for event in events] == [
        "chart",
        "rename_sheet",
        "unshare",
        "delete_sheet",
    ]


def test_contains_and_regex_never_match_none_and_bad_regex_is_validation_error():
    db, _ = _basic_db([["id", "email", "age", "name"]])
    record = {"name": None}
    assert db._matches_filters(record, {"name": {"$contains": "x"}}) is False
    assert db._matches_filters({"name": "None"}, {"name": {"$contains": None}}) is False
    assert db._matches_filters(record, {"name": {"$regex": "x"}}) is False
    with pytest.raises(ValidationError):
        db._matches_filters({"name": "abc"}, {"name": {"$regex": "["}})


def test_sheet_manager_import_does_not_configure_root_logging():
    assert "logging.basicConfig" not in inspect.getsource(sheet_manager_module)


def test_wave1_packaging_metadata():
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert '"requests>=2.25.0"' in pyproject
    assert "python-dotenv" not in pyproject
    assert 'exclude = ["examples/realtime-demo/video/"]' in pyproject
    assert not (ROOT / "requirements.txt").exists()


def test_wave1_ci_workflows_run_full_suite_and_publish_secret_is_env_scoped():
    tests_yml = (ROOT / ".github/workflows/tests.yml").read_text(encoding="utf-8")
    publish_yml = (ROOT / ".github/workflows/publish.yml").read_text(encoding="utf-8")
    for workflow in (tests_yml, publish_yml):
        assert "pytest -q" in workflow
        assert 'python-version: "3.10"' in workflow
        assert 'python-version: "3.12"' in workflow
        assert 'extras: "dev,mcp,tui,pandas"' in workflow
    assert "GSAB_OAUTH_CLIENT: ${{ secrets.GSAB_OAUTH_CLIENT }}" in publish_yml
    assert "'${{ secrets.GSAB_OAUTH_CLIENT }}'" not in publish_yml


class _FakeMCPManager:
    def __init__(self):
        self.schema = Schema(
            "data",
            [
                Field("id", FieldType.STRING, required=False),
                Field("value", FieldType.STRING, required=False),
            ],
        )
        self._created_ids = set()
        self.delete_calls = []
        self.update_calls = []
        self.upsert_calls = []

    async def delete(self, filters, *, confirm=False):
        self.delete_calls.append((filters, confirm))
        return 1

    async def update(self, filters, changes):
        self.update_calls.append((filters, changes))
        return 1

    async def upsert(self, row, *, key=None):
        self.upsert_calls.append((row, key))
        return "updated"

    async def read(self, filters):
        return [{"id": "1"}, {"id": "2"}]


async def test_mcp_manager_cache_is_scoped_per_built_server():
    pytest.importorskip("mcp")
    from gsab.mcp import server

    first = server.build_server()
    second = server.build_server()
    first._gsab_state.managers["S"] = _FakeMCPManager()
    assert "S" not in second._gsab_state.managers


def test_mcp_read_only_server_does_not_mutate_the_supplied_policy():
    pytest.importorskip("mcp")
    from gsab.mcp import server

    policy = AccessPolicy()
    server.build_server(read_only=True, policy=policy)
    assert policy.read_only is False


async def test_mcp_cache_hit_rechecks_sheet_allowlist():
    pytest.importorskip("mcp")
    from gsab.mcp import server

    policy = AccessPolicy(allowed_sheets=["S"])
    mcp_server = server.build_server(policy=policy)
    state = mcp_server._gsab_state
    fake = _FakeMCPManager()
    state.managers["S"] = fake
    assert await state.attach("S") is fake
    policy.allowed_sheets.remove("S")
    with pytest.raises(PolicyError):
        await state.attach("S")


async def test_mcp_delete_exposes_confirm_and_passes_it_through():
    pytest.importorskip("mcp")
    from gsab.mcp import server

    mcp_server = server.build_server()
    fake = _FakeMCPManager()
    mcp_server._gsab_state.managers["S"] = fake
    tools = await mcp_server.list_tools()
    delete_schema = next(tool.inputSchema for tool in tools if tool.name == "delete")
    assert "confirm" in delete_schema["properties"]
    assert "confirm" not in delete_schema.get("required", [])

    delete_tool = next(fn for fn in mcp_server._gsab_tools["write"] if fn.__name__ == "delete")
    result = await delete_tool("S", {"id": "1"}, confirm=True)
    assert fake.delete_calls == [({"id": "1"}, True)]
    assert "Deleted 1 row(s)" in result


async def test_mcp_update_and_upsert_do_not_stringify_none_as_text():
    pytest.importorskip("mcp")
    from gsab.mcp import server

    mcp_server = server.build_server()
    fake = _FakeMCPManager()
    mcp_server._gsab_state.managers["S"] = fake
    update_tool = next(fn for fn in mcp_server._gsab_tools["write"] if fn.__name__ == "update")
    upsert_tool = next(fn for fn in mcp_server._gsab_tools["write"] if fn.__name__ == "upsert")
    await update_tool("S", {"id": "1"}, {"value": None})
    await upsert_tool("S", {"id": "1", "value": None})
    assert fake.update_calls == [({"id": "1"}, {"value": ""})]
    assert fake.upsert_calls == [({"id": "1", "value": ""}, None)]


async def test_mcp_read_limit_zero_returns_no_rows():
    pytest.importorskip("mcp")
    from gsab.mcp import server

    mcp_server = server.build_server()
    fake = _FakeMCPManager()
    mcp_server._gsab_state.managers["S"] = fake
    read_tool = next(fn for fn in mcp_server._gsab_tools["read"] if fn.__name__ == "read")
    assert await read_tool("S", limit=0) == []
