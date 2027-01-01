<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/ajmalaksar25/gsab/master/assets/banner-dark.svg">
  <img src="https://raw.githubusercontent.com/ajmalaksar25/gsab/master/assets/banner-light.svg" alt="A database your whole team can edit." width="100%">
</picture>

# gsab

<!-- mcp-name: io.github.ajmalaksar25/gsab -->

Use Google Sheets as a typed database from Python. Your code reads and writes rows, your team edits the same sheet, and nobody has to build an admin page.

[Website](https://gsab.ajmalaksar.com) | [Docs](https://gsab.ajmalaksar.com/docs) | [Live demo](https://gsab.ajmalaksar.com/demo) | [JavaScript (gsab-js)](https://www.npmjs.com/package/gsab-js)

[![PyPI](https://img.shields.io/pypi/v/gsab.svg)](https://pypi.org/project/gsab/) [![Tests](https://github.com/ajmalaksar25/gsab/actions/workflows/tests.yml/badge.svg)](https://github.com/ajmalaksar25/gsab/actions/workflows/tests.yml) [![License: MIT](https://img.shields.io/badge/license-MIT-1b7a4b.svg)](https://github.com/ajmalaksar25/gsab/blob/master/LICENSE.md)

## Install and sign in

Requires Python 3.10 or newer. `gsab auth login` signs in once with the `drive.file` scope (only sheets GSAB made and sheets you choose), with no Google Cloud project needed. Optional extras: `gsab[pandas]`, `gsab[mcp]`, and `gsab[tui]` ([Install](https://gsab.ajmalaksar.com/docs/install)).

```bash
pip install gsab
gsab auth login
```

| Where your code runs | How it signs in |
| --- | --- |
| Your computer | Run `gsab auth login` once; tokens stay in your OS keychain, or in a private file if there is none ([Authentication](https://gsab.ajmalaksar.com/docs/authentication)) |
| A server or CI | Set `GSAB_SERVICE_ACCOUNT` to a service account key file and share the sheet ([Servers](https://gsab.ajmalaksar.com/docs/servers)) |

## Quickstart

Save this as `tasks.py` and run `python tasks.py` after signing in:

```python
import asyncio
from gsab import Field, FieldType, Schema, SheetConnection, SheetManager

tasks = Schema(
    "tasks",
    [
        Field("id", FieldType.INTEGER, primary_key=True),
        Field("title", FieldType.STRING),
        Field("owner", FieldType.STRING),
        Field("status", FieldType.STRING, default="open"),
    ],
)


async def main():
    db = SheetManager(SheetConnection(), tasks)
    sheet_id = await db.create_sheet("Team Tasks")
    await db.insert({"id": 1, "title": "Export invoices", "owner": "Ada"})
    await db.insert({"id": 2, "title": "Review vendor list", "owner": "Sam", "status": "review"})
    print(await db.read({"status": "open"}))
    await db.update({"id": 1}, {"status": "done"})
    print(f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit")


asyncio.run(main())
```

Open the printed link to see the rows. Use the Share button in Google Sheets to let teammates edit them.

| id | title | owner | status |
| --- | --- | --- | --- |
| 1 | Export invoices | Ada | done |
| 2 | Review vendor list | Sam | review |

## Use a sheet you already have

Pick an existing sheet once in Google's file picker so GSAB can reach it:

```bash
gsab open "https://docs.google.com/spreadsheets/d/..."
```

Then put these lines in the quickstart's `main()`, in place of what is there, with your sheet's link:

```python
db = await SheetManager.from_sheet(SheetConnection(), "https://docs.google.com/spreadsheets/d/...")
rows = await db.read()
```

`from_sheet()` (Beta) opens the tab in the link and reads every value as text (`"1"`, not `1`), with `None` for empty cells. For typed columns, use `SheetManager(SheetConnection(), schema, sheet_id=link)` (Beta), where the tab has the same name as the schema.

`gsab auth login --full` asks for all your spreadsheets and all your Google Drive files, so prefer `gsab open` when you only need some sheets ([Connecting](https://gsab.ajmalaksar.com/docs/connecting)).

## What you can do

- **[Schemas](https://gsab.ajmalaksar.com/docs/schemas)**: Define typed columns, primary keys, and validation, or build from dataclasses and Pydantic (Beta).
- **[CRUD](https://gsab.ajmalaksar.com/docs/crud)**: Insert, read, update, delete, and `upsert()` rows, with `expect` conflict checks (Beta) and Python `join()` (Beta).
- **[Querying](https://gsab.ajmalaksar.com/docs/querying)**: Filter rows locally, build safe queries with `select()` (Beta), or run server-side `query()`.
- **[Encryption](https://gsab.ajmalaksar.com/docs/encryption)**: Encrypt sensitive fields with Fernet before writing, using keys compatible with `gsab-js`.
- **[Realtime](https://gsab.ajmalaksar.com/docs/realtime)**: Poll a tab for live changes from code or Google Sheets with `watch()` (Experimental).
- **[Charts and pandas](https://gsab.ajmalaksar.com/docs/charts)**: Add native Google charts with `chart()` or convert rows using `to_dataframe()`.
- **[Access control](https://gsab.ajmalaksar.com/docs/access-control)**: Guard reads, writes, and sharing with `AccessPolicy` and the `gsab tui` screen (Experimental).
- **[CLI](https://gsab.ajmalaksar.com/docs/cli)**: Import CSVs, scaffold starter or FastAPI projects, and check your setup from the terminal.

## AI agents

Run a local stdio MCP server for Claude Code, Codex, Cursor, Zed, and other MCP clients (`--read-only` or `--policy profile.json` adds `AccessPolicy` guardrails). See [MCP server](https://gsab.ajmalaksar.com/docs/mcp).

```bash
pip install "gsab[mcp]"
```

Then set your MCP client to launch `gsab mcp`.

Install the bundled `gsab` and `gsab-fastapi` skills so coding agents know the real API ([CLI reference](https://gsab.ajmalaksar.com/docs/cli#skills-for-your-coding-agent)).

```bash
gsab skill install
```

## Test without Google

`MemoryConnection` keeps sheets in memory so tests run with no Google account or network, using the same validation, filters, and type conversion. Server-side queries (`query()` and `select().run()`) are unavailable, and charts and sharing are only simulated. See [Testing your app](https://gsab.ajmalaksar.com/docs/crud#testing-your-app-python).

Keep the quickstart's imports and `tasks` schema, and replace everything from `async def main()` on with this:

```python
from gsab import MemoryConnection


async def main():
    db = SheetManager(MemoryConnection(), tasks)
    await db.create_sheet("test")
    await db.insert({"id": 1, "title": "Export invoices", "owner": "Ada"})
    assert await db.count({"status": "open"}) == 1


asyncio.run(main())
```

## When not to use it

- Large data: Google Sheets holds up to 20 million cells or 100 MB per spreadsheet. `read()` pulls the whole tab into Python before filtering.
- Two people changing the same rows: Adding rows at the same time is safe because each insert adds its own rows. Updates and deletes use row positions read earlier, so concurrent deletes or inserts above a row can shift them.
- Transactions: Google Sheets has no transactions, row locking, or atomic conditional writes. Primary key and unique checks are read-check-write, so concurrent inserts of the same new key can race.
- High request rates: Google's default quota is 60 reads and 60 writes a minute per user, and 300 of each for a whole Google Cloud project.
- Server-side joins: `query()` runs against one tab and cannot join tables. Use `join()` on two `read()` results in Python instead.

If you need any of these, use SQLite for a single-server tool or PostgreSQL (such as Supabase or Neon) for multi-writer apps.

## Releases and license

[Changelog](https://github.com/ajmalaksar25/gsab/blob/master/CHANGELOG.md) | [Roadmap](https://github.com/ajmalaksar25/gsab/blob/master/ROADMAP.md) | [Contributing](https://github.com/ajmalaksar25/gsab/blob/master/CONTRIBUTING.md) | [MIT License](https://github.com/ajmalaksar25/gsab/blob/master/LICENSE.md). GSAB is an independent project, not affiliated with Google LLC.
