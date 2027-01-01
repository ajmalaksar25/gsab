# GSAB — Google Sheets as a Backend

[![PyPI](https://img.shields.io/pypi/v/gsab.svg)](https://pypi.org/project/gsab/)
[![Python](https://img.shields.io/pypi/pyversions/gsab.svg)](https://pypi.org/project/gsab/)
[![License: MIT](https://img.shields.io/badge/license-MIT-1b7a4b.svg)](LICENSE.md)
[![Tests](https://github.com/ajmalaksar25/gsab/actions/workflows/tests.yml/badge.svg)](https://github.com/ajmalaksar25/gsab/actions/workflows/tests.yml)

A database-like interface for Google Sheets — schemas, validation, field encryption, async CRUD, server-side queries, and a friction-free CLI. **Sign in once; no Google Cloud setup required.**

### 🌐 [gsab.ajmalaksar.com](https://gsab.ajmalaksar.com) &nbsp;·&nbsp; 📖 [Docs](https://gsab.ajmalaksar.com/docs) &nbsp;·&nbsp; 🗺️ [Roadmap](https://gsab.ajmalaksar.com/#roadmap)

## Install

```bash
pip install gsab          # core
pip install "gsab[pandas]"  # + DataFrame support
```

## Get started

```bash
gsab auth login           # browser sign-in (drive.file scope) — that's the whole setup
gsab init my-app          # scaffold a runnable starter (add --fastapi for a CRUD API)
gsab doctor --live        # prove it works end to end
```

Then define a schema and read/write your sheet. **Full usage, examples and the API → [the documentation](https://gsab.ajmalaksar.com/docs).** `gsab import data.csv` loads a CSV, and `gsab cookbook list` shows ready recipes.

## Testing your app

`MemoryConnection` keeps sheets in memory, so your tests need no Google account or network. It runs the same validation, filters and type conversion; only `query()` / `select().run()` are not available, because Google runs those.

```python
db = SheetManager(MemoryConnection(), schema)  # instead of SheetConnection()
await db.create_sheet("test")
await db.insert({"id": 1, "plan": "pro"})
assert await db.count({"plan": "pro"}) == 1
```

## Features

- **Friction-free auth** — `gsab auth login` opens a browser and uses the minimal `drive.file` scope. No Cloud project, no JSON keys. DIY modes cover existing sheets, your own OAuth client, gcloud, and service accounts.
- **Schemas, keys & validation** — typed fields, validation rules, and enforced `primary_key` / `unique` columns checked on every write.
- **Field encryption** — flag a field `encrypted=True` and it's sealed before it reaches the sheet.
- **Async CRUD + upsert** — `insert / read / update / delete` (`insert` returns the stored row; `update` and `delete` need a condition, `update_all` / `delete_all` take every row) plus `upsert()` for idempotent insert-or-update on a primary key, with rich filters (`$gt / $in / $contains / $regex / $or` and more). Columns are matched by header name, so people can reorder them in the sheet. An unknown filter field, even inside `$or`, raises `ValidationError` and lists the available fields.
- **Server-side queries** — `query()` runs the Google Visualization query language (filter, sort, aggregate) on Google's side, not in Python. Values come back type-correct.
- **Reactive `watch()`** *(Experimental)* — an async generator that polls + diffs and emits `{added, updated, removed}`, seeing writes from any connection or the Google UI — drive a live, auto-updating UI. Polling (~1–2s), not push; one poller fans out to many viewers (see `examples/realtime-demo/`).
- **pandas bridge** — `to_dataframe()` / `from_dataframe()` and `bulk_insert()` for the whole analytics ecosystem.
- **Native charts** — `chart()` embeds a Google chart in the sheet; or hand `to_dataframe()` to matplotlib/Plotly.
- **One-call public sharing** — `share(role=...)` publishes a created sheet to a public link (`reader`/`commenter`/`writer`, default reader; `csv_url` for embedding); `unshare()` revokes. No extra scope — GSAB owns the sheets it makes.
- **Access control (`AccessPolicy`)** — pass guardrails to `SheetManager`, the MCP server or the TUI (and share them as a JSON profile): read-only mode, an allowed-sheets allowlist, a share-role cap, destructive-op confirmation, and an activity hook. A client-side guardrail for control + visibility — the OAuth scope stays the real boundary.
- **Access-control TUI** *(Experimental)* — `gsab tui` is a terminal cockpit over `AccessPolicy`: edit the guardrails, manage the allowlist, **probe** whether an op would be allowed or blocked (the real check the library and MCP run), and watch a **live activity feed**. Saves/loads the same profile `gsab mcp --policy` reads. `pip install "gsab[tui]"`.
- **Actionable errors** — Google API errors become clear GSAB exceptions with retry/backoff and token refresh — readable by humans and LLM agents.
- **Installable agent skills** — `gsab skill install` drops GSAB skills into `.claude/skills` (or `--portable` for any LLM) so your coding agent knows the real API.
- **MCP server** — `gsab mcp` lets any MCP client (Claude, Codex, Cursor, Zed, …) use your Google Sheet as a database directly: create, insert, read, query, update, delete, upsert, share. A `primary_key` passed to `create_sheet` must be in `columns`. `--read-only` and `--policy` apply access controls. `pip install "gsab[mcp]"`.
- **Secure tokens** — stored in your OS keychain (keyring), with a 0600-file fallback.

## Catch conflicting edits (unreleased)

Pass the values you last read in `expect` to `update()` or `delete()` (also available over MCP). GSAB checks the actual cells, including edits made by hand, in the same read it already makes.

```python
from gsab import ConflictError

try:
    await db.update({"id": 1}, {"qty": 4}, expect={"qty": 5})
except ConflictError as error:
    # If someone changed qty to 7, error.conflicts is [{"id": 1, "qty": 7}].
    current = await db.get(1)
```

If any matching row differs, GSAB writes nothing. Re-read the rows and decide whether to retry. If no rows match, the call returns `0`. Use a nonempty dict of field values. GSAB compares by column type (`"5"` equals `5` for integers), and `None` means an empty cell.

`error.conflicts` contains each differing row's checked values and primary key, or the filter fields if there's no key. It can contain decrypted values, so avoid logging it.

**Sheets has no conditional write.** An edit between the check and the write can still be missed.

## Sheets consistency limits

Parallel appends all land, and cell-targeted updates to different fields of the same row do not clobber each other. But Sheets has no transactions or row locking: `update()` and `delete()` use physical row positions captured during a read, so if another writer inserts rows above or runs a concurrent `delete()` first, the intended row's physical row index shifts. Serialize writers that mutate the same tab, or re-read and retry after structural edits.

## Roadmap

**Shipped (v0.13.0):** `$or` filters · in-memory connection for tests · auth + CLI · schemas, validation & encryption · async CRUD · upsert + enforced primary keys · type-correct server-side query · **reactive `watch()` (Experimental)** · public sharing (reader/commenter/writer) · **MCP server** (`gsab mcp`, with `--read-only` / `--policy`) · **access control (`AccessPolicy`)** · **access-control TUI** (`gsab tui`, Experimental) · pandas bridge + bulk insert · native in-sheet charts · LLM-friendly errors + retry/backoff · installable agent skills · scaffolding & CSV import · keychain storage · security CI (bandit + pip-audit).

**Coming next:** rate-aware batching · improved/pipe-friendly CLI · one-click hosted sign-in.

Full roadmap with per-feature stability (and what's deliberately out of scope) → [ROADMAP.md](ROADMAP.md). Live summary → [gsab.ajmalaksar.com/#roadmap](https://gsab.ajmalaksar.com/#roadmap).

## Releases

Versioned with [SemVer](https://semver.org); see [CHANGELOG.md](CHANGELOG.md). Tagged releases (`vX.Y.Z`) publish to PyPI automatically via GitHub Actions.

## License

MIT — see [LICENSE.md](LICENSE.md). GSAB is an independent project, not affiliated with Google LLC.
