# Changelog

All notable changes to GSAB are documented here. This project follows [Semantic Versioning](https://semver.org).
Tagged releases (`vX.Y.Z`) publish to PyPI and create a GitHub Release automatically.

## [Unreleased]

## [0.14.3] — 2027-01-01

Keeps encrypted values out of two more error messages.

### Fixed
- **A failing default or an unstorable JSON value on an encrypted field no longer shows the original error**, which could contain the value.
- **A JSON field given a value that JSON cannot hold** raises `ValidationError` with the field name instead of a bare `TypeError` or `ValueError`.

## [0.14.2] — 2027-01-01

Keeps encrypted fields out of queries and error messages.

### Fixed
- **`select()` no longer gives wrong results for encrypted fields.** `where()` and `order_by()` compared the encrypted text at Google, so they returned nothing or sorted by chance. They now raise `ValidationError` and point to `read()`, as `gsab-js` does. `is_null` and `is_not_null` still work.
- **Error messages no longer show the value of an encrypted field.** `DuplicateKeyError` and the `ValidationError` for a value of the wrong type printed it, and so could a custom validation rule that raised an exception.

### Changed
- The README is now a short front page that links to the [docs](https://gsab.ajmalaksar.com/docs).

## [0.14.1] — 2027-01-01

Fixes rows lost when inserts run at the same time.

### Fixed
- **Inserts sent at the same time could overwrite each other.** `insert()`, `bulk_insert()` and the insert half of `upsert()` wrote to the row after the table Google found, so parallel writers could pick the same one. The lost row raised no error. GSAB now asks Google to insert new rows for each write, as `gsab-js` already does. Inserting rows moves anything beside or below the table, and a new row can take the style of the row above it, even a bold header.

## [0.14.0] — 2027-01-01

Use sheets you already have by choosing them in Google's own window, edit-conflict checks, and fixes for sign-in, charts and the settings screen.

### Added
- **`gsab open`: use sheets you already have.** Choose them in Google's own file window; GSAB then reaches those and no others. Before, this needed `gsab auth login --full`, which covers every sheet in the account. With a link, the window offers only that sheet.
- **MCP `open_sheet`.** An agent that is refused a sheet opens the same window for the user and carries on. It returns each sheet's title and tabs. Also available with `--read-only`; `allowed_sheets` still applies.
- **Links work as sheet ids** in `db.sheet_id`, `SheetManager(sheet_id=...)`, `from_sheet()`, `allowed_sheets` and every MCP tool. `from_sheet()` and the MCP tools open the tab the link points to.
- **`SheetConnection.sheet_info(sheet_id)`** (id or link) returns a sheet's title, link and tabs.
- **Edit conflicts.** Pass the values you last read as `expect` to `update()` or `delete()`, including over MCP. If any matching row differs, GSAB raises `ConflictError` and writes nothing. The check uses the existing read. Sheets has no conditional write, so an edit after that read can still be missed.
- **Shared request budgets (Beta).** Set `reads_per_minute` or `writes_per_minute` on `SheetConnection` to queue Sheets API attempts across its managers. Both are off by default.
- **`gsab.join()` (Beta).** Combine two `read()` results in Python with an inner or left join. Use `suffix` to keep fields with the same name.

### Changed
- **Unknown filter fields now raise `ValidationError`** in `read()`, `count()`, `find_one()`, `watch()`, `to_dataframe()` and MCP reads, even inside `$or`. A typo could previously return an empty or incorrect result. The error lists the unknown and available fields.
- **An API that is switched off in your Google Cloud project raises `APIError`**, with Google's link to enable it. It was a `PermissionDeniedError` about sheet access.
- **`chart()` refuses encrypted fields.** Google would have drawn the encrypted text.
- **`chart(kind="PIE")` takes one `y` field.** More than one raises `ValidationError`; the extra ones were dropped without a word.

### Fixed
- `gsab mcp` keeps its stdin and stdout to itself. A browser it starts could use them and break the connection to the agent.
- A sign-in made while another program refreshes the old one is no longer overwritten.
- A browser that asks the sign-in address for something else first, such as an icon, no longer ends the sign-in with a `mismatching_state` error. GSAB waits for Google's answer, and Ctrl+C stops the wait on Windows too.
- Sign-ins always use PKCE, which makes a stolen code useless to another program. Older versions of `google-auth-oauthlib` left it out.
- Google's one-time sign-in code stays out of the log. A program that logs at INFO level wrote it to stderr.
- A broken client-secrets file, or a sign-in file that can't be read or written, gives a clear message instead of a Python traceback.
- A sign-in on a computer without a browser says to use `--no-browser` instead of ending in a Python traceback.
- **`gsab tui` needs Textual 8 or newer, and now says so.** With an older one it stopped with an error while opening.
- Square brackets in a sheet id, a link or a profile path no longer close `gsab tui`.
- **Bar and combo charts work.** Google refused every `chart(kind="BAR")` and `chart(kind="COMBO")`. A combo chart draws its first `y` field as columns and the others as lines.
- **`gsab auth login`.** Pressing Cancel on Google's page, or losing the network on the way back, prints a clear message instead of a Python traceback. The page Google returns to no longer says the sign-in completed when it didn't.
- MCP `create_sheet` rejects a `primary_key` missing from `columns` before creating a spreadsheet.
- `query()` raises `ConnectionError` immediately on TLS certificate errors. Transient connection failures still retry. Neither message contains the query any more.

## [0.13.0] — 2026-12-31

Reads and writes that take less time and memory, and fixes for lost networks, certificates and policy files.

### Changed
- **Reads are faster and use less memory.** A row's other columns are converted only when it matches the filter, falls inside `limit` / `offset` and is named in `fields`. On 20,000 rows of 10 columns, `get()`, `count()` and `read(limit=10)` take about a tenth of the time they did, a full `read()` about half, with a third less memory. Writes, which read the tab first, gain too. Results, errors and the number of API calls are the same, with one exception: when a float column holds NaN, any sort on that column, in either direction, can return rows in a different order than before. NaN has no place in an order, so the old one was arbitrary too.

### Added
- **`gsab auth login` shares its bundled OAuth client with gsab-js**: signing in with it writes a copy to `bundled_client.json` in gsab's config folder, refreshed on every such login.

### Fixed
- **A lost network raises `ConnectionError`** and is retried, whatever form it takes: "network is unreachable" and dropped TLS connections came out as a raw `OSError`, which also ended a `watch()`.
- **A certificate that cannot be verified raises `ConnectionError` at once**, with a message that names the certificate, and ends a `watch()`. It came out as a raw `ssl.SSLCertVerificationError`.
- **`gsab doctor --live` exits with 1 when a step fails.** It printed "All good" and exited with 0.
- **`delete_sheet()` without the Drive API clears every column with data**, not only as many as the schema has fields.
- **With no connection, the CLI looks for a newer gsab once a day**, not on every command, which cost up to 1.5 seconds each.
- A JSON field's `default` can hold dates, as inserted values can.
- `Schema` mistakes (two primary keys, a repeated or unknown field) raise `ValidationError`, still a `ValueError`, and `AccessPolicy.load()` raises it for a file that is not a JSON object or a share role that is not text. Both closed the TUI.
- **`AccessPolicy` refuses a switch that is not true or false.** `"allow_share": "false"`, as text in a policy file, counted as true and allowed sharing.

## [0.12.0] — 2026-12-26

`$or` filters, `delete_all()` / `update_all()`, an in-memory connection for tests, and fixes for writes that changed, lost or doubled the wrong rows.

### Added
- **`MemoryConnection`**: use it in place of `SheetConnection` to test an app with no Google account or network. Same API, filters and types; `query()` / `select().run()` need Google and raise `ValidationError`.
- **`insert()` returns the stored row**, as `read()` would give it (defaults and converted types filled in), with no extra API call. It returned `None` before. `bulk_insert()` still returns the count; `bulk_insert(records, returning=True)` returns the rows in input order.
- **`delete_all()` and `update_all(updates)`** delete or update every row on purpose, and return the count. They follow the access policy like `delete()` and `update()`.
- **`$or` in filters**: `{"$or": [f1, f2], "status": "open"}` means (f1 or f2) and status is open. It nests, `{"$or": []}` matches no rows, and it works in `read`, `count`, `update`, `delete` and the MCP tools. Before, `read()` returned `[]` for it and `update()` / `delete()` rejected it.

### Fixed
- **Writes land under the right header.** `insert`, `update`, `upsert`, `chart` and `select()` used the schema's column order while reads used the sheet's header, so a column moved in Google Sheets got another field's values. They now use the live header. An empty first row gets the schema's header first; a schema field with no header is added as a new column at the right end. The MCP server re-reads the header on every call instead of once.
- **Filters convert values to the column's type.** `{"id": "1"}` on an INTEGER column, or `{"id": 1}` over MCP (where columns are text), matched nothing, so `delete({"id": {"$nin": [1, 2]}})` deleted the rows it was meant to keep. A text column ordered against a number now compares numerically.
- **An insert is never sent twice.** `httplib2` resent a write by itself when the connection closed without a reply. That now raises `ConnectionError`, which says to check the sheet before trying again.
- **`select().where()` works with apostrophes and backslashes.** gviz has no escape sequences; text is now quoted with `'` or `"`. Text containing both raises `ValidationError` before the call instead of a syntax error from Google.
- **Text columns from `query()` match `read()`**: `30`, not `30.0`, and `2026-01-15`, not `Date(2026,0,15)`.
- **`from_dataframe()` writes missing values as empty cells**, not the text `NaT` or an invalid `NaN`.
- **Cleared rows are not records**: `read()`, `count()`, `update()` and `delete()` skip them.
- **`query()` raises `AuthError` / `ConnectionError`** when the token refresh fails, as `read()` does.
- **`gsab import` accepts a true/false column with blanks.**

### Changed
- `delete()` sends one request per block of neighbouring rows instead of one per row.
- **`update()` and `delete()` refuse any filter with no condition in it**, not only `{}`: `{"$or": [{"id": 1}, {}]}` and `{"id": {}}` match every row too. Use the new `delete_all()` and `update_all()` to mean every row. `read()` and `count()` are unchanged.
- An `insert` on a schema without a `unique` field, each MCP tool call and each `select().run()` now make one extra read, of the header row.
- CI runs on Linux, macOS and Windows and weekly, and starts the built wheel's `gsab mcp` the way different apps do (`tests/hosts.py`).

## [0.11.0] — 2026-12-18

Correctness hardening, true non-blocking async, API efficiency, multi-tab support, and a typed query builder.

### Added
- **Multi-tab management** — `SheetManager(..., sheet_id=...)`, `async with SheetManager(...)`, `create_tab()`, `ensure_tab()`, `get_csv_url()` (with `&gid=`), and `SheetManager.from_sheet()` schema inference.
- **Query ergonomics** — `select()` fluent `QueryBuilder` (compiling to GViz SQL with ISO date text predicates by default and `native_dates=True` opt-in), `read(limit=, offset=, sort=, fields=)`, `get()`, `find_one()`, and `count()`.
- **Schema interop** — `Schema.from_dataclass()` and `Schema.from_pydantic()` (including strict `gt`/`lt` validation rules), plus `py.typed` PEP 561 marker.
- **CLI diagnostics** — `--json` output on `gsab auth status` and `gsab doctor`, plus service-account and ADC support in `doctor --live`.

### Changed
- **True non-blocking async** — `execute()` runs Google API calls off the event loop via `asyncio.to_thread` with per-call `AuthorizedHttp`, jittered exponential backoff honoring `Retry-After` and `403` rate limits, and `idempotent=False` protection so non-idempotent writes never replay on `IncompleteRead`/5xx.
- **API efficiency** — cached `_tab_id()` with narrow `fields` mask (refreshed on `delete()`), `values().batchUpdate` (`RAW`) for multi-cell updates, base-26 column conversion for >26 columns, and proper A1 tab quoting.
- **Packaging** — dropped stale `requirements.txt`, declared `requests`, pinned `mcp<2.0.0`, and excluded demo video binaries from the sdist.

### Fixed
- **Data fidelity & validation** — fixed `BOOLEAN` `"FALSE"` evaluating to `True` (`UNFORMATTED_VALUE`), empty cells returning `None`, strict `INTEGER`/`DATE`/`DATETIME` (`Z`) and `re.fullmatch` pattern checks, fail-fast `EncryptionError` with encrypted date round-trips, `update()`/`bulk_upsert()` validation and uniqueness checks (including `default`/`default_factory`), empty-filter guards on `update()`/`delete()`, `bulk_upsert()` ordering (updates before appends), and numeric header normalization.
- **Security & reliability** — closed `AccessPolicy` and MCP bypasses, removed `logging.basicConfig()` at import time, atomic `0600` token writes, explicit missing `service_account_file` errors, scope verification, pandas `NaN`/nullable dtype handling in `gsab import`, and in-place TUI policy reload.

## [0.10.0] — 2026-07-02

Access control gets a face — a terminal UI over `AccessPolicy`.

### Added
- **Access-control TUI** *(Experimental)* — `gsab tui` (install with `pip install "gsab[tui]"`)
  opens a terminal cockpit over `AccessPolicy`: toggle `read_only` / `allow_share` /
  `confirm_destructive`, pick the default + max share role, manage the allowed-sheets
  allowlist, and **save/load the same JSON profile `gsab mcp --policy` reads**. A **probe**
  panel shows whether any op (read / query / insert / upsert / update / delete / share /
  create_sheet) would be allowed or blocked — running the exact guardrail checks the library
  and MCP server apply — and a **live activity feed** streams the `on_activity` events an op
  emits. The policy on screen is a real `AccessPolicy`, so a `SheetManager(..., policy=...)`
  sharing it streams into the feed too.

### Changed
- **`update()` / `upsert()` now write only the changed cells, not the whole row.** Each
  supplied field becomes a targeted single-cell write, so two clients editing *different fields
  of the same row* at the same time no longer clobber each other — only a true same-*cell* edit
  is last-write-wins (Google Sheets has no conditional write). Omitted fields are left untouched.

### Fixed
- **`AccessPolicy.save()` no longer deep-copies the `on_activity` hook.** It built the profile
  dict via `dataclasses.asdict()`, which deep-copies every field *before* dropping the hook — so
  a bound-method hook (like the TUI's feed) could blow up on save. It now serializes the
  JSON-native fields directly.
- **`AccessPolicy` now canonicalizes share-role aliases at construction** (`editor` → `writer`,
  `viewer` → `reader`, …) instead of storing them verbatim. A saved profile and every consumer
  (the MCP server, the TUI's role selectors) now only ever see `reader`/`commenter`/`writer`.

## [0.9.0] — 2026-06-28

Access control + a security pass — decide exactly what the library (and an AI agent) may do.

### Added
- **`AccessPolicy`** — client-side guardrails you construct in Python and pass to `SheetManager(..., policy=...)`, or save/load as a small JSON profile (`AccessPolicy.save` / `.load`) to share the same config across the library, the MCP server and (soon) the TUI. Controls: `read_only` (block every mutation), `allowed_sheets` (an optional id allowlist on top of the `drive.file` scope floor — a sheet GSAB *created* is always allowed), `allow_share` / `default_share_role` / `max_share_role` (cap how public a `share()` may go), `confirm_destructive` (require `confirm=True` on `delete`), and an `on_activity` hook (one event per op — the feed a UI renders). A guardrail layer for safety, control and visibility — **not** the security boundary (that stays the OAuth scope). New `PolicyError` (exported from `gsab`) is raised when a guardrail blocks an action.
- **MCP access controls** — `gsab mcp --read-only` exposes only the read/query tools; `gsab mcp --policy profile.json` runs the server under an `AccessPolicy` (allowed sheets enforced before any network call, share-role cap, etc.). The `delete` tool is labeled destructive and returns an explicit "permanent, cannot be undone" warning.
- **Security CI** — a `bandit` (SAST) + `pip-audit` (dependency CVEs) GitHub Actions workflow runs on every push / PR.

### Changed
- **`share(role=...)` now accepts `reader` / `commenter` / `writer`** (the Sheets UI term "editor" is an alias for "writer"); the role defaults to the policy's `default_share_role` and is capped by `max_share_role`. (Previously only `reader` / `writer`.)

### Security
- Ran a multi-agent security review of the package (input validation, auth, crypto, deserialization, data exposure) — **no vulnerabilities found**. The one `bandit` flag — the update-check `urlopen` on a fixed HTTPS URL — is a reviewed false positive, annotated `# nosec`.

## [0.8.0] — 2026-06-26

Use your Google Sheet as a database — from Claude.

### Added
- **MCP server** — `gsab mcp` runs a Model Context Protocol server (stdio) so an MCP host (Claude Desktop / Claude Code, or any MCP client) can drive your sheets directly. Tools: `create_sheet`, `columns`, `insert`, `read`, `update`, `delete`, `upsert`, `query`, `share`. Columns are treated as text; a created sheet can declare a `primary_key` to unlock enforced uniqueness + `upsert`. Auth uses your existing GSAB credentials (`gsab auth login` or a service account). Install with `pip install "gsab[mcp]"`; configure your host to run `gsab mcp`.

## [0.7.2] — 2026-06-26

### Fixed
- **0.7.1's CLI crashed on Python 3.9.** The new update-check module used a PEP 604 `str | None` annotation, which 3.9 evaluates at definition time (`TypeError: unsupported operand type(s) for |`). Added `from __future__ import annotations`. (The library API was unaffected; 0.7.1 works on 3.10+. Upgrade if you're on 3.9.)

### Changed
- The publish workflow now **gates on lint + the offline test suite (Python 3.9 and 3.12)** before publishing to PyPI — a build that fails CI can no longer be released.

## [0.7.1] — 2026-06-26

### Added
- **Update notice** — the CLI now tells you when you're behind. It checks PyPI at most once a day (cached in the config dir, non-blocking with a short timeout, and it never breaks a command), then prints a one-line *"a new gsab is available — pip install -U gsab"* to stderr. Opt out with `GSAB_NO_UPDATE_CHECK=1`.
- **`GSAB_NO_KEYRING=1`** — skip the OS keychain and store the token in the 0600 file instead. This fixes **macOS Keychain re-prompting for your password on every command** (the prompt fires when the invoking binary isn't in the keychain item's ACL — common for a CLI). A smoother default for Mac users who hit the prompt loop.

## [0.7.0] — 2026-06-25

Reactive reads — your sheet, live. *(Experimental)*

### Added
- **`SheetManager.watch(*, interval=2.0, filters=None, key=None, emit_initial=True)`** — an async generator that polls the tab, diffs against the last snapshot, and yields `{"added", "updated", "removed"}` change sets (keyed on the primary key). It sees writes from **anyone** — this library, another connection, or a person editing in the Google Sheets UI — so you can drive a live, auto-updating UI. `async for change in db.watch(): ...`
- **Realtime recipe** — `gsab cookbook show realtime_api`: the scaling pattern for many viewers — **one server-side `watch()` poller fans out to N browsers over Server-Sent Events** (don't poll once per viewer), which keeps a sheet well under the rate limit.
- **Side-by-side demo** — `examples/realtime-demo/` (`python server.py`): the real Google Sheet on the left, your `watch()`-driven app on the right, updating live as you edit.

### Notes
- **Experimental — this is polling (~1–2s), not push.** Google Sheets has no change-stream/push (verified: Sheets API has none; Drive `changes.watch` is file-level and batched ~every 3 min), so polling + diff is the portable path. Great for live dashboards, internal tools, small-team collaboration, forms/feeds, config a non-dev edits, and prototypes — **not** for high-frequency writes, strict transactions, sub-second SLAs, huge/hot tables, or many writers to the same rows. A Convex-*feel* for that envelope, not a database replacement.

## [0.6.0] — 2026-06-24

Primary keys and idempotent writes — make a sheet behave like a keyed table.

### Added
- **One-call public sharing**: `await db.share()` makes the spreadsheet readable by anyone with the link and returns its URL; `await db.unshare()` revokes it; `db.csv_url` is the CSV-export URL (publicly fetchable once shared — e.g. `pandas.read_csv(db.csv_url)`). Works on the default non-sensitive `drive.file` scope, because GSAB owns the sheets it creates. (Revocation is immediate at the permission level; Google's public export cache can lag briefly.)
- **`Field(..., primary_key=True)`** — declares a table's key (implies `required` + `unique`; at most one per schema). It's the default key `upsert()` matches on.
- **`upsert(data, *, key=None)`** — insert, or update the row whose key matches; returns `"inserted"` or `"updated"`. Omitted fields keep their current value. Defaults to the schema's primary key; pass `key="field"` to match another column.
- **`bulk_upsert(records, *, key=None)`** — batch insert-or-update in one append + one batched update; last entry wins per key. Returns `{"inserted": n, "updated": m}`.
- **`DuplicateKeyError`** — raised when an `insert`/`bulk_insert` would create a duplicate `unique`/`primary_key` value (existing rows or within the same batch). Exported from `gsab`.
- `gsab cookbook show upsert` recipe; the FastAPI skill gains an idempotent `PUT` and maps `DuplicateKeyError` → HTTP 409.

### Changed
- **`unique=True` is now enforced, not advisory.** Inserting a duplicate value into a `unique`/`primary_key` field raises `DuplicateKeyError` instead of silently creating a second row. The check is a read-check-write (Google Sheets has no conditional write), so two clients inserting the *same new key* concurrently can still both land — `upsert()` closes the single-client idempotency gap; the race window is documented. Schemas with **no** unique field keep the old read-free fast append.

### Fixed
- **Field constraints are now actually enforced on writes.** `min_value` / `max_value`, `min_length` / `max_length` and custom `validation_rules` were silently ignored — `validate()` only checked the field type (plus a stray hardcoded `name == "age"` rule). They are now all enforced on every `insert` / `upsert`, as the docs always claimed, and the `age` special-case is gone (use `min_value=0`).
- **A field with a `default` is now optional.** Previously a `Field` with a `default` but `required=True` (the implicit default) was still rejected when omitted, so the `default` never applied on insert — and the 0.5.0 starter template crashed on its second insert because of it. `validate()` now treats a non-None `default` as satisfying the required check, library-wide. The starter template also demonstrates `upsert()`.
- **`FieldType.JSON` fields now round-trip as objects.** A JSON field is serialized to a JSON string on write and parsed back to the original `dict`/`list` on read; previously it fell through to `str()` and came back as an un-parseable Python-repr string.
- **The legacy `AuthenticationError` now subclasses `AuthError`** (and thus `GSABError`), so `except AuthError` / `except GSABError` catch it like every other GSAB error — it was the one exception escaping the hierarchy.

### Removed
- **The unfinished `gsab.web` FastAPI dashboard** and its `server` extra. It was shipped but undocumented, half-wired, and used the obsolete service-account-path auth model; the maintained way to build a web API on GSAB is the `gsab-fastapi` skill (`gsab skill install`). Also dropped the empty `tui` and `mcp` extras — they pulled dependencies but shipped no implementation; they'll return when those features land.

## [0.5.0] — 2026-06-24

Get productive in a minute, not an afternoon.

### Added
- `gsab doctor [--live]` — check your setup (auth, OAuth client, pandas); with `--live`, a real create → write → read → query → delete round-trip that cleans up after itself.
- `gsab init [PATH] [--fastapi]` — scaffold a runnable starter (`schema.py`, `app.py`, `README.md`); `--fastapi` adds a FastAPI CRUD service (`api.py`). Won't clobber existing files.
- `gsab import <CSV> [--title]` — infer a schema from a CSV and load it into a new sheet (needs the `pandas` extra).
- `gsab cookbook list | show <name> [--out]` — ready-to-run recipes (CSV import, server-side query, charts, encryption).

## [0.4.1] — 2026-06-24

### Fixed
- Attaching to an existing spreadsheet (`db.sheet_id = ...` without `create_sheet`) — and using **multiple independent connections to the same sheet** — now works: `read`, `insert`/`bulk_insert`, `update`, `delete`, `rename_sheet` and `delete_sheet` connect lazily on first use instead of raising `AttributeError: 'NoneType' object has no attribute 'spreadsheets'`.

### Added
- `ROADMAP.md` — direction + per-feature stability (Stable / Beta / Experimental / Planned / Researching), the docs-stability policy, and a verified concurrency/consistency model (parallel writes don't get lost; updates are last-write-wins; no transactions).

## [0.4.0] — 2026-06-24

Get productive faster, and let coding agents use GSAB.

### Added
- **Installable skills**: `gsab skill install` drops GSAB skills into `~/.claude/skills` (or `.claude/skills` with `--project`) so Claude Code and other coding agents know the real GSAB API. `--portable` writes a single `GSAB_LLMS.md` to paste into ChatGPT / Codex / Cursor / any LLM. `gsab skill list` shows what's available. Ships two skills — `gsab` (core usage + API reference + recipes) and `gsab-fastapi` (a working FastAPI-on-GSAB CRUD pattern) — bundled in the wheel.
- `gsab help [command]` — works like `--help` (people expect `gsab help`).

## [0.3.2] — 2026-06-23

### Fixed
- `gsab auth login` crashed on a fresh install with `JSONDecodeError: Unexpected UTF-8 BOM` when the bundled OAuth client carried a byte-order mark. Client secrets are now read as `utf-8-sig` (BOM-tolerant), and an unreadable/invalid client file raises a friendly `AuthError` instead of a traceback. The publish step strips a BOM and the bundled client ships clean.

### Changed
- Richer docstrings across the public API so `help(gsab)`, `help(SheetManager)`, `help(Field)` etc. read like standard-library docs — quickstart, Args / Returns / Raises, and the `GSABError` hierarchy.

## [0.3.1] — 2026-06-23

### Fixed
- Bundled OAuth client was missing from the published wheel, so a fresh `pip install gsab` could not `gsab auth login` without manual Google Cloud setup. Root cause: `build` makes the wheel from the sdist, but the client artifact was declared only for the wheel target, so it was excluded from the sdist and never reached the wheel. It's now shipped in both the sdist and the wheel. (Affected 0.2.0–0.3.0.)

## [0.3.0] — 2026-06-23

Type-correct storage (so server-side queries actually work), an LLM-friendly error layer, and native charts — validated live end-to-end and from a clean external install.

### Added
- LLM-friendly error layer: Google API errors map to clear GSAB exceptions — `NotFoundError`, `PermissionDeniedError`, `ValidationError`, `APIError` (plus existing `AuthError`, `QuotaExceededError`, `ConnectionError`) — with actionable messages for humans and LLM agents. Automatic retry/backoff on `429`/`5xx` and transient network drops/timeouts.
- Native in-sheet charts: `chart()` embeds a Google chart (COLUMN/BAR/LINE/AREA/SCATTER/COMBO/STEPPED_AREA/PIE); Python-side plots via `to_dataframe()`.

### Fixed
- **Server-side `query()` returned nothing for numeric/date filters**: cells were written as strings, so Google saw text. Values are now stored in their native type — numbers as numbers — so gviz `WHERE`/`ORDER BY` work.
- `delete()` now targets each row by its true sheet index, so duplicate rows are deleted correctly (was a fragile value-equality lookup).
- `read()` / `to_dataframe()` no longer leak the internal `_row_index` field.
- A failed/revoked token refresh now raises a friendly `AuthError` ("run `gsab auth login`") instead of a raw `RefreshError`.

### Changed
- `query()` returns columns that map to a schema field in that field's Python type (and decrypted), matching `read()`; aggregates stay gviz-native.
- Strings are stored as inert text under `RAW` input (a leading `=` is never an executable formula).

## [0.2.0] — 2026-06-23

Full rebuild from the 0.1.0 prototype into an installable library + CLI.

### Added
- Friction-free auth: `gsab auth login` (browser, minimal `drive.file` scope); DIY modes (`--full`, `--client-secrets`), gcloud ADC and service-account auto-detection.
- Typer CLI: `gsab auth login/status/logout`, `gsab version`.
- Server-side `query()` via the Google Visualization API; richer `read()` filter operators (`$eq/$ne/$gt/$gte/$lt/$lte/$in/$nin/$contains/$regex`).
- pandas bridge: `to_dataframe()` / `from_dataframe()`; `bulk_insert()` (single append for many rows).
- OS-keychain token storage (keyring), with a 0600-file fallback.

### Changed
- `src/` package layout; single-source `pyproject.toml` (hatchling) with extras `[pandas]`, `[server]`, `[tui]`, `[mcp]`, `[dev]`.
- Connection decoupled from service-account-only credentials.
- Ruff lint + format; exceptions now chain (`raise … from e`).

### Fixed
- Double-encryption of `encrypted=True` fields on insert.

### Removed
- `setup.py`, `pytest.ini`, `requirements.txt` (consolidated into `pyproject.toml`).

## [0.1.0] — 2024-12-06

Initial prototype: OAuth2 auth, schema validation, field-level encryption, async CRUD.
