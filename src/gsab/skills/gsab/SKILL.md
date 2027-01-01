---
name: gsab
description: >
  Use GSAB (Google Sheets as a Backend) — a Python library + CLI that treats a Google
  Spreadsheet like a database: typed schemas, validation, field encryption, async CRUD,
  server-side queries and native charts. Use when building on GSAB, signing in to Google
  Sheets, defining a schema, reading/writing/querying/charting sheet data, or debugging
  a gsab error. Real API is async: SheetConnection, SheetManager, Schema/Field/FieldType.
---

# GSAB — Google Sheets as a Backend

GSAB treats a Google Spreadsheet like a database: one tab = one table, a `Schema` gives
it typed columns + validation, and an async `SheetManager` gives you CRUD plus server-side
`query()` and native charts. Python 3.10+.

## Setup

```bash
pip install gsab              # core
pip install "gsab[pandas]"    # + DataFrame support
gsab auth login               # one browser sign-in (drive.file scope) — no Cloud project
```

## Core usage (this is the real API — it is async)

```python
import asyncio
from gsab import SheetConnection, SheetManager, Schema, Field, FieldType

schema = Schema("users", [
    Field("id",    FieldType.INTEGER, primary_key=True),       # enforced unique key
    Field("name",  FieldType.STRING,  required=True, max_length=80),
    Field("plan",  FieldType.STRING,  default="free"),       # default => optional
    Field("price", FieldType.FLOAT, required=False),
])

async def main():
    db = SheetManager(SheetConnection(), schema)   # connects lazily
    await db.create_sheet("My App DB")             # creates the spreadsheet, returns its id

    await db.insert({"id": 1, "name": "Ada", "plan": "pro", "price": 9.5})
    await db.bulk_insert([{ "id": 2, "name": "Linus", "plan": "free" }])
    # duplicate id now raises DuplicateKeyError — use upsert() to insert-or-update:
    await db.upsert({"id": 1, "plan": "team"})         # -> "updated" (omitted fields kept)
    await db.bulk_upsert([{ "id": 3, "name": "Grace" }])  # -> {"inserted": 1, "updated": 0}

    rows = await db.read({"plan": "pro"})              # Python-side filter
    rows = await db.read({"price": {"$gte": 5}})       # operators: $eq $ne $gt $gte $lt $lte $in $nin $contains $regex
    rows = await db.read({"$or": [{"plan": "pro"}, {"price": {"$gte": 5}}]})  # any of them

    hits = await db.query("SELECT A, C WHERE C = 'team' ORDER BY A DESC")  # server-side (gviz); columns by letter
    await db.update({"id": 1}, {"plan": "pro"}, expect={"plan": "team"})
    await db.delete({"plan": "free"})                  # returns rows deleted

    await db.chart(x="name", y="price", kind="COLUMN", title="Price by user")  # native in-sheet chart

asyncio.run(main())
```

## Rules of thumb

- Await the manager's data methods inside an async function.
- To join two `read()` results in Python, use `from gsab import join` and `join(orders, customers, on=("customer_id", "id"), how="left", suffix="_customer")` (Beta, API may change). This is synchronous. Match the key types in both schemas.
- One `SheetManager` binds one `SheetConnection` + one `Schema` (one tab). `create_sheet(title)` makes a new spreadsheet.
- For a sheet the user already has, run `gsab open "LINK"` (without a link they browse their sheets). It waits while they choose the sheet in Google's window. Then use `await SheetManager.from_sheet(SheetConnection(), "LINK")`. Do the same after a `NotFoundError` or `PermissionDeniedError` on a sheet GSAB didn't create. Don't suggest `gsab auth login --full` for this.
- For bursts, share one `SheetConnection(reads_per_minute=60, writes_per_minute=60)` across managers (Beta, API may change). Each optional budget counts Sheets requests including retries. Leave room for other connections.
- A `primary_key=True` (or `unique=True`) field is enforced: a duplicate `insert` raises `DuplicateKeyError`. Use `upsert(data)` / `bulk_upsert(records)` for idempotent insert-or-update keyed on the PK (read-check-write; concurrent inserts of the same new key can still race).
- Unknown filter fields raise `ValidationError`, even inside `$or`. Check the listed field names. For MCP `create_sheet`, choose a `primary_key` from `columns` or omit it.
- Pass the values you last read as `expect` to `update` or `delete` (also over MCP). If any matching row differs, `ConflictError` stops the whole write. Re-read before retrying. Sheets has no conditional write, so an edit after the check can still be missed.
- Columns are matched by header name on every read and write, so people can reorder or add columns in the sheet.
- Numbers/bools are stored in their real type, so server-side `query()` numeric filters work; strings stay inert text.
- Field types: `STRING, INTEGER, FLOAT, BOOLEAN, DATE, DATETIME, JSON, ENCRYPTED`. Mark a field `encrypted=True` and pass `encryption_key=` to seal it.
- Errors all subclass `GSABError` with actionable messages (e.g. `AuthError` → "run `gsab auth login`").

## Going further

- Full API surface + the error/exception hierarchy: see [reference.md](reference.md).
- Lock down what the library (or an AI agent) may do with `AccessPolicy` — `read_only`, an allowed-sheets allowlist, a share-role cap, destructive-confirm, an activity feed. Pass it to `SheetManager(..., policy=...)`, run `gsab mcp --read-only` / `--policy profile.json`, or edit + probe it live with `gsab tui` (Experimental; `pip install "gsab[tui]"`). See [reference.md](reference.md).
- Cookbook (import a CSV, server-side queries, encryption, pandas analytics): see [recipes.md](recipes.md).
- Build a REST API on GSAB: use the `gsab-fastapi` skill.
- Canonical docs: https://gsab.ajmalaksar.com/docs (and /llms-full.txt to paste into any LLM).
