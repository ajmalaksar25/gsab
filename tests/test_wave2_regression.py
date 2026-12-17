"""Wave 2 regression tests: true async, Sheets API efficiency, auth/CLI/TUI hardening."""

import asyncio
import http.client
import json
import os
import stat
import threading
from datetime import date, datetime
from pathlib import Path

import pytest
from googleapiclient.errors import HttpError

import gsab.core.connection as connection_module
import gsab.core.query as query_module
import gsab.core.sheet_manager as sheet_manager_module
import gsab.utils.errors as errors_module
from gsab.auth import resolver
from gsab.core.connection import SheetConnection
from gsab.core.schema import Field, FieldType, Schema
from gsab.core.sheet_manager import SheetManager, _col_letter, _quote_tab
from gsab.exceptions import APIError, AuthError, ValidationError
from gsab.exceptions import ConnectionError as GSABConnectionError
from tests.test_crud import FakeConnection, _Request

ROOT = Path(__file__).resolve().parents[1]


# --- true async + retry/backoff ---------------------------------------------------------


class _Response:
    def __init__(self, status, retry_after=None):
        self.status = status
        self.reason = "test"
        self.headers = {}
        if retry_after is not None:
            self.headers["retry-after"] = str(retry_after)

    def get(self, key, default=None):
        return self.headers.get(key.lower(), default)


def _http_error(status, message="boom", *, reason=None, retry_after=None):
    error = {"message": message}
    if reason:
        error["errors"] = [{"reason": reason}]
    return HttpError(_Response(status, retry_after), json.dumps({"error": error}).encode())


class _FailingThenOK:
    def __init__(self, error, fails=1):
        self.error = error
        self.fails = fails
        self.calls = 0

    def execute(self):
        self.calls += 1
        if self.calls <= self.fails:
            raise self.error
        return {"ok": True}


async def test_execute_runs_blocking_google_request_off_the_event_loop_thread():
    main_thread = threading.get_ident()
    seen_threads = []

    class Request:
        def execute(self):
            seen_threads.append(threading.get_ident())
            return {"ok": True}

    assert await errors_module.execute(Request()) == {"ok": True}
    assert len(seen_threads) == 1
    assert seen_threads[0] != main_thread


async def test_execute_allows_independent_plain_requests_to_run_concurrently():
    import time

    class SlowRequest:
        def execute(self):
            time.sleep(0.1)
            return {"ok": True}

    start = time.monotonic()
    await asyncio.gather(errors_module.execute(SlowRequest()), errors_module.execute(SlowRequest()))
    assert time.monotonic() - start < 0.18  # serialized execution would take at least 0.2s


async def test_execute_uses_per_call_authorized_http_for_real_google_requests(monkeypatch):
    from google.auth.credentials import Credentials as GoogleCredentials

    class Credentials(GoogleCredentials):
        def refresh(self, request):
            return None

    credentials = Credentials()
    replacement_http = object()
    seen = {}

    class OriginalHttp:
        def __init__(self):
            self.credentials = credentials

    class Request:
        http = OriginalHttp()

        def execute(self, http=None):
            seen["http"] = http
            return {"ok": True}

    monkeypatch.setattr(
        errors_module,
        "AuthorizedHttp",
        lambda creds, http=None: replacement_http if creds is credentials else None,
    )
    assert await errors_module.execute(Request()) == {"ok": True}
    assert seen["http"] is replacement_http


async def test_execute_does_not_pass_transport_kwargs_to_plain_mocked_requests():
    from unittest.mock import MagicMock

    request = MagicMock()
    request.execute.return_value = {"ok": True}
    assert await errors_module.execute(request) == {"ok": True}
    request.execute.assert_called_once_with()


