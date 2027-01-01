import json

import pytest

import gsab
from gsab import Field, FieldType, Schema, ValidationError
from tests.conftest import full_schema, manager


@pytest.mark.parametrize("method", ["update", "delete"])
async def test_conflicts_stop_the_entire_write_and_report_only_stale_matches(method):
    grid = [
        ["name", "age", "id", "active"],
        ["Ann", 20, 1, True],
        ["Bob", 21, 2, True],
        ["Cal", 22, 3, False],
        ["Dan", 23, 4, True],
    ]
    db, conn = manager(grid, full_schema())
    filters = {"$or": [{"active": True}, {"id": 1}]}
    args = (filters, {"name": "new"}) if method == "update" else (filters,)
    with pytest.raises(gsab.ConflictError, match="Re-read.*try again") as exc:
        await getattr(db, method)(*args, expect={"age": "20"})
    assert isinstance(exc.value, gsab.GSABError)
    assert exc.value.conflicts == [{"id": 2, "age": 21}, {"id": 4, "age": 23}]
    assert conn.get_ranges == ["'t'"]
    assert not (conn.value_batches or conn.batched or conn.updated or conn.metadata_kwargs)


@pytest.mark.parametrize("method", ["update", "delete"])
async def test_expect_validates_before_reading_and_ignores_unmatched_rows(method):
    db, conn = manager([["id", "age"], [1, 20]], connected=False)
    args = ({"id": 2}, {"age": 30}) if method == "update" else ({"id": 2},)
    write = getattr(db, method)
    with pytest.raises(ValidationError, match="expect"):
        await write(*args, expect={})
    with pytest.raises(ValidationError, match="Unknown field.*typo.*Fields: id, age"):
        await write(*args, expect={"typo": 1})
    assert not conn.connect_calls and not conn.get_ranges
    assert await write(*args, expect={"age": 99}) == 0
    assert conn.get_ranges == ["'t'"]
    assert not conn.value_batches and not conn.batched


async def test_expect_reads_once_and_compares_typed_values_and_blank_cells():
    db, conn = manager([["id", "age"], [1, 20], [2]])
    assert await db.update({"id": 1}, {"age": 21}, expect={"age": "20"}) == 1
    assert conn.value_batches[0]["data"] == [{"range": "'t'!B2", "values": [[21]]}]
    assert await db.delete({"id": 2}, expect={"age": None}) == 1
    assert conn.batched[0]["requests"][0]["deleteDimension"]["range"]["startIndex"] == 2
    assert conn.get_ranges == ["'t'", "'t'"]


async def test_conflict_without_primary_key_includes_filter_fields():
    schema = Schema("t", [Field("name", FieldType.STRING), Field("age", FieldType.INTEGER)])
    db, _ = manager([["name", "age"], ["Ann", 20]], schema)
    with pytest.raises(gsab.ConflictError) as exc:
        await db.delete({"$or": [{"name": "Ann"}]}, expect={"age": None})
    assert exc.value.conflicts == [{"name": "Ann", "age": 20}]


async def test_manual_edit_since_last_read_blocks_update():
    db, conn = manager([["id", "age"], [1, 20]])
    previous = await db.get(1)
    conn.grid[1][1] = 21
    with pytest.raises(gsab.ConflictError) as exc:
        await db.update({"id": 1}, {"age": 22}, expect=previous)
    assert exc.value.conflicts == [{"id": 1, "age": 21}]
    assert conn.get_ranges == ["'t'", "'t'"]
    assert not conn.value_batches


@pytest.mark.parametrize(
    ("before", "after"),
    [("123", 123), (True, 1), ({"a": [True]}, {"a": [1]}), ("x", None), ("", None)],
)
async def test_expect_tells_json_types_apart(before, after):
    schema = Schema("t", [Field("id", FieldType.INTEGER), Field("data", FieldType.JSON)])
    db = gsab.SheetManager(gsab.MemoryConnection(), schema)
    await db.create_sheet("T")
    await db.insert({"id": 1, "data": json.dumps(before)})
    last = await db.find_one({"id": 1})
    assert last["data"] == before
    assert await db.update({"id": 1}, {"id": 1}, expect=last) == 1
    await db.update({"id": 1}, {"data": json.dumps(after)})
    with pytest.raises(gsab.ConflictError):
        await db.delete({"id": 1}, expect=last)


async def test_expect_reads_field_names_literally():
    db, _ = manager([["$or"], ["secret"]], Schema("t", [Field("$or", FieldType.STRING)]))
    assert await db.update_all({"$or": "secret"}) == 1
    with pytest.raises(gsab.ConflictError) as exc:
        db._check_expect([{"$or": "other"}], {"$or": "secret"}, ("$or",))
    assert "secret" not in str(exc.value)
