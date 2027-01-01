import asyncio
from datetime import date, datetime

import pytest
from cryptography.fernet import Fernet

from gsab import AccessPolicy, EncryptionError, Field, FieldType, Schema, SheetManager
from gsab.core.schema import _CONVERTERS
from gsab.exceptions import DuplicateKeyError, PolicyError, ValidationError
from tests.conftest import FakeConnection, full_schema, manager, pk_schema, unique_schema


def unique_db(grid=None):
    grid = grid if grid is not None else [["id", "email", "age", "name"], [1, "a@x", 20, "Ada"]]
    return manager(grid, unique_schema())


async def test_read_decodes_types_requests_unformatted_values_and_hides_row_index():
    db, conn = manager([["id", "age"], [1, 20], [2, 30]], connected=False)
    assert await db.read() == [{"id": 1, "age": 20}, {"id": 2, "age": 30}]
    assert conn.connect_calls == 1
    assert conn.get_kwargs[0] == {
        "valueRenderOption": "UNFORMATTED_VALUE",
        "dateTimeRenderOption": "FORMATTED_STRING",
    }
    assert conn.get_ranges[0] == "'t'"
    assert all("_row_index" not in row for row in await db.read())


async def test_read_decodes_empty_boolean_date_and_numeric_header_cells():
    schema = Schema(
        "t",
        [
            Field("2026", FieldType.INTEGER, required=False),
            Field("active", FieldType.BOOLEAN, required=False),
            Field("day", FieldType.DATE, required=False),
        ],
    )
    conn = FakeConnection([[2026, "active", "day"], [42, "FALSE", ""]])
    db = SheetManager(conn, schema, sheet_id="SHEET")
    assert await db.read() == [{"2026": 42, "active": False, "day": None}]
    conn.grid = [[2026, "active", "day"], [42, "not-a-boolean", ""]]
    with pytest.raises(ValidationError):
        await db.read()


@pytest.mark.parametrize(
    "kwargs,ids",
    [
        ({}, [1, 2, 3, 4]),
        ({"limit": 2}, [1, 2]),
        ({"offset": 2}, [3, 4]),
        ({"limit": 1, "offset": 1}, [2]),
        ({"limit": 0}, []),
    ],
)
async def test_read_pagination(kwargs, ids):
    db, _ = manager([["id", "age"], [1, 30], [2, 25], [3, ""], [4, 25]])
    assert [row["id"] for row in await db.read(**kwargs)] == ids


async def test_read_sort_projection_filters_and_lookup_helpers():
    db, _ = manager([["id", "age"], [1, 30], [2, 25], [3, ""], [4, 25]])
    assert [row["id"] for row in await db.read({"age": 25})] == [2, 4]
    assert [row["id"] for row in await db.read(sort="age")] == [2, 4, 1, 3]
    assert [row["id"] for row in await db.read(sort="-age")] == [1, 2, 4, 3]
    assert await db.read(sort="id", fields=["age", "id"], limit=1) == [{"age": 30, "id": 1}]
    assert await db.read(limit=1, fields="id") == [{"id": 1}]
    assert (await db.get("2"))["age"] == 25
    assert await db.get(99) is None
    assert (await db.get(30, key="age"))["id"] == 1
    assert (await db.find_one({"age": 25}))["id"] == 2
    assert await db.find_one({"age": 99}) is None
    assert await db.count() == 4
    assert await db.count({"age": 25}) == 2


@pytest.mark.parametrize(
    "kwargs",
    [
        {"limit": -1},
        {"offset": -1},
        {"limit": True},
        {"offset": "1"},
        {"sort": "missing"},
        {"sort": ["age", "missing"]},
        {"sort": "-"},
        {"fields": ["missing"]},
    ],
)
async def test_read_rejects_bad_pagination_sort_and_projection(kwargs):
    db, conn = manager([["id", "age"]])
    with pytest.raises(ValidationError):
        await db.read(**kwargs)
    assert conn.get_ranges == []


