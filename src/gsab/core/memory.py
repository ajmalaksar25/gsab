"""An in-memory stand-in for Google Sheets, so apps can be tested offline.

Only the Sheets and Drive calls that GSAB makes are faked; everything above them
(validation, encryption, filters, type conversion) is the library's own code.
"""

import itertools
import re
from typing import Any

from ..exceptions.custom_exceptions import NotFoundError, ValidationError
from .connection import SheetConnection

_RANGE = re.compile(r"'((?:[^']|'')*)'(?:!([A-Z]*)(\d*)(?::([A-Z]*)\d*)?)?")


def _column(letters: str) -> int:
    """Return the 0-based index of A1 column letters (A -> 0, AA -> 26)."""
    index = 0
    for letter in letters:
        index = index * 26 + ord(letter) - ord("A") + 1
    return index - 1


def _trim(cells: list, empty) -> list:
    end = len(cells)
    while end and cells[end - 1] == empty:
        end -= 1
    return cells[:end]


def _put(rows: list[list[Any]], top: int, left: int, values: list[list[Any]]) -> None:
    """Write a block of cells; None leaves a cell as it was, as in the Sheets API."""
    for r, line in enumerate(values, start=top):
        rows.extend([] for _ in range(r + 1 - len(rows)))
        for c, value in enumerate(line, start=left):
            if value is None:
                continue
            rows[r].extend("" for _ in range(c + 1 - len(rows[r])))
            integral = isinstance(value, float) and value.is_integer()
            rows[r][c] = int(value) if integral else value


class Request:
    """A call that has already run; ``execute()`` hands back its reply."""

    def __init__(self, result):
        self._result = result

    def execute(self):
        return self._result


class _Values:
    def __init__(self, conn: "MemoryConnection"):
        self.conn = conn

    def _locate(self, sheet_id: str, a1: str):
        """Return ``(rows, first row, first column, range match)`` for an A1 range."""
        match = _RANGE.fullmatch(a1)
        title = match[1].replace("''", "'")
        tabs = self.conn._tabs(sheet_id)
        if title not in tabs:
            raise ValidationError(f"Google rejected the request (Unable to parse range: {a1}).")
        return tabs[title][1], int(match[3] or 1) - 1, max(_column(match[2] or ""), 0), match

    def get(self, *, spreadsheetId, range, **_):
        rows, _top, _left, match = self._locate(spreadsheetId, range)
        if match[3] == "1":
            rows = rows[:1]
        return Request({"values": _trim([_trim(list(row), "") for row in rows], [])})

    def append(self, *, spreadsheetId, range, body, **_):
        rows = self._locate(spreadsheetId, range)[0]
        filled = [i for i, row in enumerate(rows) if any(cell != "" for cell in row)]
        _put(rows, filled[-1] + 1 if filled else 0, 0, body["values"])
        return Request({})

    def update(self, *, spreadsheetId, range, body, **_):
        rows, top, left, _match = self._locate(spreadsheetId, range)
        _put(rows, top, left, body["values"])
        return Request({})

    def batchUpdate(self, *, spreadsheetId, body):
        for item in body["data"]:
            self.update(spreadsheetId=spreadsheetId, range=item["range"], body=item)
        return Request({})

    def clear(self, *, spreadsheetId, range):
        rows, top, left, match = self._locate(spreadsheetId, range)
        for row in rows[top:]:
            end = _column(match[4]) + 1
            row[left:end] = [""] * len(row[left:end])
        return Request({})


class _Spreadsheets:
    def __init__(self, conn: "MemoryConnection"):
        self.conn = conn

    def values(self):
        return _Values(self.conn)

    def create(self, *, body):
        sheet_id = f"memory-{next(self.conn._ids)}"
        tabs = self.conn._files[sheet_id] = {}
        self.conn._titles[sheet_id] = body["properties"]["title"]
        replies = []
        for sheet in body["sheets"]:
            title = sheet["properties"]["title"]
            cells = sheet["data"][0]["rowData"]["values"]
            tabs[title] = (next(self.conn._ids), [])
            _put(tabs[title][1], 0, 0, [[c["userEnteredValue"]["stringValue"] for c in cells]])
            replies.append({"properties": {"title": title, "sheetId": tabs[title][0]}})
        return Request({"spreadsheetId": sheet_id, "sheets": replies})

    def get(self, *, spreadsheetId, **_):
        tabs = self.conn._tabs(spreadsheetId)
        sheets = [{"properties": {"title": t, "sheetId": tab[0]}} for t, tab in tabs.items()]
        title = self.conn._titles[spreadsheetId]
        return Request({"properties": {"title": title}, "sheets": sheets})

    def batchUpdate(self, *, spreadsheetId, body):
        tabs = self.conn._tabs(spreadsheetId)
        replies = []
        for request in body["requests"]:
            reply = {}
            if "addSheet" in request:
                title = request["addSheet"]["properties"]["title"]
                if title in tabs:
                    raise ValidationError(f"Google rejected the request (tab {title!r} exists).")
                tabs[title] = (next(self.conn._ids), [])
                reply = {"addSheet": {"properties": {"title": title, "sheetId": tabs[title][0]}}}
            elif "deleteDimension" in request:
                span = request["deleteDimension"]["range"]
                rows = next(rows for tab_id, rows in tabs.values() if tab_id == span["sheetId"])
                del rows[span["startIndex"] : span["endIndex"]]
            elif "updateSpreadsheetProperties" in request:
                title = request["updateSpreadsheetProperties"]["properties"]["title"]
                self.conn._titles[spreadsheetId] = title
            elif "addChart" in request:
                reply = {"addChart": {"chart": {"chartId": next(self.conn._ids)}}}
            replies.append(reply)
        return Request({"replies": replies})


class _Service:
    def __init__(self, conn: "MemoryConnection"):
        self.conn = conn

    def spreadsheets(self):
        return _Spreadsheets(self.conn)


class _Permissions:
    def create(self, **_):
        return Request({})

    def delete(self, **_):
        return Request({})


class _Files:
    def __init__(self, conn: "MemoryConnection"):
        self.conn = conn

    def get(self, **_):
        return Request({})

    def delete(self, *, fileId, **_):
        self.conn._tabs(fileId)
        del self.conn._files[fileId]
        return Request({})


class _Drive:
    def __init__(self, conn: "MemoryConnection"):
        self.conn = conn

    def permissions(self):
        return _Permissions()

    def files(self):
        return _Files(self.conn)


class MemoryConnection(SheetConnection):
    """A `SheetConnection` that keeps spreadsheets in memory, for tests.

    Needs no Google account or network. Call ``await db.create_sheet(title)`` first;
    managers that share one connection see the same spreadsheets, and everything is gone
    with the object. ``query()`` and ``select().run()`` need Google and raise
    ValidationError.
    """

    def __init__(self):
        super().__init__()
        self._files: dict[str, dict[str, tuple[int, list[list[Any]]]]] = {}
        self._titles: dict[str, str] = {}
        self._ids = itertools.count(1)
        self.service = _Service(self)
        self.drive_service = _Drive(self)

    def _tabs(self, sheet_id: str) -> dict[str, tuple[int, list[list[Any]]]]:
        if sheet_id not in self._files:
            raise NotFoundError(f"Spreadsheet or tab not found ({sheet_id}).")
        return self._files[sheet_id]

    async def connect(self) -> None:
        """Nothing to connect to."""

    def authorized_session(self):
        """Server-side queries run on Google, which is not here."""
        raise ValidationError(
            "query() runs on Google's servers, so MemoryConnection cannot run it. "
            "Use read() with filters."
        )
