"""`$or` in filters. Rows expected here are worked out by hand from the grid."""

from datetime import date

import pytest
from cryptography.fernet import Fernet

from gsab import AccessPolicy, Field, FieldType, Schema, SheetManager
from gsab.exceptions import PolicyError, ValidationError
from gsab.mcp.server import build_server
from tests.conftest import FakeConnection

GRID = [
    ["id", "status", "age", "active", "day"],
    [1, "open", 20, True, "2026-01-10"],
    [2, "open", "", False, "2026-02-10"],
    [3, "done", 40, True, ""],
    [4, "open", 50, False, "2026-03-10"],
    [5, "", 60, "", "2026-04-10"],
    ["", "", "", "", ""],
]

FILTERS = [
    ({"$or": [{"id": 1}, {"id": 3}]}, [1, 3]),
    ({"$or": [{"id": 1}, {"id": 3}], "status": "open"}, [1]),
    ({"status": "open", "$or": [{"age": {"$gt": 30}}, {"active": True}]}, [1, 4]),
    ({"$or": [{"id": 1, "status": "done"}, {"id": 3, "status": "done"}]}, [3]),
    ({"$or": [{"$or": [{"id": 1}, {"id": 2}], "active": False}, {"id": 5}]}, [2, 5]),
    ({"$or": []}, []),
    ({"$or": [], "status": "open"}, []),
    ({"$or": [{"age": None}, {"status": None}]}, [2, 5]),
    ({"$or": [{"age": {"$lt": 30}}, {"day": None}]}, [1, 3]),
    ({"$or": [{"id": "4"}, {"active": "false", "id": {"$in": ["2", "3"]}}]}, [2, 4]),
    ({"$or": [{"day": date(2026, 1, 10)}, {"day": {"$gte": "2026-04-01"}}]}, [1, 5]),
    ({"$or": [{"status": 'o\'pen "x" \\'}, {"status": {"$contains": "on"}}]}, [3]),
]

BAD = [
    {"$or": {"id": 1}},
    {"$or": None},
    {"$or": "id"},
    {"$or": [None]},
    {"$or": [{"id": 1}, "id"]},
    {"$or": [{"$or": {"id": 1}}]},
]


def database():
    schema = Schema(
        "t",
        [
            Field("id", FieldType.INTEGER, primary_key=True),
            Field("status", FieldType.STRING, required=False),
            Field("age", FieldType.INTEGER, required=False),
            Field("active", FieldType.BOOLEAN, required=False),
            Field("day", FieldType.DATE, required=False),
        ],
    )
    conn = FakeConnection(GRID)
    return SheetManager(conn, schema, sheet_id="SHEET"), conn


def deleted_rows(conn):
    ranges = [
        request["deleteDimension"]["range"]
        for batch in conn.batched
        for request in batch["requests"]
        if "deleteDimension" in request
    ]
    return sorted(i for r in ranges for i in range(r["startIndex"], r["endIndex"]))


def updated_cells(conn):
    return [item["range"] for batch in conn.value_batches for item in batch["data"]]


@pytest.mark.parametrize("filters,ids", FILTERS)
async def test_read_count_and_find_one(filters, ids):
    db, _ = database()
    assert [row["id"] for row in await db.read(filters)] == ids
    assert await db.count(filters) == len(ids)
    found = await db.find_one(filters)
    assert (found["id"] if found else None) == (ids[0] if ids else None)


@pytest.mark.parametrize("method", ["read", "count", "find_one", "watch", "to_dataframe"])
@pytest.mark.parametrize("filters", [{"typo": None}, {"$or": [{"id": 1}, {"$or": [{"typo": 2}]}]}])
async def test_unknown_filter_fails_before_connecting(method, filters):
    if method == "to_dataframe":
        pytest.importorskip("pandas")
    db, conn = database()
    conn.connected = False
    with pytest.raises(
        ValidationError, match="Unknown field.*typo.*Fields: id, status, age, active, day"
    ):
        if method == "watch":
            await anext(db.watch(filters=filters))
        else:
            await getattr(db, method)(filters)
    assert conn.connect_calls == 0 and conn.get_ranges == []


async def test_zero_limit_still_validates_filters():
    db, conn = database()
    with pytest.raises(ValidationError, match="Unknown field.*typo"):
        await db.read({"typo": 1}, limit=0)
    assert conn.get_ranges == []


@pytest.mark.parametrize("filters,ids", FILTERS)
async def test_delete_removes_exactly_the_matching_rows(filters, ids):
    db, conn = database()
    assert await db.delete(filters) == len(ids)
    assert deleted_rows(conn) == ids