@pytest.mark.parametrize(
    "call",
    [
        lambda db: db.read(limit=1),
        lambda db: db.read({"id": 1}, fields="id"),
        lambda db: db.get(1),
        lambda db: db.count({"id": 1}),
        lambda db: db.update({"id": 1}, {"name": "x"}),
        lambda db: db.delete({"id": 1}),
    ],
)
@pytest.mark.parametrize("bad", [[2, "maybe", ""], [2, "", "not-ciphertext"]])
async def test_an_unreadable_cell_is_reported_even_in_a_row_that_does_not_match(call, bad):
    schema = Schema(
        "t",
        [
            Field("id", FieldType.INTEGER, primary_key=True),
            Field("active", FieldType.BOOLEAN, required=False),
            Field("name", FieldType.STRING, required=False, encrypted=True),
        ],
    )
    grid = [["id", "active", "name"], [1, True, ""], bad]
    conn = FakeConnection(grid)
    db = SheetManager(conn, schema, Fernet.generate_key().decode(), sheet_id="SHEET")
    with pytest.raises((ValidationError, EncryptionError)):
        await call(db)
    assert conn.value_batches == conn.batched == []


async def test_filtered_read_converts_other_fields_only_for_matching_rows(monkeypatch):
    converted = []
    monkeypatch.setitem(_CONVERTERS, FieldType.STRING, lambda value: converted.append(value))
    schema = Schema(
        "t", [Field("id", FieldType.INTEGER), Field("name", FieldType.STRING, required=False)]
    )
    db, _ = manager([["id", "name"], [1, "a"], [2, "b"], [3, "c"]], schema)
    await db.read({"id": 2})
    await db.read(limit=1)
    await db.read(fields="id")
    await db.count()
    assert converted == ["b", "a"]


async def test_sort_puts_blanks_last_and_compares_mixed_values_as_text():
    schema = Schema(
        "t",
        [Field("id", FieldType.INTEGER), Field("n", FieldType.INTEGER, required=False)],
    )
    grid = [["id", "n"], [1, 10], [2, ""], [3, 9], [4, 10]]
    db, conn = manager(grid, schema)

    async def ids(sort):
        return [row["id"] for row in await db.read(sort=sort)]

    assert await ids("n") == [3, 1, 4, 2]
    assert await ids("-n") == [1, 4, 3, 2]
    assert await ids(["-n", "-id"]) == [4, 1, 3, 2]
    conn.grid = [*grid, [5, "abc"]]
    assert await ids("n") == [3, 1, 4, 5, 2]


async def test_in_and_nin_filters_on_a_json_column():
    schema = Schema(
        "t", [Field("id", FieldType.INTEGER), Field("tags", FieldType.JSON, required=False)]
    )
    db, _ = manager([["id", "tags"], [1, "[1, 2]"], [2, "5"], [3, ""]], schema)
    assert [row["id"] for row in await db.read({"tags": {"$in": [5, 6]}})] == [2]
    assert [row["id"] for row in await db.read({"tags": {"$in": [[1, 2]]}})] == [1]
    assert [row["id"] for row in await db.read({"tags": {"$nin": [5, 6]}})] == [1, 3]


async def test_rows_under_a_blank_header_row_are_not_records():
    db, _ = manager([[], [1, 20]])
    assert await db.read() == []
    assert await db.count() == 0


async def test_get_requires_a_usable_key():
    schema = Schema("t", [Field("name", FieldType.STRING)])
    db = SheetManager(FakeConnection([["name"]]), schema, sheet_id="SHEET")
    for key in (None, "missing"):
        with pytest.raises(ValidationError):
            await db.get("Ada", key=key)


async def test_operations_require_a_bound_sheet():
    db = SheetManager(FakeConnection([["id", "age"]]), pk_schema())
    with pytest.raises(ValidationError, match="No spreadsheet bound"):
        await db.read()


async def test_crud_policy_gates_writes_allowlist_activity_and_destructive_confirm():
    readonly = SheetManager(
        FakeConnection([["id", "age"]]),
        pk_schema(),
        sheet_id="S",
        policy=AccessPolicy(read_only=True),
    )
    with pytest.raises(PolicyError):
        await readonly.insert({"id": 1, "age": 20})

    allowlisted = SheetManager(
        FakeConnection([["id", "age"], [1, 20]]),
        pk_schema(),
        policy=AccessPolicy(allowed_sheets=["OK"]),
    )
    allowlisted.sheet_id = "FORBIDDEN"
    with pytest.raises(PolicyError):
        await allowlisted.read()
    allowlisted.sheet_id = "OK"
    assert len(await allowlisted.read()) == 1

    events = []
    db = SheetManager(
        FakeConnection([["id", "age"], [1, 20]]),
        pk_schema(),
        sheet_id="S",
        policy=AccessPolicy(confirm_destructive=True, on_activity=events.append),
    )
    await db.read()
    assert any(event["op"] == "read" and event["count"] == 1 for event in events)
    with pytest.raises(PolicyError):
        await db.delete({"id": 1})
    assert await db.delete({"id": 1}, confirm=True) == 1


