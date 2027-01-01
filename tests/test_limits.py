import asyncio
from collections import Counter
from types import SimpleNamespace

import pytest

from gsab import (
    MemoryConnection,
    QuotaExceededError,
    SheetConnection,
    SheetManager,
    ValidationError,
)
from tests.conftest import (
    FailingThenOK,
    FakeConnection,
    GvizResponse,
    GvizSession,
    Values,
    gviz_payload,
    http_error,
    pk_schema,
)

yield_once = asyncio.sleep


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(now=0.0)

    async def sleep(delay):
        due = clock.now + delay
        await yield_once(0)
        clock.now = max(clock.now, due)

    async def in_process(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr("gsab.core.connection.monotonic", lambda: clock.now)
    monkeypatch.setattr("random.uniform", lambda *_: 0)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    monkeypatch.setattr(asyncio, "to_thread", in_process)
    return clock


def connection(**limits):
    conn = SheetConnection(**limits)
    conn.service = FakeConnection([["id", "age"], [0, 20]]).service
    return conn


@pytest.mark.parametrize("option", ["reads_per_minute", "writes_per_minute"])
@pytest.mark.parametrize("value", [0, -1, True, 1.5, "60"])
def test_invalid_budget(option, value):
    with pytest.raises(ValidationError, match=f"{option}.*positive integer"):
        SheetConnection(**{option: value})


async def test_reads_roll_off_individually_and_writes_are_separate(clock):
    conn = connection(reads_per_minute=2, writes_per_minute=1)
    db = SheetManager(conn, pk_schema(), sheet_id="S")
    await db.read()
    clock.now = 17
    await db.bulk_insert([{"id": 1, "age": 10}, {"id": 2, "age": 11}])
    assert clock.now == 17
    await db.get_csv_url()
    assert clock.now == 60
    await db.read()
    assert clock.now == 77


async def test_metadata_and_headers_count_but_drive_and_gviz_do_not(clock):
    conn = connection(reads_per_minute=1, writes_per_minute=1)
    conn.drive_service = MemoryConnection().drive_service
    conn.credentials = object()
    conn._authorized_session = GvizSession([GvizResponse(200, gviz_payload()) for _ in range(2)])
    db = await SheetManager.from_sheet(conn, "S")
    assert clock.now == 60
    await db.share()
    await db.unshare()
    await db.query("SELECT A")
    assert clock.now == 60
    await db.select("id").run()
    assert clock.now == 120


async def test_rate_limited_append_counts_each_attempt(monkeypatch, clock):
    append = FailingThenOK(http_error(429))
    monkeypatch.setattr(Values, "append", lambda *_args, **_kwargs: append)
    db = SheetManager(connection(writes_per_minute=1), pk_schema(), sheet_id="S")
    await db.insert({"id": 1, "age": 30})
    assert (append.calls, clock.now) == (2, 60)
    await db.insert({"id": 2, "age": 30})
    assert clock.now == 120


async def test_cancel_sleeping_and_queued_readers_preserves_arrival_order(clock):
    conn = connection(reads_per_minute=1)
    db = SheetManager(conn, pk_schema(), sheet_id="S")
    done = []

    async def read(i):
        await db.read()
        done.append((i, clock.now))

    await read(0)
    tasks = [asyncio.create_task(read(i)) for i in range(1, 6)]
    await yield_once(0)
    tasks[0].cancel()
    tasks[2].cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    assert tasks[0].cancelled() and tasks[2].cancelled()
    assert done == [(0, 0), (2, 120), (4, 240), (5, 300)]
    await read(6)
    assert clock.now == 360


def test_reuse_after_contention_in_another_loop_preserves_budget(clock):
    db = SheetManager(connection(reads_per_minute=1), pk_schema(), sheet_id="S")

    async def burst():
        await asyncio.gather(db.read(), db.read(), db.read())

    asyncio.run(burst())
    assert clock.now == 120
    asyncio.run(burst())
    assert clock.now == 300


def test_threads_with_their_own_event_loops_share_one_queue(monkeypatch):
    budget = SheetConnection(reads_per_minute=2)._reads
    waits = []

    async def sleep(delay):
        waits.append(round(delay))
        raise asyncio.CancelledError

    monkeypatch.setattr("gsab.core.connection.monotonic", lambda: 0.0)
    asyncio.run(budget.acquire())
    asyncio.run(budget.acquire())
    budget._waiting.extend([object(), object()])
    monkeypatch.setattr(asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(budget.acquire())
    assert waits == [120]
    assert (list(budget._started), len(budget._waiting)) == ([0, 0], 2)


async def test_cancelling_out_of_order_never_exceeds_the_budget(clock):
    budget = SheetConnection(reads_per_minute=2)._reads
    starts = []

    async def start():
        await budget.acquire()
        starts.append(clock.now)

    def queue(count):
        return [asyncio.create_task(start()) for _ in range(count)]

    real_sleep, held = asyncio.sleep, asyncio.Event()

    async def sleep_when_released(delay):
        await held.wait()
        await real_sleep(delay)

    asyncio.sleep = sleep_when_released
    try:
        first = queue(5)
        await yield_once(0)
        first[2].cancel()
        first[3].cancel()
        await yield_once(0)
        second = queue(3)
        await yield_once(0)
        second[1].cancel()
        await yield_once(0)
        last = queue(1)
        await yield_once(0)
        held.set()
        await asyncio.gather(*first, *second, *last, return_exceptions=True)
    finally:
        asyncio.sleep = real_sleep
    assert len(starts) == 6
    assert all(later - earlier >= 60 for earlier, later in zip(starts, starts[2:], strict=False))


@pytest.mark.parametrize("operation", ["insert", "update"])
@pytest.mark.parametrize("limited", [False, True])
async def test_200_concurrent_writes_across_managers(monkeypatch, clock, operation, limited):
    attempts = Counter()

    class Write:
        def execute(self):
            minute = int(clock.now // 60)
            attempts[minute] += 1
            if attempts[minute] > 60:
                raise http_error(429)
            return {}

    monkeypatch.setattr(Values, "append", lambda *a, **kw: Write())
    monkeypatch.setattr(Values, "batchUpdate", lambda *a, **kw: Write())
    conn = connection(**({"writes_per_minute": 60} if limited else {}))
    managers = [SheetManager(conn, pk_schema(), sheet_id=sheet) for sheet in ("A", "B")]

    async def write(i):
        db = managers[i % 2]
        if operation == "insert":
            return await db.insert({"id": i + 1, "age": 30})
        return await db.update({"id": 0}, {"age": i})

    results = await asyncio.gather(*(write(i) for i in range(200)), return_exceptions=True)
    failures = [result for result in results if isinstance(result, BaseException)]
    assert all(isinstance(error, QuotaExceededError) for error in failures)
    assert len(failures) == (0 if limited else 140)
    if limited:
        assert attempts == {0: 60, 1: 60, 2: 60, 3: 20}
        assert clock.now == 180
