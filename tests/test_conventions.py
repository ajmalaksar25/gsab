"""Project rules that a tool can check. Each failure says what to do."""

import asyncio
import importlib
import inspect
import os
import pkgutil
import re
import subprocess
from pathlib import Path

import pytest

import gsab
from gsab import GSABError

ROOT = Path(__file__).resolve().parents[1]
SOURCES = sorted((ROOT / "src/gsab").rglob("*.py"))


def gsab_classes():
    for info in pkgutil.walk_packages(gsab.__path__, "gsab."):
        try:
            module = importlib.import_module(info.name)
        except ModuleNotFoundError as e:
            if e.name.startswith("gsab"):
                raise
            continue
        for item in vars(module).values():
            if inspect.isclass(item) and item.__module__ == info.name:
                yield item


def public_api():
    """Yield (name, object) for each exported function and class, and each class's methods."""
    for name in gsab.__all__:
        item = getattr(gsab, name)
        yield name, item
        if inspect.isclass(item):
            for attribute, member in vars(item).items():
                member = getattr(member, "__func__", member)
                if not attribute.startswith("_") and (
                    inspect.isfunction(member) or isinstance(member, property)
                ):
                    yield f"{name}.{attribute}", member


def test_every_exception_is_a_gsab_error():
    strays = {
        f"{cls.__module__}.{cls.__name__}"
        for cls in gsab_classes()
        if issubclass(cls, Exception) and not issubclass(cls, GSABError)
    }
    assert not strays, f"Make these subclass GSABError, so one except catches them: {strays}"


def test_public_api_has_docstrings():
    missing = [name for name, item in public_api() if not (item.__doc__ or "").strip()]
    assert not missing, f"Write a docstring (Args / Returns / Raises as needed) for: {missing}"


def test_docstrings_are_plain_text():
    marked = [
        f"{path.relative_to(ROOT)}: {match}"
        for path in SOURCES
        for match in re.findall(r":[a-z]+(?::[a-z]+)?:`[^`]*`", path.read_text(encoding="utf-8"))
    ]
    assert not marked, f"help() shows Sphinx roles as they are; write the plain name: {marked}"


def test_changelog_has_an_entry_for_the_version():
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert f"\n## [{gsab.__version__}] " in changelog, (
        f"Add a '## [{gsab.__version__}] — <date>' entry to CHANGELOG.md; "
        "the GitHub release takes its notes from it."
    )


def test_readme_programs_run(monkeypatch, capsys):
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    blocks = re.findall(r"```python\n(.*?)```", readme, re.S)
    quickstart, offline = (code for code in blocks if "asyncio.run(" in code)
    opened = []

    class Connection(gsab.MemoryConnection):
        def __init__(self):
            super().__init__()
            opened.append(self)

    monkeypatch.setattr(gsab, "SheetConnection", Connection)
    names = {}
    exec(compile(quickstart, "README.md", "exec"), names)
    shown, link = capsys.readouterr().out.splitlines()
    assert shown == "[{'id': 1, 'title': 'Export invoices', 'owner': 'Ada', 'status': 'open'}]"
    sheet = gsab.SheetManager(opened[0], names["tasks"], sheet_id=link)
    rows = [" | ".join(map(str, row.values())) for row in asyncio.run(sheet.read())]
    missing = [row for row in rows if f"| {row} |" not in readme]
    assert rows and not missing, f"The README's table doesn't show what the sheet holds: {rows}"

    exec(compile(offline, "README.md", "exec"), names)


def test_readme_links_are_absolute():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    links = re.findall(r"\]\(([^)\s]+)\)|(?:src|srcset|href)=\"([^\"]+)\"", readme)
    relative = [link for pair in links for link in pair if link and not link.startswith("https://")]
    assert not relative, f"PyPI can't open these README links; use full https:// URLs: {relative}"


@pytest.mark.skipif(os.getenv("GITHUB_REF_TYPE") != "tag", reason="only a tag push can publish")
def test_release_tag_matches_the_version():
    tag = os.environ["GITHUB_REF_NAME"]
    assert tag == f"v{gsab.__version__}", (
        f"Tag {tag} would publish gsab {gsab.__version__}. "
        "Set __version__ in src/gsab/__init__.py, then tag that commit."
    )


def git(*args):
    """Run git without the developer's own global gitignore."""
    command = ["git", "-c", "core.excludesFile=", *args]
    return subprocess.run(command, cwd=ROOT, capture_output=True, text=True)


@pytest.mark.skipif(not (ROOT / ".git").exists(), reason="needs the git checkout")
def test_secret_files_stay_out_of_git(tmp_path):
    names = [
        "client_secret.json",
        "client_secret_123.apps.googleusercontent.com.json",
        "src/gsab/auth/client_secret.json",
        "my-service-account-key.json",
        "token.json",
        "token.pickle",
        ".env",
    ]
    # A bare git dir has no .git/info/exclude, so only the repository's .gitignore counts.
    git("init", "-q", "--bare", "--template=", str(tmp_path))
    check = (f"--git-dir={tmp_path}", "--work-tree=.", "check-ignore", "-q", "--no-index")
    exposed = [name for name in names if git(*check, name).returncode]
    assert not exposed, f"Add a pattern to .gitignore that covers: {exposed}"
    tracked = git("ls-files", "-ci", "--exclude-per-directory=.gitignore")
    assert tracked.returncode == 0, tracked.stderr
    assert not tracked.stdout, (
        f"Untrack with `git rm --cached` (and revoke any secret in): {tracked.stdout.split()}"
    )


def test_claude_md_only_imports():
    lines = (ROOT / "CLAUDE.md").read_text(encoding="utf-8").split("\n")
    rules = [line for line in lines if line.strip() and not line.startswith("@")]
    assert not rules, f"Other agents don't read CLAUDE.md. Move this to AGENTS.md: {rules}"
