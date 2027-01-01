import pytest

from gsab import AccessPolicy, Field, FieldType, Schema
from gsab.exceptions import PolicyError
from tests.conftest import FakeConnection, GvizResponse, GvizSession, Request

ToolError = pytest.importorskip("mcp.server.fastmcp.exceptions").ToolError


class FakeMCPManager:
    def __init__(self):
        self.schema = Schema(
            "data",
            [
                Field("id", FieldType.STRING, required=False),
                Field("value", FieldType.STRING, required=False),
            ],
        )
        self._created_ids = set()
        self._headers = ["id", "value"]
        self.delete_calls = []
        self.update_calls = []
        self.upsert_calls = []

    async def _refresh_headers(self):
        return None

    async def delete(self, filters, *, confirm=False, expect=None):
        self.delete_calls.append((filters, confirm))
        return 1

    async def update(self, filters, changes, *, expect=None):
        self.update_calls.append((filters, changes))
        return 1

    async def upsert(self, row, *, key=None):
        self.upsert_calls.append((row, key))
        return "updated"

    async def read(self, filters):
        return [{"id": "1"}, {"id": "2"}]


def server_module():
    from gsab.mcp import server

    return server


def tool(server, group, name):
    return next(fn for fn in server._gsab_tools[group] if fn.__name__ == name)


async def test_manager_cache_is_scoped_per_built_server_and_rechecks_allowlist():
    server = server_module()
    first = server.build_server()
    second = server.build_server()
    first._gsab_state.managers["S"] = FakeMCPManager()
    assert "S" not in second._gsab_state.managers

    policy = AccessPolicy(allowed_sheets=["S"])
    cached_server = server.build_server(policy=policy)
    state = cached_server._gsab_state
    fake = FakeMCPManager()
    state.managers["S"] = fake
    assert await state.attach("S") is fake
    policy.allowed_sheets.remove("S")
    with pytest.raises(PolicyError):
        await state.attach("S")


def test_read_only_server_does_not_mutate_the_supplied_policy():
    server = server_module()
    policy = AccessPolicy()
    server.build_server(read_only=True, policy=policy)
    assert policy.read_only is False


async def test_delete_exposes_confirm_and_passes_it_through():
    server = server_module()
    mcp_server = server.build_server()
    fake = FakeMCPManager()
    mcp_server._gsab_state.managers["S"] = fake
    delete_schema = next(
        tool.inputSchema for tool in await mcp_server.list_tools() if tool.name == "delete"
    )
    assert "confirm" in delete_schema["properties"]
    assert "confirm" not in delete_schema.get("required", [])
    result = await tool(mcp_server, "write", "delete")("S", {"id": "1"}, confirm=True)
    assert fake.delete_calls == [({"id": "1"}, True)]
    assert "Deleted 1 row(s)" in result


async def test_update_and_upsert_json_nulls_become_empty_sheet_cells():
    server = server_module()
    mcp_server = server.build_server()
    fake = FakeMCPManager()
    mcp_server._gsab_state.managers["S"] = fake
    await tool(mcp_server, "write", "update")("S", {"id": "1"}, {"value": None})
    await tool(mcp_server, "write", "upsert")("S", {"id": "1", "value": None})
    assert fake.update_calls == [({"id": "1"}, {"value": ""})]
    assert fake.upsert_calls == [({"id": "1", "value": ""}, None)]


async def test_read_limit_zero_returns_no_rows():
    server = server_module()
    mcp_server = server.build_server()
    fake = FakeMCPManager()
    mcp_server._gsab_state.managers["S"] = fake
    assert await tool(mcp_server, "read", "read")("S", limit=0) == []


async def test_attach_reads_full_header_with_fields_mask_and_quoted_tab(monkeypatch):
    server = server_module()
    headers = [f"c{i}" for i in range(28)]
    metadata_kwargs = []
    value_ranges = []

    class Values:
        def get(self, *, spreadsheetId, range, **kwargs):
            value_ranges.append(range)
            return Request({"values": [headers]})

    class Spreadsheets:
        def get(self, *, spreadsheetId, **kwargs):
            metadata_kwargs.append(kwargs)
            return Request({"sheets": [{"properties": {"title": "My Tab", "sheetId": 7}}]})

        def values(self):
            return Values()

    class Service:
        def spreadsheets(self):
            return Spreadsheets()

    class Conn:
        _reads = None

        def __init__(self):
            self.service = Service()
            self.credentials = object()

        def is_connected(self):
            return True

        async def connect(self):
            return None

    conn = Conn()
    monkeypatch.setattr(server, "SheetConnection", lambda: conn)
    state = server._ServerState(AccessPolicy())
    db = await state.attach("SHEET")
    assert [field.name for field in db.schema.fields] == headers
    assert value_ranges == ["'My Tab'!1:1"]
    assert metadata_kwargs == [{"fields": "sheets.properties(sheetId,title)"}]


