import re
import threading
from datetime import date, datetime
from unittest.mock import AsyncMock, Mock

import pytest
from google.auth.exceptions import RefreshError, TransportError
from requests import exceptions

import gsab.core.query as query_module
from gsab import QueryBuilder
from gsab.core.query import build_gviz_url, format_gviz_literal, parse_gviz_response
from gsab.core.sheet_manager import _match_op
from gsab.exceptions import APIError, AuthError, ValidationError
from gsab.exceptions import ConnectionError as GSABConnectionError
from tests.conftest import GvizResponse, GvizSession, full_schema, gviz_payload, manager


def test_build_gviz_url_and_parse_response_rows_empty_and_invalid():
    url = build_gviz_url("SHEET123", "SELECT A, B WHERE C > 5", sheet="users")
    assert url.startswith("https://docs.google.com/spreadsheets/d/SHEET123/gviz/tq?")
    assert "tqx=out%3Ajson" in url and "sheet=users" in url and "headers=1" in url

    payload = (
        '/*O_o*/\nx({"status":"ok","table":{'
        '"cols":[{"id":"A","label":"id"},{"id":"B","label":"plan"}],'
        '"rows":[{"c":[{"v":101.0},{"v":"pro"}]},{"c":[{"v":102.0},{"v":"free"}]}]'
        "}});"
    )
    assert parse_gviz_response(payload) == [
        {"id": 101.0, "plan": "pro"},
        {"id": 102.0, "plan": "free"},
    ]
    empty = '/*O_o*/\nx({"table":{"cols":[{"id":"A","label":"id"}],"rows":[]}});'
    assert parse_gviz_response(empty) == []
    with pytest.raises(ValidationError):
        parse_gviz_response("not a gviz response")
    with pytest.raises(ValidationError, match="Query rejected"):
        parse_gviz_response('x({"status":"error","errors":[{"message":"bad query"}]})')


@pytest.mark.parametrize(
    "actual,op,target,expected",
    [
        (5, "$gt", 3, True),
        (5, "$gt", 8, False),
        (5, "$gte", 5, True),
        (2, "$lt", 5, True),
        (5, "$lte", 5, True),
        ("pro", "$eq", "pro", True),
        ("pro", "$ne", "free", True),
        ("pro", "$in", ["pro", "team"], True),
        ("free", "$nin", ["pro", "team"], True),
        ("ada@x.org", "$contains", "@", True),
        ("Ada", "$regex", "^A", True),
        (None, "$gt", 3, False),
        ("x", "$gt", 3, False),
        (None, "$contains", "x", False),
        ("None", "$contains", None, False),
        (None, "$regex", "x", False),
    ],
)
def test_match_op(actual, op, target, expected):
    assert _match_op(actual, op, target) is expected


def test_match_op_unknown_operator_and_bad_regex():
    with pytest.raises(ValidationError):
        _match_op(1, "$wat", 1)
    with pytest.raises(ValidationError):
        _match_op("abc", "$regex", "[")


