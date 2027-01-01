import json
import os

from googleapiclient.errors import HttpError

from gsab.core.memory import Request
from gsab.core.schema import Field, FieldType, Schema
from gsab.core.sheet_manager import SheetManager

os.environ.setdefault("GSAB_NO_UPDATE_CHECK", "1")


class Values:
    def __init__(self, conn):
        self.conn = conn

    def get(self, *, spreadsheetId, range, **kwargs):
        self.conn.get_kwargs.append(kwargs)
        self.conn.get_ranges.append(range)
        rows = self.conn.col_a if range.endswith("!A:A") else self.conn.grid
        return Request({"values": rows})

    def append(self, *, spreadsheetId, range, valueInputOption, body, insertDataOption="OVERWRITE"):
        self.conn.insert_options.append(insertDataOption)
        self.conn.append_ranges.append(range)
        self.conn.appended.append(body["values"])
        return Request({})

    def update(self, *, spreadsheetId, range, valueInputOption, body):
        self.conn.updated.append(
            {
                "spreadsheetId": spreadsheetId,
                "range": range,
                "valueInputOption": valueInputOption,
                "body": body,
            }
        )
        return Request({})

    def clear(self, *, spreadsheetId, range):
        self.conn.cleared.append(range)
        return Request({})

    def batchUpdate(self, *, spreadsheetId, body):
        self.conn.value_batches.append(body)
        return Request({})


class Spreadsheets:
    def __init__(self, conn):
        self.conn = conn

    def values(self):
        return Values(self.conn)

    def get(self, *, spreadsheetId, **kwargs):
        self.conn.metadata_kwargs.append(kwargs)
        return Request(self.conn.metadata)

    def batchUpdate(self, *, spreadsheetId, body):
        self.conn.batched.append(body)
        return Request(self.conn.batch_reply)

    def create(self, *, body):
        self.conn.created_bodies.append(body)
        return Request({"spreadsheetId": "CREATED"})


class Service:
    def __init__(self, conn):
        self.conn = conn

    def spreadsheets(self):
        return Spreadsheets(self.conn)


class FakeConnection:
    _reads = _writes = None

    def __init__(self, grid, *, col_a=None, batch_reply=None, tab="t", sheet_id=7, connected=True):
        self.grid = grid
        self.col_a = col_a if col_a is not None else [[row[0]] for row in grid if row]
        self.metadata = {"sheets": [{"properties": {"title": tab, "sheetId": sheet_id}}]}
        self.batch_reply = batch_reply or {}
        self.batched = []
        self.value_batches = []
        self.metadata_kwargs = []
        self.appended = []
        self.append_ranges = []
        self.insert_options = []
        self.updated = []
        self.cleared = []
        self.get_kwargs = []
        self.get_ranges = []
        self.created_bodies = []
        self.credentials = None
        self.service = Service(self)
        self.connected = connected
        self.connect_calls = 0

    def is_connected(self):
        return self.connected

    async def connect(self):
        self.connected = True
        self.connect_calls += 1


def pk_schema(tab="t", *, required=True):
    return Schema(
        tab,
        [
            Field("id", FieldType.INTEGER, primary_key=True),
            Field("age", FieldType.INTEGER, required=required),
        ],
    )


def full_schema(tab="t"):
    return Schema(
        tab,
        [
            Field("id", FieldType.INTEGER, primary_key=True),
            Field("name", FieldType.STRING, required=False),
            Field("age", FieldType.INTEGER, required=False),
            Field("active", FieldType.BOOLEAN, required=False),
            Field("day", FieldType.DATE, required=False),
            Field("at", FieldType.DATETIME, required=False),
        ],
    )


def unique_schema(tab="t"):
    return Schema(
        tab,
        [
            Field("id", FieldType.INTEGER, primary_key=True),
            Field("email", FieldType.STRING, required=False, unique=True),
            Field("age", FieldType.INTEGER, required=False, min_value=0),
            Field("name", FieldType.STRING, required=False),
        ],
    )


def manager(grid, schema=None, *, connected=True, **kwargs):
    conn = FakeConnection(grid, connected=connected, **kwargs)
    return SheetManager(conn, schema or pk_schema(), sheet_id="SHEET"), conn


class FakeHttpResponse:
    def __init__(self, status, retry_after=None):
        self.status = status
        self.reason = "test"
        self.headers = {}
        if retry_after is not None:
            self.headers["retry-after"] = str(retry_after)

    def get(self, key, default=None):
        return self.headers.get(key.lower(), default)


def http_error(status, message="boom", *, reason=None, retry_after=None):
    error = {"message": message}
    if reason:
        error["errors"] = [{"reason": reason}]
    payload = json.dumps({"error": error}).encode()
    return HttpError(FakeHttpResponse(status, retry_after), payload)


class FailingThenOK:
    def __init__(self, error, fails=1):
        self.error = error
        self.fails = fails
        self.calls = 0

    def execute(self):
        self.calls += 1
        if self.calls <= self.fails:
            raise self.error
        return {"ok": True}


class GvizResponse:
    def __init__(self, status_code=200, text="", *, retry_after=None):
        self.status_code = status_code
        self.text = text
        self.reason = "reason"
        self.headers = {}
        if retry_after is not None:
            self.headers["Retry-After"] = str(retry_after)


class GvizSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def get(self, url, timeout):
        self.calls += 1
        return self.responses.pop(0)


def gviz_payload(rows='[{"c":[{"v":1}]}]'):
    return (
        '/*O_o*/\nx({"status":"ok","table":{'
        '"cols":[{"id":"A","label":"id"}],'
        f'"rows":{rows}'
        "}});"
    )