async def test_insert_appends_typed_rows_defaults_and_rejects_duplicate_keys():
    schema = Schema(
        "t",
        [
            Field("id", FieldType.INTEGER, primary_key=True),
            Field("age", FieldType.INTEGER, required=False),
            Field("plan", FieldType.STRING, default="free"),
        ],
    )
    db, conn = manager([["id", "age", "plan"], [1, 20, "pro"]], schema)
    await db.insert({"id": 2, "age": 30})
    assert conn.appended == [[[2, 30, "free"]]]
    with pytest.raises(DuplicateKeyError):
        await db.insert({"id": 1, "age": 99})
    with pytest.raises(DuplicateKeyError):
        await db.bulk_insert([{"id": 5}, {"id": 5}])
    assert len(conn.appended) == 1


async def test_appends_insert_rows_so_parallel_writers_keep_every_row():
    db, conn = manager([["id"]], Schema("t", [Field("id", FieldType.INTEGER, primary_key=True)]))
    await db.insert({"id": 1})
    await db.upsert({"id": 2})
    assert conn.insert_options == ["INSERT_ROWS", "INSERT_ROWS"]


async def test_insert_serializes_json_and_encrypts_flagged_values():
    key = Fernet.generate_key().decode()
    schema = Schema(
        "t",
        [
            Field("id", FieldType.INTEGER, primary_key=True),
            Field("meta", FieldType.JSON, required=False),
            Field("secret", FieldType.ENCRYPTED, required=False),
        ],
    )
    conn = FakeConnection([["id", "meta", "secret"]])
    db = SheetManager(conn, schema, encryption_key=key, sheet_id="SHEET")
    await db.insert({"id": 1, "meta": {"a": [1]}, "secret": "hunter2"})
    stored_meta, stored_secret = conn.appended[0][0][1:3]
    assert stored_meta == '{"a": [1]}'
    assert stored_secret != "hunter2"
    assert db.encryptor.decrypt(stored_secret) == "hunter2"
    conn.grid = [["id", "meta", "secret"], [1, stored_meta, stored_secret]]
    assert await db.read() == [{"id": 1, "meta": {"a": [1]}, "secret": "hunter2"}]


async def test_encrypted_date_datetime_round_trip_and_decrypt_failure():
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
    db = SheetManager(conn, schema, encryption_key=key, sheet_id="SHEET")
    await db.insert({"id": 1, "day": date(2024, 1, 2), "at": datetime(2024, 1, 2, 3, 4, 5)})
    stored_day, stored_at = conn.appended[0][0][1:3]
    assert db.encryptor.decrypt(stored_day) == "2024-01-02"
    assert db.encryptor.decrypt(stored_at) == "2024-01-02T03:04:05"
    conn.grid = [["id", "day", "at"], [1, stored_day, stored_at]]
    assert await db.read() == [
        {"id": 1, "day": date(2024, 1, 2), "at": datetime(2024, 1, 2, 3, 4, 5)}
    ]
    with pytest.raises(EncryptionError):
        db._decode_value(schema.get_field("day"), "not-ciphertext")


async def test_any_failure_of_a_custom_encryptor_names_the_field():
    class Broken:
        def decrypt(self, value):
            raise KeyError(value)

    schema = Schema(
        "t", [Field("id", FieldType.INTEGER), Field("s", FieldType.STRING, encrypted=True)]
    )
    key = Fernet.generate_key().decode()
    conn = FakeConnection([["id", "s"], [1, "x"]])
    db = SheetManager(conn, schema, encryption_key=key, sheet_id="SHEET")
    db.encryptor = Broken()
    with pytest.raises(EncryptionError, match="Failed to decrypt field 's'") as caught:
        await db.read()
    assert isinstance(caught.value.__cause__, KeyError)


