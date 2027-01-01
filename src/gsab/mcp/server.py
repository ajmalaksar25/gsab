"""GSAB MCP server: expose a Google Sheet as a database to an MCP host."""

import asyncio
import os
import sys
from collections.abc import Sequence
from concurrent.futures import Future
from contextlib import contextmanager
from copy import copy
from dataclasses import replace
from threading import Thread
from typing import Any

from mcp.server.fastmcp import FastMCP

from ..auth import open_sheets
from ..core._rows import select_tab_properties
from ..core.connection import SheetConnection
from ..core.policy import AccessPolicy
from ..core.schema import Field, FieldType, Schema, _convert_string
from ..core.sheet_manager import SheetManager
from ..exceptions.custom_exceptions import (
    AuthError,
    NotFoundError,
    PermissionDeniedError,
    PolicyError,
    ValidationError,
)
from ..utils.errors import execute
from ..utils.links import parse_sheet_link, sheet_url

PICK_WAIT_SECONDS = 45
PICK_KEEP_SECONDS = 300


class _ServerState:
    def __init__(self, policy: AccessPolicy):
        self.policy = policy
        self.managers: dict[str, SheetManager] = {}
        self.picks: dict[str | None, asyncio.Future[list[str]]] = {}

    async def attach(self, sheet_id: str) -> SheetManager:
        """Bind a SheetManager to a sheet; its text columns follow the live header."""
        sheet_id, gid = parse_sheet_link(sheet_id)
        key = sheet_id if gid is None else sheet_url(sheet_id, gid)
        created = self.created(sheet_id)
        if not created:
            self.policy.ensure_sheet_allowed(sheet_id)
        manager = self.managers.get(key)
        if manager is None:
            manager = await self._bind(sheet_id, gid)
            for known in self.managers.values():
                if (known.sheet_id, known.schema.name) == (sheet_id, manager.schema.name):
                    manager = known
            if created:
                manager._created_ids.add(sheet_id)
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
        self.managers[key] = manager
        return manager

    def created(self, sheet_id: str) -> bool:
        return any(sheet_id in manager._created_ids for manager in self.managers.values())

    async def open_sheet(self, link: str | None = None) -> dict[str, Any]:
        """Get access to a sheet the user already has. Use it when a sheet is not found or
        access is denied, or when they mention a sheet of theirs without a link.

        Opens Google's own file window in the user's browser if GSAB has no access yet; the
        user clicks the sheet there. Returns each sheet's id, title and tabs. Pass a tab's
        ``url`` as ``sheet_id`` to the other tools to work in that tab.
        """
        sheet_id = parse_sheet_link(link)[0] if link else None
        if sheet_id:
            if not self.created(sheet_id):
                self.policy.ensure_sheet_allowed(sheet_id)
            conn = SheetConnection()
            try:
                sheets = [await conn.sheet_info(sheet_id)]
            except (AuthError, NotFoundError, PermissionDeniedError):
                pass
            else:
                self._use(conn)
                return {"sheets": sheets}
        elif self.policy.allowed_sheets == []:
            raise PolicyError("This AccessPolicy allows no sheets (allowed_sheets is empty).")
        ids = await self.pick(sheet_id)
        if ids is None:
            return {
                "waiting": "Google's file window is open in the user's browser. Ask them to choose "
                "the sheet there, then call open_sheet again with the same link. If no window "
                "opened or they closed it, ask them to run "
                f"`{' '.join(['gsab open', *filter(None, [sheet_id])])}` in a terminal and give "
                "you the link it prints, then call open_sheet with that link."
            }
        conn = SheetConnection()
        sheets = await conn._opened_info(ids)
        self._use(conn)
        return {"sheets": sheets}

    def _use(self, conn: SheetConnection) -> None:
        """Give sheets that are already in use the newest sign-in."""
        for manager in self.managers.values():
            manager.connection = conn
            manager._drive_service = None

    async def pick(self, sheet_id: str | None) -> list[str] | None:
        picked = self.picks.get(sheet_id)
        if picked is None:
            choice: Future[list[str]] = Future()
            picked = self.picks[sheet_id] = asyncio.wrap_future(choice)
            picked.add_done_callback(lambda done: self._keep(sheet_id, done))
            offered = sheet_id or self.policy.allowed_sheets
            Thread(target=_choose, args=(choice, offered), daemon=True).start()
        await asyncio.wait([picked], timeout=PICK_WAIT_SECONDS)
        if not picked.done():
            return None
        self._forget(sheet_id, picked)
        return picked.result()

    def _keep(self, sheet_id: str | None, done: "asyncio.Future[list[str]]") -> None:
        """Hold an answer for a while, in case the agent had stopped waiting for it."""
        if not done.cancelled():
            done.exception()
        done.get_loop().call_later(PICK_KEEP_SECONDS, self._forget, sheet_id, done)

    def _forget(self, sheet_id: str | None, done: "asyncio.Future[list[str]]") -> None:
        if self.picks.get(sheet_id) is done:
            del self.picks[sheet_id]

    async def _bind(self, sheet_id: str, gid: int | None) -> SheetManager:
        conn = SheetConnection()
        await conn.connect()
        meta = await execute(
            conn.service.spreadsheets().get(
                spreadsheetId=sheet_id, fields="sheets.properties(sheetId,title)"
            ),
            budget=conn._reads,
            op="mcp_attach",
        )
        tab = select_tab_properties(meta["sheets"], None, sheet_id, gid=gid)["title"]
        return SheetManager(conn, Schema(tab, []), policy=self.policy, sheet_id=sheet_id)


def _choose(choice: "Future[list[str]]", offered: str | Sequence[str] | None) -> None:
    try:
        choice.set_result(open_sheets(offered, quiet=True))
    except Exception as e:
        choice.set_exception(e)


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
        return {"sheet_id": sheet_id, "url": sheet_url(sheet_id)}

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
        "read": (columns, read, query, state.open_sheet),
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


@contextmanager
def _private_stdio():
    """Keep programs started from here, such as a browser, away from the protocol's pipes."""
    original = sys.stdin, sys.stdout
    pipes = [os.dup(fd) for fd in (0, 1)]
    nothing = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1):
        os.dup2(nothing, fd)
    os.close(nothing)
    sys.stdin = os.fdopen(os.dup(pipes[0]), "r", encoding="utf-8")
    sys.stdout = os.fdopen(os.dup(pipes[1]), "w", encoding="utf-8")
    try:
        yield
    finally:
        sys.stdin, sys.stdout = original
        for fd, pipe in enumerate(pipes):
            os.dup2(pipe, fd)
            os.close(pipe)


def main(read_only: bool = False, policy_path: str | None = None) -> None:
    """Run the GSAB MCP server over stdio, optionally under an AccessPolicy profile."""
    policy = AccessPolicy.load(policy_path) if policy_path else None
    server = build_server(read_only=read_only, policy=policy)
    with _private_stdio():
        server.run()


if __name__ == "__main__":
    main()
