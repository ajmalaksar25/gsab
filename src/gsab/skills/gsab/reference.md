# GSAB API reference

Async unless noted. Import from `gsab`.

## Schema & fields

- `Schema(name: str, fields: list[Field])` — names the tab and declares its columns.
- `Field(name, field_type, required=True, unique=False, primary_key=False, default=None, min_length=None, max_length=None, pattern=None, min_value=None, max_value=None, validation_rules=None, encrypted=False)`
  - `primary_key=True` implies `required` + `unique` and is the default `upsert()` key (max one per schema). `unique=True` is enforced on insert/upsert via read-check-write (`DuplicateKeyError`).
  - All constraints are enforced on every write: `min_value`/`max_value`, `min_length`/`max_length`, `pattern`, and custom `validation_rules`. A field with a `default` is optional.
- `FieldType.{STRING, INTEGER, FLOAT, BOOLEAN, DATE, DATETIME, JSON}` — converted/validated on write, coerced back on read. `JSON` stores a `dict`/`list` and round-trips it as a structured object. `ENCRYPTED` is a legacy string-encrypted type and implies `encrypted=True`; prefer `encrypted=True` on a typed field.
- `ValidationRule(condition: Callable[[Any], bool], error_message: str)` — custom checks.
- `Schema.from_dataclass(cls, name=None, *, primary_key=None, unique=(), encrypted=())` — build a schema from a stdlib `@dataclass`. Maps `str`/`int`/`float`/`bool`/`date`/`datetime` to their field types, `dict`/`list`/`Any` to JSON, and `Optional[T]` to optional; dataclass defaults and default factories become field defaults.
- `Schema.from_pydantic(model_cls, name=None, *, primary_key=None, unique=(), encrypted=())` — same for a Pydantic v2 `BaseModel`, duck-typed through `model_fields` so pydantic is not a GSAB dependency. Carries `min_length`, `max_length`, `pattern`, and `ge`/`gt`/`le`/`lt` constraints (as GSAB's inclusive min/max bounds). Both builders raise `ValidationError` for unsupported classes/annotations or unknown key/unique/encrypted names. *(Beta — API may change.)*
- The distribution ships `py.typed` (PEP 561), so type checkers use GSAB's inline annotations. *(Beta.)*

## Connection

- `SheetConnection(credentials_path=None, *, credentials=None, service_account_file=None, scopes=None, interactive=False, reads_per_minute=None, writes_per_minute=None)`
  - **Shared budgets (Beta, API may change).** Set either to a positive integer. Each defaults to off. Managers on this connection run immediately until that many attempts fall in the last 60 seconds, then wait in order for a slot. Retries count. A batch is one request.
  - [Sheets API limits](https://developers.google.com/workspace/sheets/api/limits) default to 60 reads and 60 writes per minute per user per project, 300 of each per project. Other connections and processes share Google's quota but have independent budgets.
  - Reads include metadata, key checks and headers, even before writes or `select().run()`. Drive calls and the gviz request in `query()` are outside both budgets.
  - `await connect()` — resolve credentials + build the client (called lazily by SheetManager).
  - `is_connected() -> bool`
  - `await sheet_info(sheet_id)` — `{"sheet_id", "title", "url", "tabs": [{"title", "url"}]}`.
  - Credential resolution order: explicit service account → cached `gsab auth login` token → gcloud ADC → (interactive browser).

**Tests:** `MemoryConnection()` in place of `SheetConnection()` keeps sheets in memory (no account or network; call `create_sheet` first). Same validation, filters and types; `query()` / `select().run()` raise `ValidationError`.

## Join rows (Beta, API may change)

`join(left, right, *, on, how="inner", suffix="") -> list[dict]` is synchronous. Pass two `read()` results. It makes no requests and leaves both inputs unchanged.

- Use `on="id"` for a shared field or `on=("customer_id", "id")` to keep both names. Keys match by Python type and value, so `"1"` differs from `1`. `None` and `""` never match. Missing key fields and unhashable keys such as lists or dictionaries raise `ValidationError`.
- Each match gives one row, in left order then right order. `how="left"` also keeps unmatched left rows, filling right fields with `None`. An empty right list adds no fields.
- Except for a shared key, duplicate fields raise `ValidationError`. Use `suffix="_customer"` to rename only the conflicts on the right. The new names must be free on both sides.

## SheetManager(connection, schema, encryption_key=None, *, policy=None, sheet_id=None)

`policy` is an `AccessPolicy` (see below) enforced on every operation — read-only, sheet allowlist, share-role cap, destructive-confirm, and an activity feed. Defaults to a permissive policy. Pass `sheet_id` to attach to an existing spreadsheet in one line *(Beta)*. A manager is also an async context manager: `async with SheetManager(...) as db:` connects on entry and closes cached transport resources on exit (it never deletes sheet data).

- `await create_sheet(title) -> str` — create the spreadsheet, return its id.
- `await create_tab() -> int` *(Beta)* — add this schema's tab to an already-bound spreadsheet, write its header row, and return the tab's numeric `sheetId`.
- `await ensure_tab() -> int` *(Beta)* — return the tab id, creating the tab only when missing.
- `await SheetManager.from_sheet(connection, sheet_id, *, tab=None, policy=None, encryption_key=None)` *(Beta)* — attach to an existing spreadsheet. `tab` is a title or zero-based index (default tab 0); the live header row becomes an all-optional STRING schema. `sheet_id` also takes the sheet's link; a link to a tab opens that tab.
- `await insert(data: dict) -> dict` — returns the stored row as `read()` would give it (defaults and types filled in), without an extra API call.
- Every write puts each value under the live header with that field's name, so people can reorder or add columns in Google Sheets. An empty first row gets the schema's header; a schema field with no header is added as a new column at the right end.
- `await bulk_insert(records: list[dict], *, returning=False) -> int | list[dict]` — many rows in one append; returns the count, or with `returning=True` the stored rows in input order. Rejects a duplicate `unique`/`primary_key` value with `DuplicateKeyError`.
- `await upsert(data: dict, *, key=None) -> "inserted" | "updated"` — insert, or update the row whose key matches (default key = the schema's primary key). Omitted fields keep their current value.
- `await bulk_upsert(records: list[dict], *, key=None) -> {"inserted": int, "updated": int}` — batch insert-or-update; last entry wins per key. One append + one batched update. Read-check-write (no conditional write), so concurrent inserts of the same new key can race.
- `await read(filters: dict | None = None, *, limit=None, offset=0, sort=None, fields=None) -> list[dict]` — dicts keyed by field name, schema-typed.
  - Unknown filter fields raise `ValidationError` with the available names, including inside `$or`. This applies to all methods that take filters.
  - Filters: `{field: value}` (equality) or `{field: {op: value}}`. Values are converted to the column's type, so `"1"` and `1` find the same INTEGER row and `"2026-01-01"` works on a DATE; a value that can't be converted (`1.5` or `"abc"` on an INTEGER) equals nothing. A text column ordered against a number (`{"$gt": 9}`) compares numerically.
  - Rows a person has cleared are skipped, not returned as empty records.
  - Operators: `$eq $ne $gt $gte $lt $lte $in $nin $contains $regex`.
  - `$or`: `{"$or": [f1, f2], "status": "open"}` is (f1 or f2) and status is open. Each entry is a full filter and may nest `$or`; `{"$or": []}` matches no rows. Same in `count`, `update`, `delete` and the MCP tools. `select().where()` has no OR across fields.
  - `limit`/`offset` are non-negative (`limit=0` returns `[]`). `sort` is `"age"` ascending, `"-age"` descending, or a sequence of those keys (None values sort last). `fields` projects only those keys. Unknown sort/projection fields raise `ValidationError`. *(Pagination/sort/projection are Beta.)*
- `await get(key_value, *, key=None) -> dict | None` *(Beta)* — one row by primary key (or explicit key field).
- `await find_one(filters) -> dict | None`; `await count(filters=None) -> int` *(Beta)*.
- `select(*fields) -> QueryBuilder` *(Beta)* — injection-safe server-side query builder. Chain `.where(field, op, value)`, `.order_by(field, desc=False)`, `.limit(n)`, `.offset(n)`; inspect `.to_sql()` or execute `await .run()`. Operators: `= != < <= > >= contains starts_with ends_with in is_null is_not_null`. Values are quoted as gviz literals rather than interpolated (gviz has no escape sequences, so text containing both `'` and `"` raises `ValidationError`: use `read()` for it); `.run()` reads the live header first, so moved columns are followed; `in` expands to safe ORed equality because gviz has no IN operator.
- `watch(*, interval=2.0, filters=None, key=None, emit_initial=True)` — **async generator (Experimental)**. Polls + diffs, yields `{"added", "updated", "removed"}` change sets (keyed on the primary key); sees writes from any connection or the Google UI. Polling (~interval s), not push. Run ONE watcher per sheet and fan out to N viewers (SSE/WebSocket) — see `gsab cookbook show realtime_api`. `async for change in db.watch(): ...`
- `await update(filters: dict, updates: dict, *, expect=None) -> int` — rows changed. `filters` must hold a condition (`{}`, `{"$or": [{}]}` and `{"id": {}}` raise `ValidationError`). Writes only the changed cells, so concurrent edits to *different* fields of the same row don't clobber each other.
- `await delete(filters: dict, *, confirm=False, expect=None) -> int` — rows deleted (handles duplicate rows correctly). `filters` must hold a condition (`{}`, `{"$or": [{}]}` and `{"id": {}}` raise `ValidationError`). If the policy sets `confirm_destructive`, pass `confirm=True`.
- For either write, pass the values you last saw, e.g. `await db.delete({"id": 1}, expect={"qty": 5})`. GSAB compares by column type, including encrypted columns. `None` means blank. An empty dict or unknown field raises `ValidationError`. If no rows match, the call returns `0`. Any mismatch raises `ConflictError` before any write. The check uses the usual read and catches manual edits. Sheets has no conditional write, so an edit can still land between the check and the write.
- `await update_all(updates: dict) -> int`; `await delete_all(*, confirm=False) -> int` — every row, on purpose; the header stays.
- `await query(sql: str) -> list[dict]` — server-side Google Visualization query. Columns are letters; `column(name)` maps a field to its letter. Schema columns come back typed/decrypted; aggregates stay gviz-native.
- `column(field_name: str) -> str` — e.g. `"A"`. Follows the live header once the manager has read or written the tab; schema order until then.
- `await to_dataframe(filters=None)` / `await from_dataframe(df) -> int` (NaN/NaT/None become empty cells) — needs `gsab[pandas]`.
- `await chart(*, x, y, kind="COLUMN", title="", anchor_col=None) -> int` — native in-sheet chart. `kind`: COLUMN, BAR, LINE, AREA, SCATTER, COMBO, STEPPED_AREA, PIE. `y` is a field or a list of fields; PIE takes one, COMBO draws the first as columns and the rest as lines.
- `await rename_sheet(new_title) -> None`
- `await share(*, role=None) -> str` — make the sheet public (anyone with the link), return its URL. `role` `"reader"`/`"commenter"`/`"writer"` (the Sheets UI term `"editor"` is an alias for `"writer"`); defaults to the policy's `default_share_role` ("reader") and is capped by its `max_share_role`. Works on the `drive.file` scope, for sheets GSAB created and for chosen ones (`gsab open`) that the signed-in account may share.
- `await unshare() -> None` — revoke public access. `csv_url` (property) is the CSV-export URL and includes the exact tab's `gid` once the tab id is cached; `await get_csv_url()` *(Beta)* resolves that id first, so multi-tab sheets export the right tab. Public once shared.
- `await delete_sheet(confirm=False) -> None`

## AccessPolicy — client-side guardrails

`AccessPolicy(...)` — construct in Python and pass to `SheetManager(..., policy=...)`, or save/load as a small JSON profile to share one config across the library, the MCP server and the TUI. A guardrail layer for safety/control/visibility — **not** the security boundary (that stays the OAuth scope; a determined caller of the raw library can bypass it). Blocked actions raise `PolicyError`.

- `read_only=False` — block every mutation (create/insert/update/upsert/delete/share/chart/rename/unshare/delete_sheet).
- `allowed_sheets=None` — id allowlist on top of the `drive.file` floor; `None` = any the credential can reach. A sheet GSAB *created* is always allowed. Enforced before any network call.
- `allow_share=True`, `default_share_role="reader"`, `max_share_role="writer"` — whether `share()` is allowed at all, the role used when none is passed, and the highest role it may grant (set `max_share_role="reader"` to forbid public-edit).
- `confirm_destructive=False` — require `confirm=True` on destructive ops (`delete`, `delete_sheet`).
- `on_activity=None` — callback fired with one event dict per op (`{"op", "sheet_id", ...}`) — the feed a TUI / MCP-UI renders. Never allowed to break an operation.
- `policy.save(path)` / `AccessPolicy.load(path)` — JSON profile round-trip (the `on_activity` hook is not stored).

## Auth helpers

- `resolve_credentials(scopes=None, *, service_account_file=None, interactive=False)`
- `login()`, `logout()`, `status()`

## Exceptions (all subclass `GSABError`)

| Exception | Meaning / fix |
|---|---|
| `AuthError` | Not signed in, or token expired/revoked → run `gsab auth login`. |
| `ConnectionError` | Could not reach Google (network drop/timeout). |
| `NotFoundError` | Spreadsheet or tab not found — check the id / tab name. Google also says this for a sheet GSAB may not reach: run `gsab open "LINK"`. |
| `PermissionDeniedError` | Account can't access the sheet, or scope not granted. |
| `QuotaExceededError` | Rate-limited; GSAB retries 429/5xx with backoff. |
| `ValidationError` | A record, filter, argument or query was rejected (also a `ValueError`). |
| `DuplicateKeyError` | A write would duplicate a `unique`/`primary_key` value — use `upsert()`. |
| `ConflictError` | Re-read before retrying. `error.conflicts` lists each differing row's current checked values plus the primary key, or the filter fields if there's no key. It may contain decrypted values. |
| `EncryptionError` | Encryption/decryption failed, or an encrypted schema has no key — pass `encryption_key=` or set `ENCRYPTION_KEY`. |
| `PolicyError` | An `AccessPolicy` guardrail blocked the action (read-only, sheet not allowed, share-role cap, needs `confirm=True`). |
| `APIError` | Unexpected Google Sheets API error. |

`query()` raises `ConnectionError` immediately for TLS certificate errors. Transient failures (429/5xx, dropped connections, timeouts) are retried automatically with exponential backoff before raising. An insert is retried only on rate limits: if the connection drops, `ConnectionError` says to check the sheet first, because Google may already have stored the row.

## CLI

```bash
gsab auth login [--full] [--client-secrets PATH] [--no-browser]
gsab open [LINK] [--no-browser]           # choose existing sheets in Google's file window
gsab auth status [--json]
gsab auth logout
gsab version
gsab doctor [--live] [--json]
gsab init [PATH] [--fastapi]
gsab help [command]
gsab skill install [--project] [--portable] [--path DIR]
gsab mcp [--read-only] [--policy PATH]   # MCP server (needs `pip install "gsab[mcp]"`)
gsab tui [--policy PATH]                  # access-control TUI (needs `pip install "gsab[tui]"`)
```

- `auth status --json` and `doctor --json` *(Beta)* print machine-readable JSON for `jq`/scripts.
- `init --fastapi` scaffolds a FastAPI CRUD service whose GSAB exception handler maps `ValidationError` to 422, `NotFoundError` to 404, `AuthError` to 401, `DuplicateKeyError` to 409, `QuotaExceededError` to 429, `PolicyError` to 403, `EncryptionError` to 500, and other GSAB errors to 502.
- `mcp --read-only` — expose only the read/query tools (no create/insert/update/delete/share).
- `mcp --policy PATH` — run under an `AccessPolicy` JSON profile (allowed sheets, share-role cap, etc.).
- `tui` — a terminal cockpit to edit an `AccessPolicy`, probe what it allows/blocks, and watch a live `on_activity` feed; save/loads the same JSON profile `--policy` reads.

## MCP server

`gsab mcp` runs a Model Context Protocol server (stdio) so ANY MCP client (Claude Desktop/Code, Codex, Cursor, Zed, Cline, OpenCode, …) can use a sheet as a database. Tools: `create_sheet(title, columns, primary_key?)`, `columns`, `insert`, `read`, `update`, `delete`, `upsert`, `query`, `share`, `open_sheet(link?)`. When a sheet is refused, or the user names one without a link, call `open_sheet`: the user chooses it in Google's window, and the answer lists its tabs. If it answers `waiting`, ask the user to choose, then call it again with the same link. Every `sheet_id` also takes a link, and a tab's link works on that tab. Columns are text and follow the sheet's live header on every call. If supplied, `primary_key` must be in `columns`. Both `update` and `delete` accept `expect` as a JSON object. Use `null` for an empty cell. Uses your existing GSAB auth. Configure the client to run command `gsab` with args `["mcp"]`.

Access control: `gsab mcp --read-only` registers only the read/query tools; `gsab mcp --policy profile.json` binds an `AccessPolicy` (allowed sheets enforced before any network call, share-role cap, destructive-confirm). The `delete` tool is labeled destructive, takes `confirm` for policies that require it, and returns an explicit "permanent, cannot be undone" warning. Embedding: `from gsab.mcp.server import build_server; build_server(read_only=..., policy=...)`.

Env vars: `GSAB_NO_KEYRING=1` (skip the OS keychain — fixes macOS re-prompts), `GSAB_NO_UPDATE_CHECK=1` (silence the update notice), `GSAB_SERVICE_ACCOUNT` (headless auth).