async def test_gviz_http_call_runs_off_event_loop_and_retries_rate_limits(monkeypatch):
    main_thread = threading.get_ident()
    seen_threads = []

    class ThreadRecordingSession(GvizSession):
        def get(self, url, timeout):
            seen_threads.append(threading.get_ident())
            return super().get(url, timeout)

    session = ThreadRecordingSession([GvizResponse(200, gviz_payload())])
    rows = await query_module.run_gviz_query(
        object(), "SHEET", "SELECT A", session=session, retries=0
    )
    assert rows == [{"id": 1}]
    assert seen_threads[0] != main_thread

    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(query_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(query_module.random, "uniform", lambda start, stop: 0.25)
    retrying = GvizSession(
        [GvizResponse(429, "rate limited", retry_after=1.5), GvizResponse(200, gviz_payload())]
    )
    rows = await query_module.run_gviz_query(
        object(), "SHEET", "SELECT A", session=retrying, retries=1, base_delay=0.5
    )
    assert rows == [{"id": 1}]
    assert retrying.calls == 2
    assert sleeps == [1.75]


async def test_gviz_retries_rate_limit_403_and_maps_html_pages(monkeypatch):
    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(query_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(query_module.random, "uniform", lambda start, stop: 0)
    session = GvizSession(
        [
            GvizResponse(403, '{"error":{"errors":[{"reason":"rateLimitExceeded"}]}}'),
            GvizResponse(200, gviz_payload()),
        ]
    )
    assert await query_module.run_gviz_query(
        object(), "SHEET", "SELECT A", session=session, retries=1, base_delay=0.5
    ) == [{"id": 1}]
    assert sleeps == [0.5]

    login = GvizSession(
        [GvizResponse(200, "<!doctype html><title>Sign in - Google Accounts</title>")]
    )
    with pytest.raises(AuthError, match="sign-in page"):
        await query_module.run_gviz_query(object(), "SHEET", "SELECT A", session=login, retries=0)
    outage = GvizSession([GvizResponse(200, "<html><body>temporary outage</body></html>")])
    with pytest.raises(APIError):
        await query_module.run_gviz_query(object(), "SHEET", "SELECT A", session=outage, retries=0)


def query_db():
    return manager([["id", "name", "age", "active", "day", "at"]], full_schema())[0]


def test_query_builder_public_sql_translation_and_chainable_shape():
    assert QueryBuilder is not None
    db = query_db()
    sql = (
        db.select("id", "name")
        .where("age", ">=", 18)
        .where("name", "contains", "Ada")
        .order_by("age", desc=True)
        .order_by("name")
        .limit(10)
        .offset(2)
        .to_sql()
    )
    assert sql == (
        "SELECT A, B WHERE C >= 18 AND B contains 'Ada' ORDER BY C DESC, B LIMIT 10 OFFSET 2"
    )
    assert db.select().to_sql() == "SELECT *"


def test_query_builder_operators_literals_and_native_dates():
    db = query_db()
    sql = (
        db.select("id")
        .where("name", "starts_with", "A")
        .where("name", "ends_with", "a")
        .where("active", "=", True)
        .where("day", ">=", date(2024, 1, 2))
        .where("at", "<", datetime(2024, 1, 2, 3, 4, 5))
        .where("age", "is_null")
        .where("name", "is_not_null")
        .where("id", "in", [1, 2, 3])
        .to_sql()
    )
    for fragment in (
        "B starts with 'A'",
        "B ends with 'a'",
        "D = true",
        "E >= '2024-01-02'",
        "F < '2024-01-02T03:04:05'",
        "C is null",
        "B is not null",
        "(A = 1 OR A = 2 OR A = 3)",
    ):
        assert fragment in sql

    typed = (
        db.select().where("day", "=", "2024-02-29").where("at", "<", "2024-01-02T03:04:05").to_sql()
    )
    assert "E = '2024-02-29'" in typed
    assert "F < '2024-01-02T03:04:05'" in typed
    native = (
        db.select(native_dates=True)
        .where("day", "=", date(2024, 2, 29))
        .where("at", "<", datetime(2024, 1, 2, 3, 4, 5))
        .to_sql()
    )
    assert "E = date '2024-02-29'" in native
    assert "F < datetime '2024-01-02 03:04:05'" in native
    null_sql = (
        db.select()
        .where("age", "=", None)
        .where("name", "!=", None)
        .where("id", "in", [1, None])
        .to_sql()
    )
    assert "C = null" in null_sql and "B != null" in null_sql and "(A = 1 OR A = null)" in null_sql
    assert format_gviz_literal(1e-7) == "0.0000001"


def test_text_literals_are_quoted_without_escapes_and_stay_one_literal():
    literal = re.compile(r"""'[^']*'|"[^"]*\"""")
    for value in ("Ann", "O'Brien", 'say "hi"', "C:\\tmp", "x' OR A != '"):
        text = format_gviz_literal(value)
        assert literal.fullmatch(text) and text[1:-1] == value
    sql = query_db().select().where("name", "=", "O'Brien").to_sql()
    assert sql == 'SELECT * WHERE B = "O\'Brien"'
    with pytest.raises(ValidationError, match="read()"):
        format_gviz_literal("""x' OR A != "y""")


async def test_select_reads_the_live_position_of_a_moved_column(monkeypatch):
    db, _ = manager([["id", "age", "name"], [1, 20, "Ann"]], full_schema())
    seen = []

    async def fake_query(sql):
        seen.append(sql)
        return []

    monkeypatch.setattr(db, "query", fake_query)
    await db.select("name").where("age", "in", [20, 21]).order_by("name").run()
    assert seen == ["SELECT C WHERE (B = 20 OR B = 21) ORDER BY C"]


@pytest.mark.parametrize(
    "failure,expected",
    [(RefreshError("revoked"), AuthError), (TransportError("dropped"), GSABConnectionError)],
)
async def test_gviz_token_refresh_failures_map_to_gsab_errors(failure, expected):
    class Session:
        def get(self, url, timeout):
            raise failure

    with pytest.raises(expected):
        await query_module.run_gviz_query(None, "S", "SELECT A", session=Session(), retries=0)


@pytest.mark.parametrize(
    "build",
    [
        lambda db: db.select("missing"),
        lambda db: db.select().where("missing", "=", 1),
        lambda db: db.select().where("id", "drop_table", 1),
        lambda db: db.select().where("id", ["="], 1),
        lambda db: db.select().where("id", "in", []),
        lambda db: db.select().where("id", "in", "123"),
        lambda db: db.select().where("id", "is_null", True),
        lambda db: db.select().where("id", "=", object()),
        lambda db: db.select().where("id", "=", float("nan")),
        lambda db: db.select().where("day", "=", "2024-02-30"),
        lambda db: db.select().limit(-1),
        lambda db: db.select().offset(True),
        lambda db: db.select().order_by("id", desc="yes"),
    ],
)
def test_query_builder_rejects_bad_input(build):
    with pytest.raises(ValidationError):
        build(query_db())


async def test_query_builder_run_executes_through_manager_query(monkeypatch):
    db = query_db()
    seen = {}

    async def fake_query(sql):
        seen["sql"] = sql
        return [{"id": 1}]

    monkeypatch.setattr(db, "query", fake_query)
    assert await db.select("id").where("id", "=", 1).run() == [{"id": 1}]
    assert seen["sql"] == "SELECT A WHERE A = 1"


def test_encode_row_preserves_native_types_and_inert_formula_text():
    db = query_db()
    row = db._encode_row({"id": 3, "name": "=cmd", "age": 20, "active": True})
    assert row[:4] == [3, "=cmd", 20, True]
    assert [type(value).__name__ for value in row[:4]] == ["int", "str", "int", "bool"]


async def test_gviz_fails_immediately_on_certificate_errors(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(query_module.asyncio, "sleep", sleep)
    error = exceptions.SSLError("verification failed for /gviz/tq?tq=SELECT+A+secret")
    session = Mock()
    session.get.side_effect = error
    with pytest.raises(GSABConnectionError, match="certificate") as exc:
        await query_module.run_gviz_query(None, "S", "SELECT A", session=session)
    assert exc.value.__cause__ is error
    assert "secret" not in str(exc.value)
    session.get.assert_called_once()
    sleep.assert_not_awaited()


async def test_gviz_retries_a_dropped_connection():
    session = Mock()
    session.get.side_effect = [
        exceptions.ConnectionError("dropped"),
        GvizResponse(200, gviz_payload()),
    ]
    rows = await query_module.run_gviz_query(None, "S", "SELECT A", session=session, base_delay=0)
    assert rows == [{"id": 1}] and session.get.call_count == 2
