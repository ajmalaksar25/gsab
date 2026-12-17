import contextlib
import os

import pytest
from cryptography.fernet import Fernet

from gsab import Field, FieldType, Schema, SheetManager
from gsab.core.connection import SheetConnection
from gsab.exceptions import ValidationError

pytestmark = pytest.mark.skipif(
    os.getenv("GSAB_RUN_LIVE_TESTS") != "1",
    reason="live test — set GSAB_RUN_LIVE_TESTS=1 to run against a real Google account",
)


def live_schema(encrypted=False):
    return Schema(
        "test_data",
        [
            Field("id", FieldType.INTEGER, required=True, unique=True),
            Field("name", FieldType.STRING, required=True),
            Field("email", FieldType.STRING, required=False, pattern=r"[^@]+@[^@]+\.[^@]+"),
            Field("age", FieldType.INTEGER, required=True, min_value=0, max_value=150),
            Field("salary", FieldType.FLOAT, required=False),
            Field("is_active", FieldType.BOOLEAN, required=False),
            Field("notes", FieldType.STRING, required=False, encrypted=encrypted),
        ],
    )


def row(index, **overrides):
    value = {
        "id": index,
        "name": f"Test User {index}",
        "email": f"test{index}@example.com",
        "age": 20 + index,
        "salary": 50000.0,
        "is_active": True,
        "notes": f"Test notes {index}",
    }
    value.update(overrides)
    return value


@pytest.fixture
async def manager():
    credentials_path = os.getenv("GOOGLE_CREDENTIALS_PATH")
    if not credentials_path or not os.path.exists(credentials_path):
        pytest.skip("GOOGLE_CREDENTIALS_PATH is not set to a readable service-account file")
    connection = SheetConnection(credentials_path=credentials_path)
    await connection.connect()
    db = SheetManager(connection, live_schema(), encryption_key=Fernet.generate_key().decode())
    yield db
    if db.sheet_id:
        with contextlib.suppress(Exception):
            await db.delete_sheet(confirm=True)


async def test_live_sheet_crud_filters_validation_and_lifecycle(manager):
    await manager.create_sheet("GSAB live integration")
    await manager.rename_sheet("GSAB live integration renamed")
    for index in range(1, 6):
        await manager.insert(row(index))
    assert len(await manager.read()) == 5
    assert [record["id"] for record in await manager.read({"age": {"$gt": 22}})] == [3, 4, 5]
    assert await manager.update({"age": {"$gt": 22}}, {"salary": 60000.0}) == 3
    assert len(await manager.read({"salary": 60000.0})) == 3

    for bad_row in (
        row(10, email="invalid-email"),
        row(11, age=200),
        {"id": 12, "email": "test12@example.com"},
        row(13, id="not-an-integer"),
    ):
        with pytest.raises(ValidationError):
            await manager.insert(bad_row)

    assert await manager.delete({"age": {"$gt": 22}}) == 3
    assert len(await manager.read()) == 2


async def test_live_encryption_is_ciphertext_at_rest_and_plaintext_on_read():
    credentials_path = os.getenv("GOOGLE_CREDENTIALS_PATH")
    if not credentials_path or not os.path.exists(credentials_path):
        pytest.skip("GOOGLE_CREDENTIALS_PATH is not set to a readable service-account file")
    connection = SheetConnection(credentials_path=credentials_path)
    await connection.connect()
    db = SheetManager(
        connection, live_schema(encrypted=True), encryption_key=Fernet.generate_key().decode()
    )
    try:
        await db.create_sheet("GSAB encryption integration")
        plaintext = "SENSITIVE_DATA_123"
        await db.insert(row(1, notes=plaintext))
        raw = (
            connection.service.spreadsheets()
            .values()
            .get(spreadsheetId=db.sheet_id, range="test_data!A:Z")
            .execute()
        )
        header, stored = raw["values"][0], raw["values"][1]
        ciphertext = stored[header.index("notes")]
        assert ciphertext != plaintext
        assert db.encryptor.decrypt(ciphertext) == plaintext
        assert (await db.read({"id": 1}))[0]["notes"] == plaintext
    finally:
        if db.sheet_id:
            await db.delete_sheet(confirm=True)
