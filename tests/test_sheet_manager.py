import asyncio
import ssl
import threading

import pytest
from cryptography.fernet import Fernet

import gsab.core.sheet_manager as sheet_manager_module
from gsab import AccessPolicy, Field, FieldType, Schema, SheetManager
from gsab.core.sheet_manager import _col_letter, _quote_tab
from gsab.exceptions import APIError, NotFoundError, PolicyError, ValidationError
from gsab.exceptions import ConnectionError as GSABConnectionError
from tests.conftest import (
    FailingThenOK,
    FakeConnection,
    Request,
    full_schema,
    manager,
    pk_schema,
)


def wide_schema(tab="t", count=28):
    return Schema(tab, [Field(f"c{i}", FieldType.STRING, required=False) for i in range(count)])


class ClosingConnection(FakeConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.close_calls = 0

    async def close(self):
        self.close_calls += 1


class FakeDrive:
    def __init__(self, *, fail_delete=False):
        self.calls = []
        self.fail_delete = fail_delete

    def permissions(self):
        return self

    def files(self):
        return self

    def create(self, **kwargs):
        self.calls.append(("create", kwargs))
        return Request({"id": "anyoneWithLink"})

    def get(self, **kwargs):
        self.calls.append(("get", kwargs))
        return Request({"webViewLink": "https://docs.google.com/spreadsheets/d/SHEET/edit"})

    def delete(self, **kwargs):
        self.calls.append(("delete", kwargs))
        if self.fail_delete:
            return FailingDriveDelete()
        return Request({})


class FailingDriveDelete:
    def execute(self):
        raise APIError("accessNotConfigured: Drive API has not been used")


async def test_constructor_sheet_id_and_async_context_manager_manage_connection_lifetime():
    conn = ClosingConnection([["id", "age"]], connected=False)
    db = SheetManager(conn, pk_schema(), sheet_id="SHEET")
    assert db.sheet_id == "SHEET"
    async with db as entered:
        assert entered is db
    assert conn.connect_calls == 1
    assert conn.close_calls == 1


async def test_create_sheet_sizes_grid_caches_tab_and_emits_activity():
    conn = FakeConnection([["c0"]])
    events = []
    db = SheetManager(conn, wide_schema(), policy=AccessPolicy(on_activity=events.append))
    assert await db.create_sheet("wide") == "CREATED"
    body = conn.created_bodies[0]
    assert body["properties"]["title"] == "wide"
    assert body["sheets"][0]["properties"]["gridProperties"]["columnCount"] == 30
    assert events == [{"op": "create_sheet", "sheet_id": "CREATED", "title": "wide"}]


async def test_create_tab_writes_header_caches_id_and_emits_activity():
    reply = {"replies": [{"addSheet": {"properties": {"sheetId": 42}}}]}
    conn = FakeConnection([["id"]], batch_reply=reply)
    events = []
    db = SheetManager(
        conn, full_schema(), sheet_id="SHEET", policy=AccessPolicy(on_activity=events.append)
    )
    assert await db.create_tab() == 42
    assert conn.batched[0]["requests"][0]["addSheet"]["properties"]["title"] == "t"
    assert conn.updated[0]["range"] == "'t'!A1:F1"
    assert conn.updated[0]["body"]["values"] == [["id", "name", "age", "active", "day", "at"]]
    assert db._tab_id_cache[("SHEET", "t")] == 42
    assert events == [{"op": "create_tab", "sheet_id": "SHEET", "tab": "t", "tab_id": 42}]


async def test_create_tab_remembers_the_tab_only_once_its_header_is_written(monkeypatch):
    reply = {"replies": [{"addSheet": {"properties": {"sheetId": 42}}}]}
    db = SheetManager(FakeConnection([], batch_reply=reply), pk_schema(), sheet_id="SHEET")

    async def fail(names, after=()):
        raise APIError("header write failed")

    monkeypatch.setattr(db, "_write_header", fail)
    with pytest.raises(APIError):
        await db.create_tab()
    assert db._tab_id_cache == {}


async def test_another_spreadsheet_starts_with_no_known_columns():
    db, conn = manager([["age", "id"], [20, 1]])
    await db.read()
    assert db.column("id") == "B"
    db.sheet_id = "OTHER"
    assert db.column("id") == "A"


async def test_create_and_ensure_tab_policy_missing_and_header_repair_paths():
    unbound = SheetManager(FakeConnection([["id"]]), full_schema())
    with pytest.raises(ValidationError):
        await unbound.create_tab()

    readonly = SheetManager(
        FakeConnection([["id"]]),
        full_schema(),
        sheet_id="SHEET",
        policy=AccessPolicy(read_only=True),
    )
    with pytest.raises(PolicyError):
        await readonly.create_tab()

    db, conn = manager([["id", "age"]], full_schema())
    assert await db.ensure_tab() == 7
    assert conn.batched == []

    reply = {"replies": [{"addSheet": {"properties": {"sheetId": 43}}}]}
    missing = FakeConnection([["id"]], batch_reply=reply)
    missing.metadata = {"sheets": [{"properties": {"title": "other", "sheetId": 3}}]}
    created = SheetManager(missing, full_schema(), sheet_id="SHEET")
    assert await created.ensure_tab() == 43

    blank = FakeConnection([])
    repairing = SheetManager(blank, full_schema(), sheet_id="SHEET")
    assert await repairing.ensure_tab() == 7
    assert blank.updated[-1]["body"]["values"] == [["id", "name", "age", "active", "day", "at"]]


@pytest.mark.parametrize(
    "tab,expected", [(None, ("first", 10)), (1, ("people", 20)), ("people", ("people", 20))]
)
async def test_from_sheet_connects_infers_schema_and_binds_tab(tab, expected):
    conn = FakeConnection([["id", "name"]], connected=False)
    conn.metadata = {
        "sheets": [
            {"properties": {"title": "first", "sheetId": 10}},
            {"properties": {"title": "people", "sheetId": 20}},
        ]
    }
    db = await SheetManager.from_sheet(conn, "SHEET", tab=tab)
    title, tab_id = expected
    assert conn.connect_calls == 1
    assert db.schema.name == title
    assert [(field.name, field.field_type, field.required) for field in db.schema.fields] == [
        ("id", FieldType.STRING, False),
        ("name", FieldType.STRING, False),
    ]
    assert db._tab_id_cache[("SHEET", title)] == tab_id
    assert db.csv_url.endswith(f"&gid={tab_id}")


async def test_from_sheet_rejects_missing_blank_duplicate_and_untitled_headers():
    conn = FakeConnection([["id"]])
    with pytest.raises(NotFoundError):
        await SheetManager.from_sheet(conn, "SHEET", tab="missing")
    for grid in ([[]], [["id", ""]], [["id", "id"]]):
        with pytest.raises(ValidationError):
            await SheetManager.from_sheet(FakeConnection(grid), "SHEET")
    with pytest.raises(ValidationError):
        await SheetManager.from_sheet(FakeConnection([["id"]]), "")


async def test_csv_url_resolves_gid_once_then_uses_cache():
    db, conn = manager([["id", "age"]])
    assert db.csv_url == "https://docs.google.com/spreadsheets/d/SHEET/export?format=csv"
    assert await db.get_csv_url() == (
        "https://docs.google.com/spreadsheets/d/SHEET/export?format=csv&gid=7"
    )
    assert db.csv_url.endswith("&gid=7")
    assert len(conn.metadata_kwargs) == 1


def test_column_letters_and_tab_quoting_support_wide_and_quoted_names():
    assert [_col_letter(i) for i in (0, 25, 26, 27, 51, 52)] == ["A", "Z", "AA", "AB", "AZ", "BA"]
    assert _quote_tab("My Tab") == "'My Tab'"
    assert _quote_tab("Ada's Data") == "'Ada''s Data'"
    with pytest.raises(ValidationError):
        _col_letter(-1)


async def test_wide_columns_and_quoted_tabs_use_correct_a1_ranges_without_metadata():
    tab = "Ada's Data"
    header = [f"c{i}" for i in range(28)]
    conn = FakeConnection([header, ["key"] + [""] * 27], tab=tab)
    db = SheetManager(conn, wide_schema(tab), sheet_id="SHEET")
    assert db.column("c26") == "AA"
    assert db.column("c27") == "AB"
    assert await db.update({"c0": "key"}, {"c26": "wide", "c27": "wider"}) == 1
    assert conn.value_batches[0]["data"] == [
        {"range": "'Ada''s Data'!AA2", "values": [["wide"]]},
        {"range": "'Ada''s Data'!AB2", "values": [["wider"]]},
    ]
    assert conn.metadata_kwargs == []
    await db.insert({"c0": "new"})
    assert conn.append_ranges[-1] == "'Ada''s Data'!A:A"
    await db.read()
    assert conn.get_ranges[-1] == "'Ada''s Data'"


async def test_tab_id_is_cached_fields_masked_invalidated_and_cleared_on_delete(monkeypatch):
    conn = FakeConnection([["id"], [1]])
    db = SheetManager(conn, Schema("t", [Field("id", FieldType.INTEGER, required=False)]))
    db.sheet_id = "SHEET"
    assert await db._tab_id() == 7
    assert await db._tab_id() == 7
    assert conn.metadata_kwargs == [{"fields": "sheets.properties(sheetId,title)"}]
    db.sheet_id = "OTHER"
    assert await db._tab_id() == 7
    assert len(conn.metadata_kwargs) == 2

    drive = FakeDrive()
    monkeypatch.setattr(db, "_drive", lambda: drive)
    await db.delete_sheet(confirm=True)
    assert db.sheet_id is None
    assert db._tab_id_cache == {}


async def test_delete_sheet_fallback_clears_wide_quoted_tab(monkeypatch):
    tab = "Ada's Data"
    conn = FakeConnection([[f"c{i}" for i in range(28)]], tab=tab)
    db = SheetManager(conn, wide_schema(tab), sheet_id="SHEET")
    monkeypatch.setattr(db, "_drive", lambda: FakeDrive(fail_delete=True))
    await db.delete_sheet(confirm=True)
    assert conn.cleared == ["'Ada''s Data'!A2:AB"]
    assert db.sheet_id is None


async def test_delete_sheet_fallback_clears_columns_the_schema_does_not_have(monkeypatch):
    db, conn = manager([["notes", "id", "age"], ["x", 1, 20, "no header"]])
    monkeypatch.setattr(db, "_drive", lambda: FakeDrive(fail_delete=True))
    await db.delete_sheet(confirm=True)
    assert conn.cleared == ["'t'!A2:D"]

    db, conn = manager([[], [1, 2, 3, 4, 5]])
    monkeypatch.setattr(db, "_drive", lambda: FakeDrive(fail_delete=True))
    await db.delete_sheet(confirm=True)
    assert conn.cleared == ["'t'!A2:E"]


async def test_drive_client_is_built_off_loop_once_and_reused(monkeypatch):
    main_thread = threading.get_ident()
    calls = []

    def fake_build(*args, **kwargs):
        calls.append((threading.get_ident(), args))
        return object()

    monkeypatch.setattr(sheet_manager_module, "build", fake_build)
    db = SheetManager(FakeConnection([["id"]]), pk_schema())
    assert await db._drive_async() is db._drive()
    assert len(calls) == 1
    assert calls[0][0] != main_thread


async def test_chart_builds_wide_series_counts_real_extent_and_validates_input():
    reply = {"replies": [{"addChart": {"chart": {"chartId": 456}}}]}
    header = [f"c{i}" for i in range(28)]
    conn = FakeConnection([header, ["key"] + [""] * 26 + [7], [""] * 28], batch_reply=reply)
    db = SheetManager(conn, wide_schema(), sheet_id="SHEET")
    with pytest.raises(ValidationError):
        await db.chart(x="c0", y=[], kind="PIE")
    with pytest.raises(ValidationError, match="exactly one"):
        await db.chart(x="c0", y=["c1", "c2"], kind="PIE")
    with pytest.raises(ValidationError):
        await db.chart(x="c0", y="missing")
    with pytest.raises(ValidationError):
        await db.chart(x="c0", y="c1", kind="unknown")
    assert await db.chart(x="c0", y="c27", kind="line", title="Wide") == 456
    chart = conn.batched[-1]["requests"][0]["addChart"]["chart"]
    assert chart["spec"]["title"] == "Wide"
    assert chart["spec"]["basicChart"]["chartType"] == "LINE"
    domain = chart["spec"]["basicChart"]["domains"][0]["domain"]["sourceRange"]["sources"][0]
    assert (domain["startColumnIndex"], domain["endColumnIndex"]) == (0, 1)
    series = chart["spec"]["basicChart"]["series"][0]["series"]["sourceRange"]["sources"][0]
    assert (series["startColumnIndex"], series["endColumnIndex"], series["endRowIndex"]) == (
        27,
        28,
        3,
    )


@pytest.mark.parametrize(
    ("kind", "axis", "types"),
    [
        ("bar", "BOTTOM_AXIS", [None, None]),
        ("combo", "LEFT_AXIS", ["COLUMN", "LINE"]),
        ("area", "LEFT_AXIS", [None, None]),
    ],
)
async def test_chart_series_carry_the_axis_and_type_google_requires(kind, axis, types):
    reply = {"replies": [{"addChart": {"chart": {"chartId": 1}}}]}
    db, conn = manager([["id", "name", "age"], [1, "Ann", 3]], full_schema(), batch_reply=reply)
    await db.chart(x="name", y=["id", "age"], kind=kind)
    chart = conn.batched[-1]["requests"][0]["addChart"]["chart"]["spec"]["basicChart"]
    assert [series["targetAxis"] for series in chart["series"]] == [axis, axis]
    assert [series.get("type") for series in chart["series"]] == types


async def test_chart_uses_the_live_position_of_a_moved_column():
    reply = {"replies": [{"addChart": {"chart": {"chartId": 1}}}]}
    db, conn = manager([["age", "note", "id"], [20, "", 1]], batch_reply=reply)
    await db.chart(x="id", y="age")
    chart = conn.batched[-1]["requests"][0]["addChart"]["chart"]["spec"]["basicChart"]
    domain = chart["domains"][0]["domain"]["sourceRange"]["sources"][0]
    series = chart["series"][0]["series"]["sourceRange"]["sources"][0]
    assert (domain["startColumnIndex"], series["startColumnIndex"]) == (2, 0)


async def test_chart_requires_data_rows():
    db, _ = manager([["id", "age"]])
    with pytest.raises(ValidationError, match="No data rows"):
        await db.chart(x="id", y="age")


async def test_share_unshare_roles_and_errors_use_drive_api(monkeypatch):
    db, _ = manager([["id", "age"]])
    drive = FakeDrive()
    monkeypatch.setattr(db, "_drive", lambda: drive)
    assert await db.share() == "https://docs.google.com/spreadsheets/d/SHEET/edit"
    await db.share(role="editor")
    await db.share(role="commenter")
    roles = [call[1]["body"]["role"] for call in drive.calls if call[0] == "create"]
    assert roles == ["reader", "writer", "commenter"]
    await db.unshare()
    assert drive.calls[-1][1]["permissionId"] == "anyoneWithLink"
    with pytest.raises(ValidationError):
        await db.share(role="owner")


async def test_lifecycle_operations_are_policy_gated():
    for policy in (AccessPolicy(read_only=True), AccessPolicy(allowed_sheets=["OTHER"])):
        db = SheetManager(FakeConnection([["id", "age"], [1, 20]]), pk_schema(), policy=policy)
        db.sheet_id = "SHEET"
        calls = [
            lambda db=db: db.chart(x="id", y="age"),
            lambda db=db: db.rename_sheet("new"),
            lambda db=db: db.unshare(),
            lambda db=db: db.delete_sheet(confirm=True),
        ]
        for call in calls:
            with pytest.raises(PolicyError):
                await call()


async def test_delete_sheet_requires_confirmation_when_policy_demands_it():
    db = SheetManager(
        FakeConnection([["id", "age"], [1, 20]]),
        pk_schema(),
        sheet_id="SHEET",
        policy=AccessPolicy(confirm_destructive=True),
    )
    with pytest.raises(PolicyError):
        await db.delete_sheet()


async def test_chart_rename_unshare_and_delete_sheet_emit_activity(monkeypatch):
    events = []
    reply = {"replies": [{"addChart": {"chart": {"chartId": 99}}}]}
    conn = FakeConnection([["id", "age"], [1, 20]], batch_reply=reply)
    db = SheetManager(
        conn, pk_schema(), sheet_id="SHEET", policy=AccessPolicy(on_activity=events.append)
    )
    monkeypatch.setattr(db, "_drive", lambda: FakeDrive())
    assert await db.chart(x="id", y="age") == 99
    await db.rename_sheet("renamed")
    await db.unshare()
    await db.delete_sheet(confirm=True)
    assert [event["op"] for event in events] == ["chart", "rename_sheet", "unshare", "delete_sheet"]


async def test_watch_emits_initial_snapshot_diffs_and_skips_blank_keys():
    conn = FakeConnection([["id", "age"], ["", 20], [2, 30]])
    db = SheetManager(conn, pk_schema(required=False), sheet_id="SHEET")
    watcher = db.watch(interval=0.001)
    assert await watcher.__anext__() == {
        "added": [{"id": 2, "age": 30}],
        "updated": [],
        "removed": [],
    }
    conn.grid = [["id", "age"], ["", 20], [2, 31], [3, 40]]
    assert await watcher.__anext__() == {
        "added": [{"id": 3, "age": 40}],
        "updated": [{"id": 2, "age": 31}],
        "removed": [],
    }
    conn.grid = [["id", "age"], ["", 20]]
    assert await watcher.__anext__() == {
        "added": [],
        "updated": [],
        "removed": [{"id": 2, "age": 31}, {"id": 3, "age": 40}],
    }
    await watcher.aclose()


async def test_watch_recovers_from_transient_poll_errors(monkeypatch):
    db, _ = manager([["id"], [1]])
    calls = 0

    async def flaky_read(filters=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise GSABConnectionError("temporary drop")
        return [{"id": 1}]

    monkeypatch.setattr(db, "read", flaky_read)
    watcher = db.watch(interval=0.001)
    assert await asyncio.wait_for(watcher.__anext__(), 1) == {
        "added": [{"id": 1}],
        "updated": [],
        "removed": [],
    }
    await watcher.aclose()


async def test_watch_stops_on_a_certificate_failure(monkeypatch):
    db, _ = manager([["id", "age"], [1, 20]])
    request = FailingThenOK(ssl.SSLCertVerificationError(1, "certificate verify failed"), fails=99)

    async def read(filters=None):
        return await sheet_manager_module.execute(request)

    monkeypatch.setattr(db, "read", read)
    with pytest.raises(GSABConnectionError, match="certificate"):
        await asyncio.wait_for(db.watch(interval=0.001).__anext__(), 1)


async def test_query_coerces_schema_columns_and_reuses_authorized_session(monkeypatch):
    conn = FakeConnection([["id", "age"]])
    conn.credentials = object()
    session = object()
    conn.authorized_session = lambda: session
    seen = {}

    async def fake_gviz(credentials, spreadsheet_id, sql, *, sheet=None, session=None, **kwargs):
        seen.update(credentials=credentials, sheet=sheet, session=session, sql=sql)
        return [{"id": 1.0, "age": 20.0, "avg age": 25.0}]

    monkeypatch.setattr("gsab.core.query.run_gviz_query", fake_gviz)
    db = SheetManager(conn, pk_schema(), sheet_id="SHEET")
    assert await db.query("SELECT A, B, AVG(B)") == [{"id": 1, "age": 20, "avg age": 25.0}]
    assert seen == {
        "credentials": conn.credentials,
        "sheet": "t",
        "session": session,
        "sql": "SELECT A, B, AVG(B)",
    }


async def test_created_sheet_ids_do_not_follow_manual_sheet_id_reassignment():
    db = SheetManager(
        FakeConnection([["id", "age"], [1, 20]]),
        pk_schema(),
        policy=AccessPolicy(allowed_sheets=["OTHER"]),
    )
    db._created_ids.add("MINE")
    db.sheet_id = "MINE"
    assert len(await db.read()) == 1
    db.sheet_id = "FOREIGN"
    with pytest.raises(PolicyError):
        await db.read()


async def test_chart_refuses_encrypted_fields():
    schema = Schema(
        "t", [Field("id", FieldType.INTEGER), Field("pay", FieldType.FLOAT, encrypted=True)]
    )
    db = SheetManager(FakeConnection([["id", "pay"]]), schema, encryption_key=Fernet.generate_key())
    db.sheet_id = "SID"
    with pytest.raises(ValidationError, match="encrypted field 'pay'"):
        await db.chart(x="id", y="pay")
