"""Writes return the row that read() would give back."""

from datetime import date, datetime

from cryptography.fernet import Fernet

from gsab import Field, FieldType, Schema, SheetManager
from tests.conftest import FakeConnection


def database():
    schema = Schema(
        "t",
        [
            Field("id", FieldType.INTEGER, primary_key=True, default_factory=lambda: 7),
            Field("name", FieldType.STRING, required=False),
            Field("plan", FieldType.STRING, required=False, default="free"),
            Field("price", FieldType.FLOAT, required=False),
            Field("day", FieldType.DATE, required=False),
            Field("at", FieldType.DATETIME, required=False),
            Field("tags", FieldType.JSON, required=False),
            Field("secret", FieldType.ENCRYPTED, required=False),
            Field("note", FieldType.STRING, required=False),
        ],
    )
    header = ["name", "id"]  # moved in the sheet; the other columns are added on write
    conn = FakeConnection([header])
    db = SheetManager(conn, schema, Fernet.generate_key().decode(), sheet_id="SHEET")
    return db, conn


async def test_insert_returns_the_stored_row_in_the_shape_read_returns():
    db, conn = database()
    row = await db.insert(
        {
            "name": "Ada",
            "price": 9,
            "day": "2026-01-15",
            "at": "2026-01-15T10:30:00Z",
            "tags": ("a", "b"),
            "secret": "s3",
            "note": "",
            "unknown": 1,
        }
    )
    assert row == {
        "id": 7,
        "name": "Ada",
        "plan": "free",
        "price": 9.0,
        "day": date(2026, 1, 15),
        "at": datetime.fromisoformat("2026-01-15T10:30:00+00:00"),
        "tags": ["a", "b"],
        "secret": "s3",
        "note": None,
    }
    assert type(row["price"]) is float
    calls = len(conn.get_ranges), len(conn.appended), len(conn.metadata_kwargs)

    header = ["name", "id", "plan", "price", "day", "at", "tags", "secret", "note"]
    conn.grid = [header, *conn.appended[0]]
    [stored] = await db.read()
    assert row == stored and list(row) == list(stored)
    assert calls == (2, 1, 1)  # header row, whole tab, append, column count: as before


async def test_bulk_insert_keeps_its_count_and_can_return_rows_in_input_order():
    db, _ = database()
    records = [{"id": 2, "name": "b"}, {"id": 1, "name": "a"}]
    assert await db.bulk_insert(records) == 2
    db, _ = database()
    rows = await db.bulk_insert(records, returning=True)
    assert [(row["id"], row["name"], row["plan"]) for row in rows] == [
        (2, "b", "free"),
        (1, "a", "free"),
    ]
    assert await db.bulk_insert([], returning=True) == []
    assert await db.bulk_insert([]) == 0
