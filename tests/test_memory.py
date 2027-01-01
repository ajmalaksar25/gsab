"""MemoryConnection: the real library with no Google account or network."""

import asyncio
import socket
from datetime import date

import pytest
from cryptography.fernet import Fernet

from gsab import Field, FieldType, MemoryConnection, Schema, SheetManager
from gsab.exceptions import ConflictError, DuplicateKeyError, NotFoundError, ValidationError


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("MemoryConnection must not use the network or look up credentials")

    # Not socket.connect: asyncio opens a local socket for its event loop on Windows.
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr("gsab.core.connection.resolve_credentials", refuse)
    monkeypatch.setattr("gsab.core.sheet_manager.build", refuse)


def users_schema(tab="users"):
    return Schema(
        tab,
        [
            Field("id", FieldType.INTEGER, primary_key=True),
            Field("name", FieldType.STRING, required=False),
            Field("score", FieldType.FLOAT, required=False),
            Field("day", FieldType.DATE, required=False),
            Field("tags", FieldType.JSON, required=False),
            Field("secret", FieldType.ENCRYPTED, required=False),
        ],
    )


async def database():
    db = SheetManager(MemoryConnection(), users_schema(), Fernet.generate_key().decode())
    await db.create_sheet("app")
    return db


async def test_crud_keeps_state_with_the_same_types_and_filters():
    db = await database()
    ada = await db.insert(
        {"id": 1, "name": "Ada", "score": 2.0, "day": "2026-01-15", "tags": ["x"], "secret": "s"}
    )
    await db.bulk_insert([{"id": 2, "name": "Bob"}, {"id": 3, "name": "Cyd", "score": 1.5}])
    assert await db.read({"id": "1"}) == [ada]
    assert type(ada["score"]) is float and ada["day"] == date(2026, 1, 15)
    with pytest.raises(DuplicateKeyError):
        await db.insert({"id": 1})

    assert await db.update({"$or": [{"score": None}, {"name": "Cyd"}]}, {"score": 9}) == 2
    assert [(r["id"], r["score"]) for r in await db.read(sort="id")] == [(1, 2.0), (2, 9), (3, 9)]
    assert await db.upsert({"id": 2, "name": "Bo"}) == "updated"
    assert await db.upsert({"id": 4}) == "inserted"
    assert await db.delete({"$or": [{"id": 1}, {"id": 3}]}) == 2
    assert [(r["id"], r["name"]) for r in await db.read()] == [(2, "Bo"), (4, None)]
    await db.insert({"id": 5})
    assert [r["id"] for r in await db.read()] == [2, 4, 5]

    await db.delete_sheet()
    db.sheet_id = "memory-1"
    with pytest.raises(NotFoundError):
        await db.read()


async def test_managers_share_a_connection_across_tabs_and_attach_by_id():
    conn = MemoryConnection()
    users = SheetManager(conn, users_schema(), Fernet.generate_key().decode())
    sheet_id = await users.create_sheet("app")
    orders_schema = Schema("orders", [Field("total", FieldType.INTEGER)])
    async with SheetManager(conn, orders_schema, sheet_id=sheet_id) as orders:
        await orders.ensure_tab()
        await asyncio.gather(*(orders.insert({"total": n}) for n in range(5)))
        assert sorted(r["total"] for r in await orders.read()) == [0, 1, 2, 3, 4]
    attached = await SheetManager.from_sheet(conn, sheet_id, tab="orders")
    assert await attached.count({"total": 3}) == 1
    assert (await attached.get_csv_url()).endswith(f"gid={await orders.ensure_tab()}")
    assert await users.read() == []
    assert await orders.chart(x="total", y="total") > 0
    await orders.rename_sheet("renamed")
    assert sheet_id in await orders.share()
    await orders.unshare()


async def test_a_missing_tab_is_an_error_like_google():
    db = await database()
    missing = SheetManager(db.connection, Schema("nope", [Field("a", FieldType.STRING)]))
    missing.sheet_id = db.sheet_id
    with pytest.raises(ValidationError):
        await missing.read()


async def test_server_side_queries_say_to_use_read():
    db = await database()
    with pytest.raises(ValidationError, match="read"):
        await db.query("SELECT A")
    with pytest.raises(ValidationError, match="read"):
        await db.select("id").where("id", "=", 1).run()
    for ask in (lambda q: q.where("secret", "=", "x"), lambda q: q.order_by("secret")):
        with pytest.raises(ValidationError, match="encrypted field 'secret'"):
            ask(db.select("id"))
    assert "is null" in db.select("id").where("secret", "is_null").to_sql().lower()


async def test_duplicate_key_errors_hide_encrypted_values():
    schema = Schema("t", [Field("code", FieldType.STRING, unique=True, encrypted=True)])
    db = SheetManager(MemoryConnection(), schema, Fernet.generate_key())
    await db.create_sheet("app")
    await db.insert({"code": "s3cret"})
    for rows in ([{"code": "s3cret"}], [{"code": "n3w"}, {"code": "n3w"}]):
        with pytest.raises(DuplicateKeyError, match="'code': the encrypted value") as exc:
            await db.bulk_insert(rows)
        assert "s3cret" not in str(exc.value) and "n3w" not in str(exc.value)


@pytest.mark.parametrize("kind", [FieldType.INTEGER, FieldType.BOOLEAN, FieldType.DATE])
async def test_wrong_type_errors_hide_encrypted_values(kind):
    fields = [Field("id", FieldType.INTEGER), Field("pin", kind, required=False, encrypted=True)]
    db = SheetManager(MemoryConnection(), Schema("t", fields), Fernet.generate_key())
    await db.create_sheet("app")
    await db.insert({"id": 1})
    for ask in (
        lambda: db.insert({"id": 2, "pin": "s3cret"}),
        lambda: db.update({"id": 1}, {"pin": "s3cret"}),
        lambda: db.get("s3cret", key="pin"),
    ):
        with pytest.raises(ValidationError, match="Invalid value for type") as exc:
            await ask()
        assert "s3cret" not in str(exc.value)
        assert exc.value.__cause__ is None


async def test_expect_checks_current_encrypted_values_without_printing_them():
    key = Fernet.generate_key().decode()
    db = SheetManager(MemoryConnection(), users_schema(), key)
    await db.create_sheet("app")
    await db.insert({"id": 1, "secret": "old secret", "tags": {"n": 2}})
    other = SheetManager(db.connection, users_schema(), key, sheet_id=db.sheet_id)
    await other.update({"id": 1}, {"secret": "new secret"})
    with pytest.raises(ConflictError) as exc:
        await db.update({"id": 1}, {"score": 5}, expect={"secret": "old secret", "score": None})
    assert exc.value.conflicts == [{"id": 1, "secret": "new secret", "score": None}]
    assert "new secret" not in str(exc.value) and "old secret" not in str(exc.value)
    assert (await db.get(1))["score"] is None
    with pytest.raises(ConflictError):
        await db.delete({"id": 1}, expect={"tags": {}})
    assert await db.delete({"id": 1}, expect={"secret": "new secret", "tags": {"n": 2}}) == 1
    assert await db.count() == 0