async def test_update_rejects_invalid_or_unknown_input_before_any_write():
    db, conn = unique_db()
    calls = [
        lambda: db.update({}, {"age": 21}),
        lambda: db.update({"id": 1}, {"bogus": 21}),
        lambda: db.update({"bogus": 1}, {"age": 21}),
        lambda: db.update({"id": 1}, {"age": -1}),
        lambda: db.update({"id": 1}, {"age": "21"}),
        lambda: db.update({"id": 1}, {"id": ""}),
        lambda: db.update({"id": 1}, {"id": None}),
    ]
    for call in calls:
        with pytest.raises(ValidationError):
            await call()
    assert conn.value_batches == []


async def test_update_writes_only_changed_cells_and_no_match_writes_nothing():
    db, conn = manager([["id", "age"], [1, 20], [2, 30]])
    assert await db.update({"id": 1}, {"age": 21}) == 1
    assert conn.value_batches[0] == {
        "valueInputOption": "RAW",
        "data": [{"range": "'t'!B2", "values": [[21]]}],
    }
    assert await db.update({"id": 99}, {"age": 21}) == 0
    assert len(conn.value_batches) == 1


async def test_update_enforces_unique_values_without_blocking_same_row_update():
    db, conn = unique_db(
        [["id", "email", "age", "name"], [1, "a@x", 20, "Ada"], [2, "b@x", 30, "Ben"]]
    )
    with pytest.raises(DuplicateKeyError):
        await db.update({"id": 2}, {"email": "a@x"})
    with pytest.raises(DuplicateKeyError):
        await db.update({"age": {"$gte": 20}}, {"email": "same@x"})
    assert conn.value_batches == []
    assert await db.update({"id": 2}, {"email": "b@x"}) == 1
    assert len(conn.value_batches) == 1


async def test_update_none_unique_value_uses_static_default_in_conflict_check():
    schema = Schema(
        "users",
        [
            Field("id", FieldType.INTEGER, primary_key=True),
            Field("alias", FieldType.STRING, required=False, unique=True, default="guest"),
        ],
    )
    db, _ = manager([["id", "alias"], [1, "guest"], [2, "ada"]], schema)
    with pytest.raises(DuplicateKeyError):
        await db.update({"id": 2}, {"alias": None})


async def test_upsert_insert_update_bulk_counts_and_last_write_wins():
    db, conn = manager([["id", "age"], [1, 20], [2, 30]])
    assert await db.upsert({"id": 9, "age": 40}) == "inserted"
    assert conn.appended == [[[9, 40]]]
    assert await db.upsert({"id": 2, "age": 99}) == "updated"
    assert conn.value_batches[-1]["data"] == [
        {"range": "'t'!A3", "values": [[2]]},
        {"range": "'t'!B3", "values": [[99]]},
    ]
    result = await db.bulk_upsert(
        [{"id": 1, "age": 21}, {"id": 7, "age": 70}, {"id": 7, "age": 77}]
    )
    assert result == {"inserted": 1, "updated": 1}
    assert conn.appended[-1] == [[7, 77]]


async def test_upsert_validates_keys_fields_values_and_non_primary_uniqueness():
    db, conn = unique_db(
        [["id", "email", "age", "name"], [1, "a@x", 20, "Ada"], [2, "b@x", 30, "Ben"]]
    )
    invalid = [
        {"id": 2, "bogus": 21},
        {"id": 1, "age": -1},
        {"id": 1, "age": "21"},
    ]
    for row in invalid:
        with pytest.raises(ValidationError):
            await db.bulk_upsert([row])
    with pytest.raises(ValidationError):
        await db.upsert({"age": 1})
    with pytest.raises(ValidationError):
        await db.upsert({"id": 1}, key="missing")
    for rows in (
        [{"id": 3, "email": "a@x"}],
        [{"id": 1, "email": "b@x"}],
        [{"id": 3, "email": "same@x"}, {"id": 4, "email": "same@x"}],
    ):
        with pytest.raises(DuplicateKeyError):
            await db.bulk_upsert(rows)
    assert conn.value_batches == []
    assert conn.appended == []
    assert await db.bulk_upsert([{"id": 1, "email": "c@x"}]) == {"inserted": 0, "updated": 1}


