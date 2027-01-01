# GSAB — agent & contributor guide

GSAB ("Google Sheets as a Backend") is a Python library + CLI that treats a Google
Spreadsheet like a database. It ships to PyPI as `gsab`. The marketing site + docs live in
the separate **gsab-frontend** repo (deploys to gsab.ajmalaksar.com).

Shared rules go here, for every tool. Machine-local notes go in `CLAUDE.LOCAL.md`
(untracked, see `.git/info/exclude`). CI enforces the rest, and a failing check says what
to do: `.github/workflows/tests.yml`, `tests/test_conventions.py`, `tests/test_packaging.py`.

## Code
- Terse, simple, plug-and-play code, readable by humans and agents. No redundant
  abstraction, no re-wrapping a function for no benefit. Match the surrounding style.
- Public docstrings read like the standard library in `help()`: Args / Returns / Raises.
- Error messages are actionable for end users **and** LLM agents (GSAB is driven via MCP).
  Google errors become GSAB errors in `src/gsab/utils/errors.py`.

## Verifying a change
- Tests are offline: fake the Google client (`tests/conftest.py`, `MemoryConnection`).
- Go beyond the happy path: error paths, network failure, token renewal.
- Prove correctness against independently computed expectations. Never bend a test to
  whatever the code returns.
- Before a release, install the built package into a fresh environment and run the real flow
  (e.g. `gsab auth login`). Three onboarding bugs in a row surfaced only this way. Confirm the
  bundled client actually *parses* through the login path, not just that the file exists.

## Release (SemVer)
1. Bump `__version__` in `src/gsab/__init__.py` and both versions in `server.json`, and add a matching `## [X.Y.Z] — YYYY-MM-DD`
   entry to `CHANGELOG.md`. The GitHub release takes its notes from it.
2. Read the README as a newcomer: does it name what this release adds or changes, and does it
   still look right on GitHub and PyPI, light and dark, on a phone? PyPI shows a new README only
   after a release. Keep it short: details go in the docs, and the README links to them.
   Do the same for gsab-js and npm when you release that.
3. Keep these in sync: the site `/#roadmap`, and the docs/`llms` files
   (in gsab-frontend — run `npm run docs` there after editing `content/docs/*.md`).
4. `git tag vX.Y.Z && git push origin vX.Y.Z`. `publish.yml` publishes to PyPI from the tag.
   No token, no manual upload.

## Roadmap & docs
- `ROADMAP.md` is the source of truth for direction and per-feature stability. The site
  `/#roadmap` is the public summary.
- Document a feature on the site/docs when it's **Stable**. If something Beta/Experimental is
  already shipped, still mention it, clearly labeled, noting the API may change and whether
  it's rolling out gradually. Never ship a capability silently.
- Be honest about Google Sheets' limits (no transactions, no SQL joins/FK, no realtime push,
  rate limits): document the constraint and the workaround rather than implying parity with
  Postgres/Supabase.

## Secrets
- Never commit secrets: OAuth client files, service-account keys, tokens. The bundled public
  client is non-confidential, but only `publish.yml` adds it, from the `GSAB_OAUTH_CLIENT`
  secret.