def test_tools_registered_and_read_only_servers_omit_write_tools():
    server = server_module()
    expected = {
        "create_sheet",
        "columns",
        "insert",
        "read",
        "update",
        "delete",
        "upsert",
        "query",
        "share",
    }
    assert expected <= {tool.name for tool in server.mcp._tool_manager.list_tools()}
    assert server.mcp.name == "gsab"
    write_tools = {"create_sheet", "insert", "update", "delete", "upsert", "share"}
    for built in (
        server.build_server(read_only=True),
        server.build_server(policy=AccessPolicy(read_only=True)),
    ):
        names = {tool.name for tool in built._tool_manager.list_tools()}
        assert {"columns", "read", "query"} <= names
        assert names.isdisjoint(write_tools)


async def test_attach_enforces_allowlist_before_network():
    server = server_module()
    built = server.build_server(policy=AccessPolicy(allowed_sheets=["ALLOWED"]))
    with pytest.raises(PolicyError):
        await built._gsab_state.attach("NOT_ALLOWED")


def attached(monkeypatch, grid):
    server = server_module()
    conn = FakeConnection(grid)
    monkeypatch.setattr(server, "SheetConnection", lambda: conn)
    return server.build_server(), conn


async def test_filters_use_the_same_text_form_as_stored_rows(monkeypatch):
    built, conn = attached(monkeypatch, [["id", "age"], ["1", "9"], ["2", "31"], ["3", "x"]])
    read = tool(built, "read", "read")
    assert [row["id"] for row in await read("S", {"id": 1})] == ["1"]
    assert [row["id"] for row in await read("S", {"age": {"$gt": 9.5}})] == ["2"]
    assert await tool(built, "write", "update")("S", {"id": 2}, {"age": 40.0}) == "updated 1 row(s)"
    assert conn.value_batches[0]["data"] == [{"range": "'t'!B3", "values": [["40"]]}]
    await tool(built, "write", "delete")("S", {"id": {"$nin": [1, 2]}})
    ranges = [r["deleteDimension"]["range"]["startIndex"] for r in conn.batched[0]["requests"]]
    assert ranges == [3]


async def test_columns_moved_or_renamed_while_running_are_followed(monkeypatch):
    built, conn = attached(monkeypatch, [["id", "name"], ["1", "Ann"]])
    assert await tool(built, "read", "columns")("S") == ["id", "name"]
    in_progress = built._gsab_state.managers["S"]
    conn.grid = [["full name", "id"], ["Ann", "1"]]
    assert await tool(built, "read", "columns")("S") == ["full name", "id"]
    assert list(in_progress.schema._field_map) == ["id", "name"]
    await tool(built, "write", "insert")("S", {"id": 2, "full name": "Bob"})
    assert conn.appended == [[["Bob", "2"]]]
    assert conn.updated == []


async def test_query_returns_numbers_and_dates_in_text_columns_as_read_does(monkeypatch):
    built, conn = attached(monkeypatch, [["age", "due"]])
    payload = (
        '{"table":{"cols":[{"label":"age"},{"label":"due"}],"rows":'
        '[{"c":[{"v":30.0},{"v":"Date(2026,0,15)"}]}]}}'
    )
    conn.authorized_session = lambda: GvizSession([GvizResponse(200, payload)])
    rows = await tool(built, "read", "query")("S", "SELECT *")
    assert rows == [{"age": "30", "due": "2026-01-15"}]


async def test_create_sheet_rejects_a_missing_primary_key_before_creation(monkeypatch):
    built, conn = attached(monkeypatch, [])

    with pytest.raises(ToolError, match="primary_key.*typo.*id, age"):
        await built.call_tool(
            "create_sheet", {"title": "T", "columns": ["id", "age"], "primary_key": "typo"}
        )
    assert conn.created_bodies == [] and not built._gsab_state.managers
    await built.call_tool(
        "create_sheet", {"title": "T", "columns": ["id", "age"], "primary_key": "id"}
    )
    schema = built._gsab_state.managers["CREATED"].schema
    assert schema.primary_key == "id"
    assert schema.get_field("id").required and not schema.get_field("age").required


async def test_mcp_reports_unknown_filter_and_available_fields(monkeypatch):
    built, conn = attached(monkeypatch, [["id", "age"], ["1", "30"]])

    with pytest.raises(ToolError, match="Unknown field.*typo.*Fields: id, age"):
        await built.call_tool(
            "read", {"sheet_id": "S", "filters": {"$or": [{"id": 1}, {"typo": 1}]}}
        )
    assert conn.get_ranges == ["'t'!1:1"]


@pytest.mark.parametrize("name", ["update", "delete"])
async def test_mcp_writes_check_expect(monkeypatch, name):
    built, conn = attached(monkeypatch, [["id", "age"], ["1", "30"]])

    args = {"sheet_id": "S", "filters": {"id": 1}, "expect": {"age": 29}}
    if name == "update":
        args["changes"] = {"age": 31}
    with pytest.raises(ToolError, match="re-read|Re-read"):
        await built.call_tool(name, args)
    assert not conn.value_batches and not conn.batched
    await built.call_tool(name, {**args, "expect": {"age": 30}})
    assert conn.value_batches if name == "update" else conn.batched
