"""GSAB MCP server: expose a Google Sheet as a database to an MCP host.

Tools let an agent create a sheet, then insert / read / update / delete / query /
upsert / share it. Columns are treated as text (the agent works with strings); a
created sheet may declare a ``primary_key`` to unlock enforced uniqueness + upsert.

Auth uses the host's GSAB credentials (run ``gsab auth login`` once, or set
``GSAB_SERVICE_ACCOUNT``). Start with ``gsab mcp`` — add ``--read-only`` to expose
only the read / query tools (no writes, deletes or sharing).
"""

from dataclasses import replace
from typing import Any, Dict, List, Optional

from mcp.server.fastmcp import FastMCP

from ..core.connection import SheetConnection
from ..core.policy import AccessPolicy
from ..core.schema import Field, FieldType, Schema
from ..core.sheet_manager import SheetManager, _quote_tab
from ..exceptions.custom_exceptions import ValidationError
from ..utils.errors import execute


class _ServerState:
    def __init__(self, policy: AccessPolicy):
        self.policy = policy
        self.managers: Dict[str, SheetManager] = {}

    async def attach(self, sheet_id: str) -> SheetManager:
        """Bind a SheetManager to an existing sheet, inferring text columns from its header."""
        manager = self.managers.get(sheet_id)
        if manager is not None:
            if sheet_id not in getattr(manager, "_created_ids", set()):
                self.policy.ensure_sheet_allowed(sheet_id)
            return manager
        self.policy.ensure_sheet_allowed(sheet_id)
        conn = SheetConnection()
        await conn.connect()
        meta = await execute(
            conn.service.spreadsheets().get(
                spreadsheetId=sheet_id, fields="sheets.properties(sheetId,title)"
            ),
            op="mcp_attach",
        )
        tab = meta["sheets"][0]["properties"]["title"]
        res = await execute(
            conn.service.spreadsheets()
            .values()
            .get(spreadsheetId=sheet_id, range=f"{_quote_tab(tab)}!1:1"),
            op="mcp_attach",
        )
        cols = (res.get("values") or [[]])[0]
        if not cols:
            raise ValidationError(f"Sheet {sheet_id} has no header row to infer columns from.")
        schema = Schema(tab, [Field(c, FieldType.STRING, required=False) for c in cols])
        db = SheetManager(conn, schema, policy=self.policy)
        db.sheet_id = sheet_id
        self.managers[sheet_id] = db
        return db


def _url(sheet_id: str) -> str:
    return f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit"


def _stringify_row(row: Dict[str, Any]) -> Dict[str, str]:
    return {k: ("" if v is None else str(v)) for k, v in row.items()}


def _make_tools(state: _ServerState) -> Dict[str, tuple]:
    async def create_sheet(
        title: str, columns: List[str], primary_key: Optional[str] = None
    ) -> Dict[str, str]:
        """Create a new Google Sheet (one tab) with these columns; return its id and URL.

        Set ``primary_key`` to one of the columns to enforce uniqueness on that column and
        enable ``upsert`` keyed on it. Returns ``{"sheet_id": ..., "url": ...}``.
        """
        fields = [
            Field(c, FieldType.STRING, primary_key=True)
            if c == primary_key
            else Field(c, FieldType.STRING, required=False)
            for c in columns
        ]
        db = SheetManager(SheetConnection(), Schema("data", fields), policy=state.policy)
        sheet_id = await db.create_sheet(title)
        state.managers[sheet_id] = db
        return {"sheet_id": sheet_id, "url": _url(sheet_id)}

    async def columns(sheet_id: str) -> List[str]:
        """List the column names (header row) of a sheet."""
        db = await state.attach(sheet_id)
        return [f.name for f in db.schema.fields]

    async def insert(sheet_id: str, row: Dict[str, Any]) -> str:
        """Insert one row (a dict of column -> value) into the sheet."""
        db = await state.attach(sheet_id)
        await db.insert(_stringify_row(row))
        return "inserted 1 row"

    async def read(
        sheet_id: str, filters: Optional[Dict[str, Any]] = None, limit: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """Read rows as dicts. Optional ``filters`` = {column: value} (equality) or
        {column: {op: value}} with ops $eq $ne $gt $gte $lt $lte $in $nin $contains $regex.
        """
        db = await state.attach(sheet_id)
        rows = await db.read(filters)
        return rows[:limit] if limit is not None else rows

    async def update(sheet_id: str, filters: Dict[str, Any], changes: Dict[str, Any]) -> str:
        """Update rows matching ``filters``, applying ``changes``. Returns the count changed."""
        db = await state.attach(sheet_id)
        n = await db.update(filters, _stringify_row(changes))
        return f"updated {n} row(s)"

    async def delete(sheet_id: str, filters: Dict[str, Any], confirm: bool = False) -> str:
        """Delete rows matching ``filters``. DESTRUCTIVE — permanently removes the matching
        rows and cannot be undone, so double-check ``filters`` before calling. Policies that
        require destructive confirmation also require ``confirm=True``.
        """
        db = await state.attach(sheet_id)
        n = await db.delete(filters, confirm=confirm)
        return f"Deleted {n} row(s) from '{db.schema.name}'. WARNING: permanent, cannot be undone."

    async def upsert(sheet_id: str, row: Dict[str, Any], key: Optional[str] = None) -> str:
        """Insert ``row``, or update the existing row with the same key (insert-or-update).

        ``key`` defaults to the sheet's primary key; pass a column name to match on it.
        Returns "inserted" or "updated".
        """
        db = await state.attach(sheet_id)
        return await db.upsert(_stringify_row(row), key=key)

    async def query(sheet_id: str, sql: str) -> List[Dict[str, Any]]:
        """Run a server-side Google Visualization query. Columns are letters (A, B, ...).

        Example: ``SELECT A, B WHERE C = 'pro' ORDER BY A DESC LIMIT 10``.
        """
        db = await state.attach(sheet_id)
        return await db.query(sql)

    async def share(sheet_id: str, role: Optional[str] = None) -> Dict[str, str]:
        """Make the sheet accessible to anyone with the link; return the shareable URL.

        ``role`` is the public access level: ``"reader"`` (view-only), ``"commenter"``, or
        ``"writer"`` (anyone with the link can EDIT — use with care). "editor" is accepted as
        an alias for "writer". Omit it to use the policy's default; the policy may cap how
        high it can go. Returns the view URL, the CSV-export URL, and the role applied.
        """
        db = await state.attach(sheet_id)
        url = await db.share(role=role)
        return {"url": url, "csv_url": db.csv_url, "role": state.policy.resolve_share_role(role)}

    return {
        "read": (columns, read, query),
        "write": (create_sheet, insert, update, delete, upsert, share),
    }


def build_server(*, read_only: bool = False, policy: Optional[AccessPolicy] = None) -> FastMCP:
    """Build the GSAB MCP server, bound to an AccessPolicy.

    The policy guards every tool (allowed sheets, share-role cap, destructive confirm).
    ``read_only=True`` (or a read-only policy) registers only the read / query tools —
    a safe, look-but-don't-touch mode.
    """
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


# Module-level full server (kept for `from gsab.mcp.server import mcp` and tests).
mcp = build_server()


def main(read_only: bool = False, policy_path: Optional[str] = None) -> None:
    """Run the GSAB MCP server over stdio, optionally under an AccessPolicy profile."""
    policy = AccessPolicy.load(policy_path) if policy_path else None
    build_server(read_only=read_only, policy=policy).run()


if __name__ == "__main__":
    main()
