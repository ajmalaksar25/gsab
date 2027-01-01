"""GSAB MCP server: expose a Google Sheet as a database to an MCP host."""

from copy import copy
from dataclasses import replace
from typing import Any

from mcp.server.fastmcp import FastMCP

from ..core.connection import SheetConnection
from ..core.policy import AccessPolicy
from ..core.schema import Field, FieldType, Schema, _convert_string
from ..core.sheet_manager import SheetManager
from ..exceptions.custom_exceptions import ValidationError
from ..utils.errors import execute


class _ServerState:
    def __init__(self, policy: AccessPolicy):
        self.policy = policy
        self.managers: dict[str, SheetManager] = {}

    async def attach(self, sheet_id: str) -> SheetManager:
        """Bind a SheetManager to a sheet; its text columns follow the live header."""
        manager = self.managers.get(sheet_id)
        if manager is None or sheet_id not in manager._created_ids:
            self.policy.ensure_sheet_allowed(sheet_id)
        if manager is None:
            manager = await self._bind(sheet_id)
        await manager._refresh_headers()
        known = manager.schema
        names = list(dict.fromkeys(manager._headers))
        if names and names != [field.name for field in known.fields]:
            manager = copy(manager)
            fields = [
                known.get_field(name) or Field(name, FieldType.STRING, required=False)
                for name in names
            ]
            manager.schema = Schema(known.name, fields)
        elif not names and not known.fields:
            raise ValidationError(f"Sheet {sheet_id} has no header row to infer columns from.")
        self.managers[sheet_id] = manager
        return manager

    async def _bind(self, sheet_id: str) -> SheetManager:
        conn = SheetConnection()
        await conn.connect()
        meta = await execute(
            conn.service.spreadsheets().get(
                spreadsheetId=sheet_id, fields="sheets.properties(sheetId,title)"
            ),
            budget=conn._reads,
            op="mcp_attach",
        )
        tab = meta["sheets"][0]["properties"]["title"]
        return SheetManager(conn, Schema(tab, []), policy=self.policy, sheet_id=sheet_id)


def _url(sheet_id: str) -> str:
    return f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit"


def _stringify_row(row: dict[str, Any]) -> dict[str, str]:
    return {k: ("" if v is None else _convert_string(v)) for k, v in row.items()}


def _sheet_schema(columns: list[str], primary_key: str | None) -> Schema:
    if primary_key is not None and primary_key not in columns:
        raise ValidationError(
            f"primary_key {primary_key!r} must be one of the columns: {', '.join(columns)}."
        )
    return Schema(
        "data",
        [
            Field(name, FieldType.STRING, required=False, primary_key=name == primary_key)
            for name in columns
        ],
    )


def _make_tools(state: _ServerState) -> dict[str, tuple]:
    async def create_sheet(
        title: str, columns: list[str], primary_key: str | None = None
    ) -> dict[str, str]:
        """Create a new Google Sheet (one tab) with these columns; return its id and URL."""
        schema = _sheet_schema(columns, primary_key)
        db = SheetManager(SheetConnection(), schema, policy=state.policy)
        sheet_id = await db.create_sheet(title)
        state.managers[sheet_id] = db
        return {"sheet_id": sheet_id, "url": _url(sheet_id)}

    async def columns(sheet_id: str) -> list[str]:
        """List the column names (header row) of a sheet."""
        db = await state.attach(sheet_id)
        return [f.name for f in db.schema.fields]

    async def insert(sheet_id: str, row: dict[str, Any]) -> str:
        """Insert one row (a dict of column -> value) into the sheet."""
        db = await state.attach(sheet_id)
        await db.insert(_stringify_row(row))
        return "inserted 1 row"

    async def read(
        sheet_id: str, filters: dict[str, Any] | None = None, limit: int | None = None
    ) -> list[dict[str, Any]]:
        """Read rows as dicts, optionally filtered by equality or operator expressions.

        Filters are ANDed; {"$or": [filter, filter]} matches rows that match any of them.
        """
        db = await state.attach(sheet_id)
        rows = await db.read(filters)
        return rows[:limit] if limit is not None else rows

    async def update(
        sheet_id: str,
        filters: dict[str, Any],
        changes: dict[str, Any],
        expect: dict[str, Any] | None = None,
    ) -> str:
        """Update rows matching ``filters``, applying ``changes``. Returns the count changed.

        ``filters`` work as in ``read``, including ``$or``. Pass the values you last read
        in ``expect`` to cancel the whole operation if any matching row differs.
        """
        db = await state.attach(sheet_id)
        n = await db.update(filters, _stringify_row(changes), expect=expect)
        return f"updated {n} row(s)"

    async def delete(
        sheet_id: str,
        filters: dict[str, Any],
        confirm: bool = False,
        expect: dict[str, Any] | None = None,
    ) -> str:
        """Delete rows matching filters; pass confirm=True when policy requires it.

        ``filters`` work as in ``read``, including ``$or``. Pass the values you last read
        in ``expect`` to cancel the whole operation if any matching row differs.
        """
        db = await state.attach(sheet_id)
        n = await db.delete(filters, confirm=confirm, expect=expect)
        return f"Deleted {n} row(s) from '{db.schema.name}'. WARNING: permanent, cannot be undone."

    async def upsert(sheet_id: str, row: dict[str, Any], key: str | None = None) -> str:
        """Insert ``row``, or update the existing row with the same key (insert-or-update)."""
        db = await state.attach(sheet_id)
        return await db.upsert(_stringify_row(row), key=key)

    async def query(sheet_id: str, sql: str) -> list[dict[str, Any]]:
        """Run a server-side Google Visualization query. Columns are letters (A, B, ...)."""
        db = await state.attach(sheet_id)
        return await db.query(sql)

    async def share(sheet_id: str, role: str | None = None) -> dict[str, str]:
        """Make the sheet accessible to anyone with the link; return the shareable URL."""
        db = await state.attach(sheet_id)
        url = await db.share(role=role)
        return {"url": url, "csv_url": db.csv_url, "role": state.policy.resolve_share_role(role)}

    return {
        "read": (columns, read, query),
        "write": (create_sheet, insert, update, delete, upsert, share),
    }


def build_server(*, read_only: bool = False, policy: AccessPolicy | None = None) -> FastMCP:
    """Build the GSAB MCP server, bound to an AccessPolicy."""
    base_policy = policy or AccessPolicy()
    state = _ServerState(replace(base_policy, read_only=True) if read_only else base_policy)
    tools = _make_tools(state)
    server = FastMCP("gsab")
    for fn in tools["read"]:
        server.tool()(fn)
    if not state.policy.read_only:
        for fn in tools["write"]:
            server.tool()(fn)
    server._gsab_state = state
    server._gsab_tools = tools
    return server


mcp = build_server()


def main(read_only: bool = False, policy_path: str | None = None) -> None:
    """Run the GSAB MCP server over stdio, optionally under an AccessPolicy profile."""
    policy = AccessPolicy.load(policy_path) if policy_path else None
    build_server(read_only=read_only, policy=policy).run()


if __name__ == "__main__":
    main()
