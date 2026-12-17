import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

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
    hatchling = Path(sys.executable).with_name("hatchling")
    result = subprocess.run(
        [str(hatchling), "build", "-t", "sdist", "-t", "wheel", "-d", str(tmp_path)],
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