async def test_upsert_requires_key_but_accepts_explicit_key_field():
    db, _ = manager([["id", "age"], [1, 20]], pk_schema(required=True))
    assert await db.upsert({"id": 1, "age": 50}, key="id") == "updated"
    no_key = SheetManager(
        FakeConnection([["id", "age"]]),
        Schema("t", [Field("id", FieldType.INTEGER), Field("age", FieldType.INTEGER)]),
        sheet_id="SHEET",
    )
    with pytest.raises(ValidationError):
        await no_key.upsert({"id": 1, "age": 5})


async def test_upsert_documents_read_check_write_race_window():
    db, conn = manager([["id", "age"]])
    assert await db.upsert({"id": 1, "age": 10}) == "inserted"
    assert await db.upsert({"id": 1, "age": 20}) == "inserted"
    assert len(conn.appended) == 2


async def test_delete_uses_true_row_indices_bottom_up_and_refreshes_tab_id():
    conn = FakeConnection([["id", "age"], [1, 20], [2, 30], [2, 30], [3, 40], [2, 50]])
    db = SheetManager(conn, pk_schema(), sheet_id="SHEET")
    db._tab_id_cache[("SHEET", "t")] = 999
    assert await db.delete({"id": 2}) == 3
    ranges = [r["deleteDimension"]["range"] for r in conn.batched[-1]["requests"]]
    assert [(r["startIndex"], r["endIndex"], r["sheetId"]) for r in ranges] == [
        (5, 6, 7),
        (2, 4, 7),
    ]
    assert await db.delete({"id": 99}) == 0
    assert len(conn.batched) == 1


async def test_delete_rejects_empty_filters_before_api_calls():
    db, conn = manager([["id", "age"], [1, 20]])
    with pytest.raises(ValidationError):
        await db.delete({})
    assert conn.batched == []


async def test_bulk_insert_default_factory_runs_once_per_row():
    sequence = iter(["tok-1", "tok-2"])
    schema = Schema(
        "t",
        [
            Field("id", FieldType.INTEGER, primary_key=True),
            Field(
                "token",
                FieldType.STRING,
                required=False,
                unique=True,
                default_factory=lambda: next(sequence),
            ),
        ],
    )
    db, conn = manager([["id", "token"]], schema)
    await db.bulk_insert([{"id": 1}, {"id": 2}])
    assert conn.appended == [[[1, "tok-1"], [2, "tok-2"]]]


def test_encrypted_schema_requires_key_from_argument_or_environment(monkeypatch):
    schema = Schema("t", [Field("secret", FieldType.ENCRYPTED)])
    conn = FakeConnection([["secret"]])
    monkeypatch.delenv("ENCRYPTION_KEY", raising=False)
    with pytest.raises(EncryptionError, match="no encryption key"):
        SheetManager(conn, schema)
    key = Fernet.generate_key().decode()
    monkeypatch.setenv("ENCRYPTION_KEY", key)
    assert SheetManager(conn, schema).encryptor is not None


async def test_writes_follow_the_live_header_not_the_schema_order():
    db, conn = manager(
        [["name", "note", "id", "age"], ["Ann", "x", 1, 20]],
        Schema(
            "t",
            [
                Field("id", FieldType.INTEGER, primary_key=True),
                Field("age", FieldType.INTEGER, required=False),
                Field("name", FieldType.STRING, required=False),
            ],
        ),
    )
    assert await db.update({"id": 1}, {"age": 21, "name": "Anna"}) == 1
    assert conn.value_batches[0]["data"] == [
        {"range": "'t'!D2", "values": [[21]]},
        {"range": "'t'!A2", "values": [["Anna"]]},
    ]
    await db.bulk_upsert([{"id": 1, "age": 22}, {"id": 2, "name": "Bob"}])
    assert [item["range"] for item in conn.value_batches[1]["data"]] == ["'t'!C2", "'t'!D2"]
    assert conn.appended == [[["Bob", None, 2, ""]]]
    assert conn.updated == []
    assert db.column("id") == "C"


