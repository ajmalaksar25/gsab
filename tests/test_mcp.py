import pytest

from gsab import AccessPolicy, Field, FieldType, Schema
from gsab.exceptions import PolicyError
from tests.conftest import Request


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


def server_module():
    pytest.importorskip("mcp")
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
        def __init__(self):
            self.service = Service()
            self.credentials = object()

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
