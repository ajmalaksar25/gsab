# GSAB roadmap

**Vision:** a Supabase-lite you run on your **own Google account** — a typed table store
(schemas, validation, CRUD, server-side queries, charts) on top of Google Sheets, for
small apps and prototypes that shouldn't have to pay for or operate a database. You bring
a Google account; GSAB gives it a database-like API.

This file is the source of truth for what's shipped, what's coming, and how stable each
piece is. The public summary lives at https://gsab.ajmalaksar.com/#roadmap.

The JavaScript client is available on npm as [gsab-js](https://www.npmjs.com/package/gsab-js). Hosted sign-in is planned.

## Stability levels

| Level | Meaning |
|---|---|
| **Stable** | Production-ready; documented; semver-protected. |
| **Beta** | Works and documented, API may still change before it's Stable. |
| **Experimental** | Shipped early so you can try it; rough edges; **may change or be removed**; rolled out gradually. Clearly flagged in the docs. |
| **Planned** | Decided, not built yet. |
| **Researching** | We want it; feasibility/design is open (often constrained by what Google Sheets allows). |
| **Out of scope** | Won't fit Sheets well — documented with the reason and a workaround. |

### Docs policy

- A feature is documented on the site/docs when it reaches **Stable**.
- If something **Beta/Experimental is already shipped**, it IS mentioned — clearly labeled
  (Beta/Experimental), with a note that the API may change and whether it's rolling out
  gradually. We never ship a capability silently.
- Each release keeps README ↔ site `/#roadmap` ↔ docs/`llms` in sync (see `AGENTS.md`).

## Available in source — unreleased

- **Optimistic concurrency** — `update()` and `delete()` accept `expect` in Python and over MCP.
  GSAB compares the named cells during its usual read, including edits made by hand.
  If any match differs, `ConflictError` stops the whole write. Sheets has no conditional
  write, so a change between the check and the write can still be missed.

## Available now — Stable

- **Auth**: friction-free `gsab auth login` (minimal `drive.file` scope, no Cloud project);
  service-account + gcloud for servers. Tokens auto-refresh; a failed/revoked refresh →
  `AuthError`.
- **Schema as an ORM-lite**: `Schema` + `Field`/`FieldType`, `create_sheet()` = define and
  create a "table". Validation on every write: `required`, types, `min/max`, `min_length/
  max_length`, **regex `pattern`**, custom `validation_rules`.
- **Async CRUD** + rich `read()` filters (`$eq $ne $gt $gte $lt $lte $in $nin $contains
  $regex`), `bulk_insert`, type-correct **server-side `query()`** (Google Visualization).
- **Enforced keys + `upsert()`**: a `primary_key`/`unique` field is checked on write — a
  duplicate `insert` raises `DuplicateKeyError`; `upsert()`/`bulk_upsert()` do idempotent
  insert-or-update keyed on the PK. It's a read-check-write (Sheets has no conditional
  write), so concurrent inserts of the same *new* key can still race — documented, not hidden.
- **Charts** (native in-sheet `chart()`), **pandas bridge** (`to_dataframe`/`from_dataframe`).
- **Public sharing**: `share(role=...)` makes a created sheet accessible to anyone with the link
  (`reader`/`commenter`/`writer`, returns the URL), `unshare()` revokes, `csv_url` is the export
  URL. Stays on the non-sensitive `drive.file` scope — GSAB owns the sheets it creates. Only
  sheets GSAB created, not a user's pre-existing ones.
- **Field encryption** (Fernet).
- **Access control (`AccessPolicy`)** — guardrails you pass to `SheetManager` / the MCP server and
  share as a JSON profile: read-only mode, an optional allowed-sheets allowlist (on top of the
  `drive.file` scope floor), a share-role default + cap (`reader`/`commenter`/`writer`),
  destructive-op confirmation, and an `on_activity` hook. A client-side guardrail for control +
  visibility — **not** the security boundary (the OAuth scope is). Plus a `bandit` + `pip-audit`
  security CI and a multi-agent security review (no findings).
- **LLM-friendly errors** + retry/backoff; **installable skills** (`gsab skill install`).
- **MCP server** (`gsab mcp`, `pip install "gsab[mcp]"`) — drive a sheet as a database from
  Claude or any MCP host: create / insert / read / update / delete / upsert / query / share.
  `--read-only` exposes only the read tools; `--policy profile.json` runs it under an `AccessPolicy`.
- **Get-productive-fast CLI**: `gsab doctor [--live]` (verify auth + a live round-trip),
  `gsab init [--fastapi]` (scaffold a runnable project / FastAPI CRUD service),
  `gsab import <csv>` (infer a schema + load a CSV), `gsab cookbook list|show` (ready recipes).
- **Multiple independent connections to the same sheet** — verified: separate
  `SheetConnection`s on one sheet read each other's writes.

### Concurrency & consistency model (Stable knowledge — verified on real sheets)

- **Parallel writes don't get lost**: N concurrent inserts from N separate connections all
  land (Google inserts appends atomically).
- **Updates are cell-targeted, then last-write-wins**: `update()`/`upsert()` write only the
  fields you changed (one cell each), so two clients editing **different fields of the same row**
  both land. Only a true **same-cell** edit is last-write-wins — there are **no transactions and
  no locking** (Sheets has none).
- **Keys are enforced best-effort**: `primary_key`/`unique` are checked with a read before
  the write, so duplicates from a single client are rejected — but two clients inserting the
  same new key concurrently can both succeed (no conditional write). `upsert()` closes the
  single-client idempotency gap; for strict cross-client uniqueness, serialize the writes.