async def test_insert_without_unique_fields_reads_only_the_header():
    schema = Schema("t", [Field("a", FieldType.STRING), Field("b", FieldType.STRING)])
    db, conn = manager([["b", "a"]], schema)
    await db.insert({"a": "1", "b": "2"})
    assert conn.appended == [[["2", "1"]]]
    assert conn.get_ranges == ["'t'!1:1"]


async def test_missing_header_is_added_at_the_right_end_and_the_grid_grows():
    db, conn = manager([["id"], [1, "", "loose note"]])
    conn.metadata["sheets"][0]["properties"]["gridProperties"] = {"columnCount": 3}
    assert await db.update({"id": 1}, {"age": 30}) == 1
    assert conn.batched[0]["requests"] == [
        {"appendDimension": {"sheetId": 7, "dimension": "COLUMNS", "length": 1}}
    ]
    assert (conn.updated[0]["range"], conn.updated[0]["body"]) == (
        "'t'!D1:D1",
        {"values": [["age"]]},
    )
    assert conn.value_batches[0]["data"] == [{"range": "'t'!D2", "values": [[30]]}]


async def test_parallel_writes_add_a_missing_header_only_once():
    db, conn = manager([["id"], [1], [2]])
    await asyncio.gather(db.update({"id": 1}, {"age": 30}), db.update({"id": 2}, {"age": 40}))
    assert {write["range"] for write in conn.updated} == {"'t'!B1:B1"}
    cells = {item["range"] for batch in conn.value_batches for item in batch["data"]}
    assert cells == {"'t'!B2", "'t'!B3"}


@pytest.mark.parametrize("grid", [[], [[], ["stray"]]])
async def test_empty_first_row_gets_the_schema_header_before_the_row(grid):
    db, conn = manager(grid)
    await db.insert({"id": 1, "age": 20})
    assert (conn.updated[0]["range"], conn.updated[0]["body"]) == (
        "'t'!A1:B1",
        {"values": [["id", "age"]]},
    )
    assert conn.appended == [[[1, 20]]]


@pytest.mark.parametrize(
    "filters,ids",
    [
        ({"id": "1"}, [1]),
        ({"id": {"$in": ["1", 2]}}, [1, 2]),
        ({"id": {"$ne": "1"}}, [2]),
        ({"id": 1.5}, []),
        ({"id": 1.0}, [1]),
        ({"id": {"$gt": 1.5}}, [2]),
        ({"id": "abc"}, []),
        ({"id": {"$in": ["abc", "1.5"]}}, []),
        ({"day": "2026-01-01"}, [1]),
        ({"day": {"$gte": "2026-01-02"}}, [2]),
        ({"active": "true"}, [1]),
        ({"name": {"$contains": "nn"}}, [1]),
    ],
)
async def test_filter_values_are_converted_to_the_column_type(filters, ids):
    db, _ = manager(
        [
            ["id", "name", "age", "active", "day", "at"],
            [1, "Ann", 9, True, "2026-01-01", ""],
            [2, "Bob", 10, False, "2026-02-01", ""],
        ],
        full_schema(),
    )
    assert [row["id"] for row in await db.read(filters)] == ids
    assert await db.update(filters, {"age": 1}) == len(ids)
    assert await db.delete(filters) == len(ids)


async def test_cleared_rows_are_not_records_but_keep_their_place():
    db, conn = manager([["id", "age"], [1, 20], ["", ""], [], [3, 40]])
    assert [row["id"] for row in await db.read()] == [1, 3]
    assert await db.count() == 2
    assert await db.update({"age": {"$ne": 20}}, {"age": 0}) == 1
    assert conn.value_batches[0]["data"] == [{"range": "'t'!B5", "values": [[0]]}]


async def test_from_dataframe_writes_blanks_as_empty_cells():
    pd = pytest.importorskip("pandas")
    db, conn = manager([["id", "name", "age", "active", "day", "at"]], full_schema())
    frame = pd.DataFrame({"id": [1, 2], "at": [pd.Timestamp("2026-01-01"), None]})
    frame["name"] = ["Ann", float("nan")]
    assert await db.from_dataframe(frame) == 2
    assert conn.appended == [
        [[1, "Ann", "", "", "", "2026-01-01T00:00:00"], [2, "", "", "", "", ""]]
    ]