async def test_execute_retries_403_rate_limit_with_retry_after_and_jitter(monkeypatch):
    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(errors_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(errors_module.random, "uniform", lambda start, stop: 0.25)
    req = _FailingThenOK(
        _http_error(
            403,
            "User rate limit exceeded",
            reason="userRateLimitExceeded",
            retry_after=2,
        )
    )

    assert await errors_module.execute(req, retries=1, base_delay=0.5) == {"ok": True}
    assert req.calls == 2
    assert sleeps == [2.25]  # Retry-After is a floor; jitter is added to backoff.


async def test_final_403_rate_limit_maps_to_quota_error():
    from gsab.exceptions import QuotaExceededError

    req = _FailingThenOK(_http_error(403, "Forbidden", reason="rateLimitExceeded"), fails=2)
    with pytest.raises(QuotaExceededError):
        await errors_module.execute(req, retries=1, base_delay=0)
    assert req.calls == 2


async def test_execute_does_not_retry_non_rate_limit_403():
    from gsab.exceptions import PermissionDeniedError

    req = _FailingThenOK(_http_error(403, "The caller does not have permission"), fails=10)
    with pytest.raises(PermissionDeniedError) as exc:
        await errors_module.execute(req, retries=3)
    assert "Access denied" in str(exc.value)
    assert req.calls == 1


def test_incomplete_read_and_server_not_found_are_retryable_network_errors():
    assert http.client.IncompleteRead in errors_module._RETRYABLE_NETWORK
    try:
        from httplib2 import ServerNotFoundError
    except ImportError:
        pass
    else:
        assert ServerNotFoundError in errors_module._RETRYABLE_NETWORK


async def test_incomplete_read_is_retried_and_then_succeeds():
    req = _FailingThenOK(http.client.IncompleteRead(b"partial"))
    assert await errors_module.execute(req, retries=1, base_delay=0) == {"ok": True}
    assert req.calls == 2


async def test_server_not_found_is_retried_and_then_succeeds():
    httplib2 = pytest.importorskip("httplib2")
    req = _FailingThenOK(httplib2.ServerNotFoundError("dns unavailable"))
    assert await errors_module.execute(req, retries=1, base_delay=0) == {"ok": True}
    assert req.calls == 2


async def test_connection_resolves_credentials_and_builds_service_via_to_thread(monkeypatch):
    calls = []
    real_to_thread = connection_module.asyncio.to_thread

    async def spy_to_thread(fn, *args, **kwargs):
        calls.append(fn)
        return await real_to_thread(fn, *args, **kwargs)

    monkeypatch.setattr(connection_module.asyncio, "to_thread", spy_to_thread)
    monkeypatch.setattr(connection_module, "resolve_credentials", lambda *a, **k: object())
    monkeypatch.setattr(connection_module, "build", lambda *a, **k: object())

    conn = SheetConnection()
    await conn.connect()
    assert calls == [connection_module.resolve_credentials, connection_module.build]
    assert conn.is_connected()


async def test_connection_preserves_auth_error_from_missing_service_account(monkeypatch):
    auth_error = AuthError("Service-account file not found")
    monkeypatch.setattr(
        connection_module,
        "resolve_credentials",
        lambda *args, **kwargs: (_ for _ in ()).throw(auth_error),
    )
    with pytest.raises(AuthError) as exc:
        await SheetConnection().connect()
    assert exc.value is auth_error


# --- gviz query hardening ---------------------------------------------------------------


class _GvizResponse:
    def __init__(self, status_code=200, text="", *, retry_after=None):
        self.status_code = status_code
        self.text = text
        self.reason = "reason"
        self.headers = {}
        if retry_after is not None:
            self.headers["Retry-After"] = str(retry_after)


class _GvizSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def get(self, url, timeout):
        self.calls += 1
        return self.responses.pop(0)


def _gviz_payload(rows='[{"c":[{"v":1}]}]'):
    return (
        '/*O_o*/\nx({"status":"ok","table":{'
        '"cols":[{"id":"A","label":"id"}],'
        f'"rows":{rows}'
        "}});"
    )


async def test_gviz_http_call_runs_off_the_event_loop_thread():
    main_thread = threading.get_ident()
    seen_threads = []

    class ThreadRecordingSession(_GvizSession):
        def get(self, url, timeout):
            seen_threads.append(threading.get_ident())
            return super().get(url, timeout)

    session = ThreadRecordingSession([_GvizResponse(200, _gviz_payload())])
    rows = await query_module.run_gviz_query(
        object(), "SHEET", "SELECT A", session=session, retries=0
    )
    assert rows == [{"id": 1}]
    assert seen_threads and seen_threads[0] != main_thread


async def test_gviz_retries_429_with_retry_after_jitter_and_async_sleep(monkeypatch):
    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(query_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(query_module.random, "uniform", lambda start, stop: 0.25)
    session = _GvizSession(
        [
            _GvizResponse(429, "rate limited", retry_after=1.5),
            _GvizResponse(200, _gviz_payload()),
        ]
    )

    rows = await query_module.run_gviz_query(
        object(), "SHEET", "SELECT A", session=session, retries=1, base_delay=0.5
    )
    assert rows == [{"id": 1}]
    assert session.calls == 2
    assert sleeps == [1.75]


async def test_gviz_retries_rate_limit_403(monkeypatch):
    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(query_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(query_module.random, "uniform", lambda start, stop: 0)
    session = _GvizSession(
        [
            _GvizResponse(403, '{"error":{"errors":[{"reason":"rateLimitExceeded"}]}}'),
            _GvizResponse(200, _gviz_payload()),
        ]
    )

    rows = await query_module.run_gviz_query(
        object(), "SHEET", "SELECT A", session=session, retries=1, base_delay=0.5
    )
    assert rows == [{"id": 1}]
    assert session.calls == 2
    assert sleeps == [0.5]


def test_retry_after_http_date_is_parsed():
    from datetime import timedelta, timezone
    from email.utils import format_datetime

    future = datetime.now(timezone.utc) + timedelta(seconds=30)
    value = errors_module.retry_after_seconds(format_datetime(future))
    assert 25 < value <= 30


async def test_gviz_html_login_page_maps_to_auth_error():
    session = _GvizSession(
        [_GvizResponse(200, "<!doctype html><html><title>Sign in - Google Accounts</title>")]
    )
    with pytest.raises(AuthError) as exc:
        await query_module.run_gviz_query(object(), "SHEET", "SELECT A", session=session, retries=0)
    assert "sign-in page" in str(exc.value)


async def test_gviz_html_error_page_maps_to_api_error():
    session = _GvizSession([_GvizResponse(200, "<html><body>temporary outage</body></html>")])
    with pytest.raises(APIError):
        await query_module.run_gviz_query(object(), "SHEET", "SELECT A", session=session, retries=0)


def test_connection_authorized_session_is_persistent(monkeypatch):
    import google.auth.transport.requests as requests_transport

    created = []

    class FakeAuthorizedSession:
        def __init__(self, credentials):
            self.credentials = credentials
            created.append(self)

    monkeypatch.setattr(requests_transport, "AuthorizedSession", FakeAuthorizedSession)
    conn = SheetConnection(credentials=object())
    assert conn.authorized_session() is conn.authorized_session()
    assert len(created) == 1


async def test_sheet_manager_query_reuses_connection_authorized_session(monkeypatch):
    conn = FakeConnection([["id"]])
    conn.credentials = object()
    session = object()
    conn.authorized_session = lambda: session
    seen = {}

    async def fake_gviz(credentials, spreadsheet_id, sql, *, sheet=None, session=None, **kwargs):
        seen.update({"credentials": credentials, "sheet": sheet, "session": session, "sql": sql})
        return []

    monkeypatch.setattr("gsab.core.query.run_gviz_query", fake_gviz)
    db = SheetManager(conn, Schema("t", [Field("id", FieldType.INTEGER, required=False)]))
    db.sheet_id = "SHEET"
    assert await db.query("SELECT A") == []
    assert seen["session"] is session
    assert seen["credentials"] is conn.credentials


def test_gviz_date_literals_decode_to_schema_date_and_datetime():
    schema = Schema(
        "t",
        [
            Field("day", FieldType.DATE, required=False),
            Field("at", FieldType.DATETIME, required=False),
        ],
    )
    db = SheetManager(None, schema)
    assert db._decode_value(schema.get_field("day"), "Date(2024,0,2)") == date(2024, 1, 2)
    assert db._decode_value(schema.get_field("at"), "Date(2024,10,3,4,5,6)") == datetime(
        2024, 11, 3, 4, 5, 6
    )


# --- Sheets API efficiency, wide columns and A1 quoting ---------------------------------


def test_col_letter_beyond_z_and_tab_quoting():
    assert [_col_letter(i) for i in (0, 25, 26, 27, 51, 52)] == [
        "A",
        "Z",
        "AA",
        "AB",
        "AZ",
        "BA",
    ]
    assert _quote_tab("My Tab") == "'My Tab'"
    assert _quote_tab("Ada's Data") == "'Ada''s Data'"


def _wide_schema(tab="t", count=28):
    return Schema(
        tab,
        [Field(f"c{i}", FieldType.STRING, required=False) for i in range(count)],
    )


async def test_column_and_targeted_values_batch_update_support_aa_ab_and_quoted_tabs():
    tab = "Ada's Data"
    schema = _wide_schema(tab)
    header = [f"c{i}" for i in range(28)]
    conn = FakeConnection([header, ["key"] + [""] * 27], tab=tab)
    db = SheetManager(conn, schema)
    db.sheet_id = "SHEET"

    assert db.column("c26") == "AA"
    assert db.column("c27") == "AB"
    assert await db.update({"c0": "key"}, {"c26": "wide", "c27": "wider"}) == 1

    body = conn.value_batches[0]
    assert body["valueInputOption"] == "RAW"
    assert body["data"] == [
        {"range": "'Ada''s Data'!AA2", "values": [["wide"]]},
        {"range": "'Ada''s Data'!AB2", "values": [["wider"]]},
    ]
    assert conn.batched == []  # no updateCells payload and no metadata-dependent write
    assert conn.metadata_kwargs == []  # targeted writes skip _tab_id() entirely


async def test_create_sheet_sizes_grid_for_columns_beyond_z():
    conn = FakeConnection([["c0"]])
    db = SheetManager(conn, _wide_schema())
    assert await db.create_sheet("wide") == "CREATED"
    properties = conn.created_bodies[0]["sheets"][0]["properties"]
    assert properties["gridProperties"]["columnCount"] == 30  # 28 fields + chart anchor margin


async def test_insert_appends_to_quoted_tab_range():
    tab = "Ada's Data"
    conn = FakeConnection([["id"], ["1"]], tab=tab)
    db = SheetManager(conn, Schema(tab, [Field("id", FieldType.INTEGER, required=False)]))
    db.sheet_id = "SHEET"
    await db.insert({"id": 2})
    assert conn.append_ranges == ["'Ada''s Data'!A:A"]


async def test_read_uses_full_quoted_tab_instead_of_a_to_z_cap():
    conn = FakeConnection([["c0"], ["x"]])
    db = SheetManager(conn, _wide_schema(count=1))
    db.sheet_id = "SHEET"
    assert await db.read() == [{"c0": "x"}]
    assert conn.get_ranges[0] == "'t'"
    assert "A:Z" not in conn.get_ranges[0]


async def test_tab_id_is_cached_fields_masked_and_invalidated_on_sheet_change():
    conn = FakeConnection([["id"], ["1"]])
    db = SheetManager(conn, Schema("t", [Field("id", FieldType.INTEGER, required=False)]))
    db.sheet_id = "SHEET"

    assert await db._tab_id() == 7
    assert await db._tab_id() == 7
    assert len(conn.metadata_kwargs) == 1
    assert conn.metadata_kwargs[0] == {"fields": "sheets.properties(sheetId,title)"}

    db.sheet_id = "OTHER"
    assert await db._tab_id() == 7
    assert len(conn.metadata_kwargs) == 2


async def test_delete_sheet_clears_cached_tab_id(monkeypatch):
    conn = FakeConnection([["id"], ["1"]])
    db = SheetManager(conn, Schema("t", [Field("id", FieldType.INTEGER, required=False)]))
    db.sheet_id = "SHEET"
    db._tab_id_cache[("SHEET", "t")] = 7

    class Drive:
        def files(self):
            return self

        def delete(self, **kwargs):
            return _Request({})

    monkeypatch.setattr(db, "_drive", lambda: Drive())
    await db.delete_sheet(confirm=True)
    assert db.sheet_id is None
    assert db._tab_id_cache == {}


async def test_delete_sheet_fallback_clears_beyond_z_with_quoted_tab(monkeypatch):
    tab = "Ada's Data"
    schema = _wide_schema(tab)
    conn = FakeConnection([[f"c{i}" for i in range(28)]], tab=tab)
    db = SheetManager(conn, schema)
    db.sheet_id = "SHEET"

    class FailingRequest:
        def execute(self):
            raise _http_error(403, "accessNotConfigured: Drive API has not been used")

    class Drive:
        def files(self):
            return self

        def delete(self, **kwargs):
            return FailingRequest()

    monkeypatch.setattr(db, "_drive", lambda: Drive())
    await db.delete_sheet(confirm=True)
    assert conn.cleared == ["'Ada''s Data'!A2:AB"]


async def test_drive_client_construction_runs_off_the_event_loop_thread(monkeypatch):
    main_thread = threading.get_ident()
    seen_threads = []

    def fake_build(*args, **kwargs):
        seen_threads.append(threading.get_ident())
        return object()

    monkeypatch.setattr(sheet_manager_module, "build", fake_build)
    db = SheetManager(FakeConnection([["id"]]), Schema("t", [Field("id", FieldType.STRING)]))
    await db._drive_async()
    assert seen_threads and seen_threads[0] != main_thread


def test_drive_client_is_built_once_and_reused(monkeypatch):
    calls = []
    drive = object()
    monkeypatch.setattr(
        sheet_manager_module, "build", lambda *args, **kwargs: calls.append(args) or drive
    )
    db = SheetManager(FakeConnection([["id"]]), Schema("t", [Field("id", FieldType.STRING)]))
    assert db._drive() is drive
    assert db._drive() is drive
    assert len(calls) == 1


async def test_chart_supports_series_beyond_column_z():
    reply = {"replies": [{"addChart": {"chart": {"chartId": 456}}}]}
    header = [f"c{i}" for i in range(28)]
    conn = FakeConnection([header, ["key"] + [""] * 26 + [7]], batch_reply=reply)
    db = SheetManager(conn, _wide_schema())
    db.sheet_id = "SHEET"

    assert await db.chart(x="c0", y="c27") == 456
    chart = conn.batched[0]["requests"][0]["addChart"]["chart"]
    series = chart["spec"]["basicChart"]["series"][0]["series"]["sourceRange"]["sources"][0]
    assert series["startColumnIndex"] == 27
    assert series["endColumnIndex"] == 28


async def test_chart_extent_counts_rows_with_blank_first_column_and_pie_rejects_empty_y():
    reply = {"replies": [{"addChart": {"chart": {"chartId": 123}}}]}
    grid = [["id", "age"], ["", 20], [1, ""]]
    conn = FakeConnection(grid, col_a=[["id"], [1]], batch_reply=reply)
    schema = Schema(
        "t",
        [
            Field("id", FieldType.INTEGER, required=False),
            Field("age", FieldType.INTEGER, required=False),
        ],
    )
    db = SheetManager(conn, schema)
    db.sheet_id = "SHEET"

    with pytest.raises(ValidationError):
        await db.chart(x="id", y=[], kind="PIE")

    assert await db.chart(x="id", y="age") == 123
    source = conn.batched[0]["requests"][0]["addChart"]["chart"]["spec"]["basicChart"]
    assert source["domains"][0]["domain"]["sourceRange"]["sources"][0]["endRowIndex"] == 3


async def test_watch_skips_blank_primary_keys_without_colliding():
    conn = FakeConnection([["id", "age"], ["", 20], [2, 30]])
    schema = Schema(
        "t",
        [
            Field("id", FieldType.INTEGER, primary_key=True),
            Field("age", FieldType.INTEGER, required=False),
        ],
    )
    db = SheetManager(conn, schema)
    db.sheet_id = "SHEET"
    watcher = db.watch(interval=0.001)
    initial = await watcher.__anext__()
    assert initial == {"added": [{"id": 2, "age": 30}], "updated": [], "removed": []}
    await watcher.aclose()


async def test_watch_recovers_from_transient_poll_errors(monkeypatch):
    conn = FakeConnection([["id"]])
    schema = Schema("t", [Field("id", FieldType.INTEGER, primary_key=True)])
    db = SheetManager(conn, schema)
    db.sheet_id = "SHEET"
    calls = 0

    async def flaky_read(filters=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise GSABConnectionError("temporary drop")
        return [{"id": 1}]

    monkeypatch.setattr(db, "read", flaky_read)
    watcher = db.watch(interval=0.001)
    initial = await asyncio.wait_for(watcher.__anext__(), 1)
    assert initial == {"added": [{"id": 1}], "updated": [], "removed": []}
    assert calls == 2
    await watcher.aclose()


# --- MCP attach wide columns + quoted tabs ----------------------------------------------


async def test_mcp_attach_reads_full_header_row_with_fields_mask_and_quoted_tab(monkeypatch):
    pytest.importorskip("mcp")
    from gsab import AccessPolicy
    from gsab.mcp import server

    headers = [f"c{i}" for i in range(28)]
    metadata_kwargs = []
    value_ranges = []

    class Values:
        def get(self, *, spreadsheetId, range, **kwargs):
            value_ranges.append(range)
            return _Request({"values": [headers]})

    class Spreadsheets:
        def get(self, *, spreadsheetId, **kwargs):
            metadata_kwargs.append(kwargs)
            return _Request({"sheets": [{"properties": {"title": "My Tab", "sheetId": 7}}]})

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
    assert len(db.schema.fields) == 28
    assert value_ranges == ["'My Tab'!1:1"]
    assert metadata_kwargs == [{"fields": "sheets.properties(sheetId,title)"}]


# --- auth resolver hardening -------------------------------------------------------------


class _TokenCreds:
    def __init__(self, scopes):
        self.scopes = list(scopes)
        self.valid = True
        self.expired = False
        self.refresh_token = "refresh"

    def to_json(self):
        return json.dumps({"token": "cached", "scopes": self.scopes})


def _cache_token(monkeypatch, creds):
    monkeypatch.delenv(resolver.ENV_SERVICE_ACCOUNT, raising=False)
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.setattr(
        resolver,
        "_read_token",
        lambda: json.dumps({"token": "cached", "refresh_token": "refresh", "scopes": creds.scopes}),
    )
    monkeypatch.setattr(
        resolver.Credentials,
        "from_authorized_user_info",
        staticmethod(lambda info: creds),
    )


def test_missing_explicit_service_account_file_raises_autherror(tmp_path):
    missing = tmp_path / "missing-service-account.json"
    with pytest.raises(AuthError) as exc:
        resolver.resolve_credentials(service_account_file=str(missing))
    assert "Service-account file not found" in str(exc.value)


def test_cached_token_scope_mismatch_tells_user_to_relogin_full(monkeypatch):
    creds = _TokenCreds(resolver.DEFAULT_SCOPES)
    _cache_token(monkeypatch, creds)
    with pytest.raises(AuthError) as exc:
        resolver.resolve_credentials(resolver.FULL_SCOPES)
    assert "gsab auth login --full" in str(exc.value)


def test_broader_cached_drive_scope_covers_default_drive_file(monkeypatch):
    creds = _TokenCreds(resolver.FULL_SCOPES)
    _cache_token(monkeypatch, creds)
    assert resolver.resolve_credentials(resolver.DEFAULT_SCOPES) is creds


def test_corrupt_cached_token_json_raises_autherror(monkeypatch):
    monkeypatch.delenv(resolver.ENV_SERVICE_ACCOUNT, raising=False)
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.setattr(resolver, "_read_token", lambda: "{not-json")
    with pytest.raises(AuthError) as exc:
        resolver.resolve_credentials()
    assert "not valid JSON" in str(exc.value)


def test_structurally_invalid_cached_token_raises_autherror(monkeypatch):
    monkeypatch.delenv(resolver.ENV_SERVICE_ACCOUNT, raising=False)
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.setattr(resolver, "_read_token", lambda: "{}")
    with pytest.raises(AuthError) as exc:
        resolver.resolve_credentials()
    assert "malformed" in str(exc.value)


def test_token_file_is_written_atomically_with_0600_and_config_0700(tmp_path, monkeypatch):
    config_dir = tmp_path / "gsab-config"
    token_path = config_dir / "token.json"
    monkeypatch.setattr(resolver, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(resolver, "TOKEN_PATH", token_path)
    monkeypatch.setattr(resolver, "_keyring", lambda: None)

    replacements = []
    real_replace = os.replace

    def spy_replace(src, dst):
        replacements.append((src, dst))
        return real_replace(src, dst)

    monkeypatch.setattr(resolver.os, "replace", spy_replace)
    resolver._save(_TokenCreds(resolver.DEFAULT_SCOPES))

    assert token_path.exists()
    assert stat.S_IMODE(token_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(config_dir.stat().st_mode) == 0o700
    assert replacements and replacements[0][1] == token_path
    assert not list(config_dir.glob(".token.*"))  # no temporary file left behind


# --- CLI hardening -----------------------------------------------------------------------


def test_doctor_live_accepts_service_account_and_adc(monkeypatch):
    from typer.testing import CliRunner

    import gsab.cli as cli
    import gsab.core.sheet_manager as sm_module

    class FakeManager:
        instances = []

        def __init__(self, connection, schema):
            self.sheet_id = None
            self.deleted = False
            FakeManager.instances.append(self)

        async def create_sheet(self, title):
            self.sheet_id = "LIVE"
            return self.sheet_id

        async def insert(self, row):
            return None

        async def read(self, filters=None):
            return [{"id": 1}]

        async def query(self, sql):
            return [{"id": 1}]

        async def delete_sheet(self):
            self.deleted = True
            self.sheet_id = None

    monkeypatch.setattr(sm_module, "SheetManager", FakeManager)
    for kind in ("service_account", "adc_available"):
        FakeManager.instances = []
        info = {
            "logged_in": False,
            "valid": False,
            "storage": "file",
            "service_account": "/tmp/sa.json" if kind == "service_account" else None,
            "adc_available": kind == "adc_available",
            "client_secrets": "/tmp/client.json",
        }
        monkeypatch.setattr(cli, "_status", lambda info=info: info)
        result = CliRunner().invoke(cli.app, ["doctor", "--live"])
        assert result.exit_code == 0, result.output
        assert "All good" in result.output
        assert FakeManager.instances[0].deleted is True


def test_doctor_live_cleanup_is_guarded_when_sheet_creation_fails(monkeypatch):
    from typer.testing import CliRunner

    import gsab.cli as cli
    import gsab.core.sheet_manager as sm_module

    class FailingManager:
        def __init__(self, connection, schema):
            self.sheet_id = None
            self.delete_called = False

        async def create_sheet(self, title):
            raise APIError("create failed")

        async def delete_sheet(self):
            self.delete_called = True

    monkeypatch.setattr(sm_module, "SheetManager", FailingManager)
    monkeypatch.setattr(
        cli,
        "_status",
        lambda: {
            "logged_in": False,
            "valid": False,
            "storage": "file",
            "service_account": "/tmp/sa.json",
            "adc_available": False,
            "client_secrets": "/tmp/client.json",
        },
    )
    result = CliRunner().invoke(cli.app, ["doctor", "--live"])
    assert result.exit_code == 1
    assert "create failed" in result.output


def test_import_csv_converts_nan_and_nullable_pandas_missing_values(tmp_path, monkeypatch):
    pd = pytest.importorskip("pandas")
    from typer.testing import CliRunner

    import gsab.cli as cli
    import gsab.core.sheet_manager as sm_module

    frame = pd.DataFrame(
        {
            "plain_float": [1.5, float("nan")],
            "nullable_int": pd.Series([1, pd.NA], dtype="Int64"),
            "nullable_float": pd.Series([2.5, pd.NA], dtype="Float64"),
            "nullable_bool": pd.Series([True, pd.NA], dtype="boolean"),
            "nullable_string": pd.Series(["x", pd.NA], dtype="string"),
        }
    )
    monkeypatch.setattr(pd, "read_csv", lambda path: frame)
    captured = {}

    class FakeManager:
        def __init__(self, connection, schema):
            self.sheet_id = None
            captured["schema"] = schema

        async def create_sheet(self, title):
            self.sheet_id = "IMPORTED"
            return self.sheet_id

        async def from_dataframe(self, df):
            captured["rows"] = df.to_dict("records")
            return len(captured["rows"])

    monkeypatch.setattr(sm_module, "SheetManager", FakeManager)
    csv_path = tmp_path / "input.csv"
    csv_path.write_text("x\n", encoding="utf-8")
    result = CliRunner().invoke(cli.app, ["import", str(csv_path)])

    assert result.exit_code == 0, result.output
    rows = captured["rows"]
    assert len(rows) == 2
    assert rows[1] == {
        "plain_float": None,
        "nullable_int": None,
        "nullable_float": None,
        "nullable_bool": None,
        "nullable_string": None,
    }
    inferred = {field.name: field.field_type for field in captured["schema"].fields}
    assert inferred["nullable_int"] == FieldType.INTEGER
    assert inferred["nullable_float"] == FieldType.FLOAT
    assert inferred["nullable_bool"] == FieldType.BOOLEAN
    assert inferred["nullable_string"] == FieldType.STRING


def test_cookbook_show_rejects_path_traversal():
    from typer.testing import CliRunner

    import gsab.cli as cli

    result = CliRunner().invoke(cli.app, ["cookbook", "show", "../encryption"])
    assert result.exit_code == 1
    assert "No recipe" in result.output


def test_mcp_invocation_skips_update_notification(monkeypatch):
    pytest.importorskip("mcp")
    from typer.testing import CliRunner

    import gsab.cli as cli
    import gsab.mcp.server as mcp_server
    import gsab.utils.update_check as update_check

    calls = []
    monkeypatch.setattr(
        update_check, "notify_if_outdated", lambda stream=None: calls.append("notify")
    )
    monkeypatch.setattr(mcp_server, "main", lambda *args, **kwargs: None)

    result = CliRunner().invoke(cli.app, ["mcp"])
    assert result.exit_code == 0, result.output
    assert calls == []

    result = CliRunner().invoke(cli.app, ["version"])
    assert result.exit_code == 0
    assert calls == ["notify"]


# --- TUI hardening -----------------------------------------------------------------------


def test_tui_model_includes_sheet_lifecycle_operations():
    from gsab import AccessPolicy
    from gsab.tui.model import OPERATIONS, probe

    for op in ("chart", "rename_sheet", "unshare", "delete_sheet"):
        assert op in OPERATIONS
    assert probe(AccessPolicy(read_only=True), "chart", "S")[0] is False
    blocked, detail = probe(AccessPolicy(confirm_destructive=True), "delete_sheet", "S")
    assert not blocked and "confirm" in detail
    assert probe(AccessPolicy(confirm_destructive=True), "delete_sheet", "S", confirm=True)[0]


async def test_tui_load_mutates_policy_in_place_and_feed_is_bounded(tmp_path):
    pytest.importorskip("textual")
    from textual.widgets import Input, RichLog

    from gsab import AccessPolicy
    from gsab.tui.app import PolicyConsole

    path = tmp_path / "policy.json"
    AccessPolicy(read_only=True, allowed_sheets=["ONE"], max_share_role="reader").save(str(path))
    app = PolicyConsole()
    async with app.run_test(size=(160, 60)) as pilot:
        original = app.policy
        app.query_one("#profile_path", Input).value = str(path)
        await pilot.pause()
        await pilot.click("#load")
        await pilot.pause()

        assert app.policy is original
        assert app.policy.read_only is True
        assert app.policy.allowed_sheets == ["ONE"]
        assert app.policy.max_share_role == "reader"
        assert app.policy.on_activity is not None
        assert app.query_one("#feed", RichLog).max_lines == 1000


async def test_tui_share_probe_resolves_default_role_in_activity_event():
    pytest.importorskip("textual")
    from textual.widgets import Select

    from gsab.tui.app import PolicyConsole

    app = PolicyConsole()
    async with app.run_test(size=(160, 60)) as pilot:
        app.policy.default_share_role = "writer"
        events = []
        feed_hook = app.policy.on_activity

        def capture(event):
            events.append(event)
            feed_hook(event)

        app.policy.on_activity = capture
        app.query_one("#op", Select).value = "share"
        await pilot.pause()
        await pilot.click("#check")
        await pilot.pause()

        assert events[-1]["op"] == "share"
        assert events[-1]["role"] == "writer"


# --- repository cleanup + docs ------------------------------------------------------------


def test_dead_quota_monitor_is_removed():
    assert not (ROOT / "src/gsab/utils/quota_monitor.py").exists()


def test_docs_warn_that_concurrent_row_shifts_can_move_physical_row_indices():
    roadmap = (ROOT / "ROADMAP.md").read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for text in (roadmap, readme):
        assert "inserts rows above" in text
        assert "physical row" in text
        assert "delete()" in text