@pytest.mark.parametrize("filters,ids", FILTERS)
async def test_update_writes_exactly_the_matching_rows(filters, ids):
    db, conn = database()
    assert await db.update(filters, {"status": "x"}) == len(ids)
    assert updated_cells(conn) == [f"'t'!B{row + 1}" for row in ids]


@pytest.mark.parametrize(
    "filters",
    [
        {"$or": [{"typo": {"$ne": 1}}]},
        {"$or": [{"id": 1}, {"$or": [{"typo": None}]}]},
    ],
)
async def test_writes_reject_an_unknown_field_inside_or(filters):
    db, conn = database()
    with pytest.raises(ValidationError, match="Unknown field.*typo"):
        await db.delete(filters)
    with pytest.raises(ValidationError, match="Unknown field.*typo"):
        await db.update(filters, {"status": "x"})
    assert conn.batched == [] and conn.value_batches == []


@pytest.mark.parametrize(
    "filters",
    [
        None,
        {},
        {"$or": [{}]},
        {"$or": [{"id": 1}, {}]},
        {"$or": [{"$or": [{}]}]},
        {"id": {}},
        {"$or": [{"id": 1}, {"id": {}}]},
    ],
)
async def test_writes_need_a_condition(filters):
    db, conn = database()
    with pytest.raises(ValidationError, match="would delete every row"):
        await db.delete(filters)
    with pytest.raises(ValidationError, match="would update every row"):
        await db.update(filters, {"status": "x"})
    assert conn.batched == [] and conn.value_batches == []
    assert len(await db.read(filters)) == len(await db.read())


async def test_a_blank_branch_beside_a_condition():
    db, _ = database()
    assert await db.update({"$or": [{}], "id": 1}, {"status": "x"}) == 1
    assert await db.update({"$or": []}, {"status": "x"}) == 0


async def test_every_row_on_purpose():
    every = [1, 2, 3, 4, 5]
    db, conn = database()
    assert await db.update_all({"status": "x"}) == 5
    assert updated_cells(conn) == [f"'t'!B{row + 1}" for row in every]
    assert await db.delete_all() == 5
    assert deleted_rows(conn) == every
    assert [next(iter(r)) for r in conn.batched[0]["requests"]] == [
        "appendDimension",
        "deleteDimension",
    ]


async def test_every_row_follows_the_policy():
    db, conn = database()
    db.policy = AccessPolicy(confirm_destructive=True)
    with pytest.raises(PolicyError, match="confirm=True"):
        await db.delete_all()
    db.policy = AccessPolicy(read_only=True)
    for call in (db.delete_all(confirm=True), db.update_all({"status": "x"})):
        with pytest.raises(PolicyError):
            await call
    assert conn.batched == [] and conn.value_batches == []


@pytest.mark.parametrize("filters", BAD)
async def test_malformed_or_is_an_error_and_writes_nothing(filters):
    db, conn = database()
    for call in (db.read(filters), db.delete(filters), db.update(filters, {"status": "x"})):
        with pytest.raises(ValidationError, match=r"\$or"):
            await call
    assert conn.batched == [] and conn.value_batches == []


async def test_or_on_an_encrypted_column():
    schema = Schema(
        "t",
        [
            Field("id", FieldType.INTEGER, primary_key=True),
            Field("secret", FieldType.ENCRYPTED, required=False),
        ],
    )
    key = Fernet.generate_key().decode()
    conn = FakeConnection([["id", "secret"]])
    db = SheetManager(conn, schema, encryption_key=key, sheet_id="SHEET")
    conn.grid = [["id", "secret"]] + [
        [i, db.encryptor.encrypt(text)] for i, text in enumerate(["a", "b", "c"], start=1)
    ]
    wanted = {"$or": [{"secret": "a"}, {"secret": {"$regex": "^c"}}]}
    assert [row["id"] for row in await db.read(wanted)] == [1, 3]
    assert await db.delete(wanted) == 2
    assert deleted_rows(conn) == [1, 3]


async def test_mcp_tools_take_or_filters():
    conn = FakeConnection([["id", "status"], ["1", "open"], ["2", "done"], ["3", "open"]])
    server = build_server()
    server._gsab_state.managers["S"] = SheetManager(
        conn,
        Schema("t", [Field(c, FieldType.STRING, required=False) for c in ("id", "status")]),
        sheet_id="S",
    )
    tools = server._gsab_tools
    read = tools["read"][1]
    _, _, update, delete, _, _ = tools["write"]
    either = {"$or": [{"id": 1}, {"id": 2}], "status": "open"}
    assert await read("S", either) == [{"id": "1", "status": "open"}]
    assert await update("S", either, {"status": "x"}) == "updated 1 row(s)"
    assert updated_cells(conn) == ["'t'!B2"]
    assert (await delete("S", either)).startswith("Deleted 1 row(s)")
    assert deleted_rows(conn) == [1]
