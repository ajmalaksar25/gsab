<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/ajmalaksar25/gsab/master/assets/banner-dark.svg">
  <img src="https://raw.githubusercontent.com/ajmalaksar25/gsab/master/assets/banner-light.svg" alt="A free database you can edit." width="100%">
</picture>

# gsab

<!-- mcp-name: io.github.ajmalaksar25/gsab -->

Use Google Sheets as a typed database from Python. Your code reads and writes rows, your team edits the same sheet, and nobody has to build an admin page.

[Website](https://gsab.ajmalaksar.com) | [Docs](https://gsab.ajmalaksar.com/docs) | [Live demo](https://gsab.ajmalaksar.com/demo) | [JavaScript (gsab-js)](https://www.npmjs.com/package/gsab-js)

[![PyPI](https://img.shields.io/pypi/v/gsab.svg)](https://pypi.org/project/gsab/) [![Tests](https://github.com/ajmalaksar25/gsab/actions/workflows/tests.yml/badge.svg)](https://github.com/ajmalaksar25/gsab/actions/workflows/tests.yml) [![License: MIT](https://img.shields.io/badge/license-MIT-1b7a4b.svg)](https://github.com/ajmalaksar25/gsab/blob/master/LICENSE.md)

## Install

```bash
pip install gsab
gsab auth login
```

Needs Python 3.10 or newer. You sign in once in the browser, with no Google Cloud project. GSAB reaches only the sheets it makes and the ones you choose.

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

## Next steps

- [Open a sheet you already have](https://gsab.ajmalaksar.com/docs/connecting#use-an-existing-spreadsheet)
- [Run on a server or in CI](https://gsab.ajmalaksar.com/docs/servers)
- [Test without Google](https://gsab.ajmalaksar.com/docs/introduction#try-it-without-google)
- [Filter, sort and count](https://gsab.ajmalaksar.com/docs/querying)
- [Catch two people editing the same row](https://gsab.ajmalaksar.com/docs/crud#catch-conflicting-edits)
- [Hide sensitive columns](https://gsab.ajmalaksar.com/docs/encryption)

[All the docs](https://gsab.ajmalaksar.com/docs) also cover charts, pandas, live changes, access control and the command line.

## For AI agents

- **Writing code with GSAB:** run `gsab skill install`, or read [llms.txt](https://gsab.ajmalaksar.com/llms.txt). Every docs page is also Markdown, such as [crud.md](https://gsab.ajmalaksar.com/docs/crud.md).
- **Working in your sheets:** run `pip install "gsab[mcp]"`, then point Claude Code, Codex, Cursor or another MCP client at `gsab mcp` ([setup](https://gsab.ajmalaksar.com/docs/mcp)). [Glama](https://glama.ai/mcp/servers/ajmalaksar25/gsab) lists every tool.

## When not to use it

Choose SQLite or PostgreSQL if you need transactions, more than about one request a second, or many programs changing the same rows. [See the limits](https://gsab.ajmalaksar.com/docs/introduction#when-not-to-use-it).

---

[Changelog](https://github.com/ajmalaksar25/gsab/blob/master/CHANGELOG.md) | [Roadmap](https://github.com/ajmalaksar25/gsab/blob/master/ROADMAP.md) | [Contributing](https://github.com/ajmalaksar25/gsab/blob/master/CONTRIBUTING.md) | [MIT License](https://github.com/ajmalaksar25/gsab/blob/master/LICENSE.md). GSAB is an independent project, not affiliated with Google LLC.
