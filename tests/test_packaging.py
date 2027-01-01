import json
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

from gsab import __version__

ROOT = Path(__file__).resolve().parents[1]


def test_importing_sheet_manager_does_not_configure_root_logging():
    code = (
        "import logging; import gsab.core.sheet_manager; print(len(logging.getLogger().handlers))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "0"


def test_build_artifacts_include_py_typed_and_exclude_demo_videos(tmp_path):
    pytest.importorskip("hatchling")
    result = subprocess.run(
        [sys.executable, "-m", "hatchling", "build"]
        + ["-t", "sdist", "-t", "wheel", "-d", str(tmp_path)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    wheels = list(tmp_path.glob("*.whl"))
    sdists = list(tmp_path.glob("*.tar.gz"))
    assert len(wheels) == 1
    assert len(sdists) == 1
    with zipfile.ZipFile(wheels[0]) as wheel:
        assert "gsab/py.typed" in wheel.namelist()
    with tarfile.open(sdists[0]) as sdist:
        assert not any("examples/realtime-demo/video/" in name for name in sdist.getnames())


def test_bundled_oauth_client_reaches_the_sdist_and_the_wheel_built_from_it(tmp_path):
    pytest.importorskip("hatchling")
    project = tmp_path / "project"
    shutil.copytree(ROOT / "src", project / "src", ignore=shutil.ignore_patterns("__pycache__"))
    for name in (".gitignore", "pyproject.toml", "README.md", "LICENSE.md"):
        shutil.copy(ROOT / name, project)
    (project / "src/gsab/auth/client_secret.json").write_text("{}", encoding="utf-8")

    def build(target, source):
        command = [sys.executable, "-m", "hatchling", "build", "-t", target, "-d", str(tmp_path)]
        subprocess.run(command, cwd=source, capture_output=True, check=True)

    advice = "list client_secret.json in [tool.hatch.build].artifacts, not under one target"
    build("sdist", project)
    with tarfile.open(next(tmp_path.glob("*.tar.gz"))) as sdist:
        names = sdist.getnames()
        assert any(name.endswith("/gsab/auth/client_secret.json") for name in names), advice
        sdist.extractall(tmp_path / "sdist", filter="data")
    build("wheel", next((tmp_path / "sdist").iterdir()))
    with zipfile.ZipFile(next(tmp_path.glob("*.whl"))) as wheel:
        assert "gsab/auth/client_secret.json" in wheel.namelist(), advice


def test_dependency_and_ci_release_guardrails():
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert '"requests>=2.25.0"' in pyproject
    assert "python-dotenv" not in pyproject
    assert not (ROOT / "requirements.txt").exists()

    tests_yml = (ROOT / ".github/workflows/tests.yml").read_text(encoding="utf-8")
    publish_yml = (ROOT / ".github/workflows/publish.yml").read_text(encoding="utf-8")
    for workflow in (tests_yml, publish_yml):
        assert "pytest -q" in workflow
        assert 'python-version: "3.10"' in workflow
        assert 'python-version: "3.12"' in workflow
        assert 'extras: "dev,mcp,tui,pandas"' in workflow
    assert "GSAB_OAUTH_CLIENT: ${{ secrets.GSAB_OAUTH_CLIENT }}" in publish_yml
    assert "'${{ secrets.GSAB_OAUTH_CLIENT }}'" not in publish_yml


def test_mcp_registry_entry_matches_the_release():
    server = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
    assert server["version"] == server["packages"][0]["version"] == __version__
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert f"<!-- mcp-name: {server['name']} -->" in readme