- **Columns are matched by header, live**: every write reads row 1 first and puts each value
  under its own header, so columns can be reordered or added in Google Sheets. (A column moved
  between that read and the write is the same race as a moved row, below.)
- **Physical row indices can move under a writer**: `update()` and `delete()` capture the
  row positions they read, then write those positions. If another client inserts rows above
  or runs a concurrent `delete()` before the write lands, the target's physical row index
  shifts and the write can hit the row now at that position. Serialize writers that mutate
  the same tab, or re-read and retry after a conflicting structural edit.
- **Reads are eventually consistent**; rate limits apply (≈300 reads/min, 60 writes/min per
  project by default).
- Guidance: treat GSAB as an append-friendly, last-write-wins store. For write-heavy or
  strongly-consistent needs, put a queue in front or use a real database.

## Beta / Planned

- **Multi-tab management** *(Beta)* — attach with `SheetManager(..., sheet_id=...)`, infer a
  schema with `SheetManager.from_sheet()`, add missing tabs with `create_tab()` /
  `ensure_tab()`, and export the exact tab with `get_csv_url()` (`gid=...`). Async context
  management connects on entry and closes cached transport resources on exit.
- **Typed schema builders** *(Beta)* — `Schema.from_dataclass()` and
  `Schema.from_pydantic()` map typed models (including defaults, `Optional`, uniqueness,
  encryption and common Pydantic constraints) without making pydantic a dependency.
- **Ergonomic reads + a safe parameterized query builder** *(Beta)* — `read()` gains
  `limit`/`offset`/`sort`/`fields`; `get()`, `find_one()` and `count()` cover common lookups;
  `select()` builds injection-safe gviz queries with quoted literals.
- **Pipe-friendly CLI** *(Beta)* — `gsab auth status --json` and `gsab doctor --json` emit
  machine-readable JSON for `jq` and scripts. Broader JSON input/stdin import remains planned.
- **PEP 561 typing** *(Beta)* — the wheel ships `py.typed` and the new public APIs carry
  inline annotations for type checkers.
- **Rate-aware batching / pooling** — saturate the ~300 req/min budget safely (shared auth +
  reusable clients + a batching layer), not persistent DB connections. *(Planned)*

## Experimental (shipped early, flagged in docs)

- **Access-control TUI** *(Experimental, 0.10.0)* — `gsab tui` (extra: `pip install "gsab[tui]"`)
  is a terminal cockpit over `AccessPolicy`: edit the guardrails, manage the allowed-sheets
  allowlist, **probe** whether an op would be allowed or blocked (the real check the library and
  MCP server run), and watch a **live `on_activity` feed**. It save/loads the same JSON profile
  `gsab mcp --policy` reads — one profile, three surfaces (library, MCP, TUI). Built on Textual;
  the UI may still change.
- **Reactive `watch()`** *(Experimental, 0.7.0)* — Google Sheets has **no change-stream/push**
  for cell edits (verified: Sheets API has none; Drive `changes.watch` is file-level and
  batched ~every 3 min). So GSAB does the only portable thing: `watch()` **polls + diffs +
  emits change events** (`{added, updated, removed}`), detecting writes from anyone — this
  library, another connection, or a person editing in the Google UI. It's **polling (~1–2s),
  not push** — labeled as such. The realtime recipe (`gsab cookbook show realtime_api`) shows
  the scaling pattern: **one server-side `watch()` poller → fan out to N viewers over SSE**
  (don't poll once per viewer), which keeps a sheet well under the rate limit.
  - **Use-case envelope (no compromise inside it):** great for live dashboards, internal
    tools, small-team collaborative apps, forms/submission feeds, config/content a non-dev
    edits in the Sheet, prototypes — read-heavy, human-speed writes. **Not** for high-frequency
    writes (chat, games, ticks), strict transactions, sub-second SLAs, >~10M cells, or many
    writers to the same rows. GSAB gives a Convex-*feel* for that envelope, not a DB replacement.
- **Form → sheet sync** — a custom app form calls `insert()` on submit (works today); Google
  Forms already write to a linked sheet which GSAB reads. A turnkey "form table stays in
  sync" helper builds on the reactive layer. *(Planned/Experimental)*

## Researching / later

- **Relations / joins** — Sheets has no foreign keys or joins; a client-side join helper
  across sheets is feasible (read + join in Python), not DB-enforced. *(Researching)*
- **Connection pooling semantics** — for Sheets this means rate-limited concurrency + shared
  auth across reusable clients, plus a batching layer; not persistent DB connections.
  *(Researching)*

## Out of scope (and why)

- **ACID transactions / multi-row atomicity** — Sheets offers none; only per-`batchUpdate`
  atomicity. Use a real DB if you need this.
- **SQL joins / foreign-key constraints**, **row-level security**, **true realtime push** —
  not available from the Sheets API. We approximate where we can (joins in Python, polling)
  and say so.
- **Very large / high-QPS workloads** — Sheets caps (~10M cells/sheet) and per-minute rate
  limits make GSAB a fit for small-to-medium apps and prototypes, not high-scale OLTP.

## Coming from Supabase?

You can rebuild a meaningful slice on your own Google account, at $0: typed tables + schema
validation, CRUD, server-side queries, charts, and auth — without realtime push, SQL joins,
RLS, or transactions. Realtime is approximated by polling; relations are app-side. For a
small client who doesn't want to pay for or run a database, that trade is often worth it.
