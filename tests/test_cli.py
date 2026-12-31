import json

import pytest
from typer.testing import CliRunner

import gsab.cli as cli
import gsab.core.sheet_manager as sm_module
from gsab.cli import app
from gsab.exceptions import APIError

runner = CliRunner()


def test_help_and_version_commands():
    result = runner.invoke(app, ["help"])
    assert result.exit_code == 0
    assert "Usage" in result.output
    assert "auth" in result.output and "version" in result.output
    assert runner.invoke(app, ["help", "auth"]).exit_code == 0
    assert "login" in runner.invoke(app, ["help", "auth"]).output
    assert runner.invoke(app, ["help", "nope"]).exit_code == 1
    result = runner.invoke(app, ["version"])
    assert result.exit_code == 0 and "gsab" in result.output


def test_skill_list_and_install_variants(tmp_path, monkeypatch):
    result = runner.invoke(app, ["skill", "list"])
    assert result.exit_code == 0
    assert "gsab" in result.output and "gsab-fastapi" in result.output
    result = runner.invoke(app, ["skill", "install", "--path", str(tmp_path)])
    assert result.exit_code == 0
    for path in (
        tmp_path / "gsab" / "SKILL.md",
        tmp_path / "gsab" / "reference.md",
        tmp_path / "gsab" / "recipes.md",
        tmp_path / "gsab-fastapi" / "SKILL.md",
    ):
        assert path.exists()

    monkeypatch.chdir(tmp_path)
    result = runner.invoke(
        app, ["skill", "install", "--path", str(tmp_path / "skills"), "--portable"]
    )
    assert result.exit_code == 0
    assert "GSAB" in (tmp_path / "GSAB_LLMS.md").read_text(encoding="utf-8")


def test_doctor_offline_and_json_machine_readable(monkeypatch):
    assert runner.invoke(app, ["doctor"]).exit_code == 0
    monkeypatch.setattr(cli, "_status", lambda: status_payload())
    result = runner.invoke(app, ["doctor", "--json"])
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert data["version"]
    assert data["authenticated"] is False
    assert data["checks"]["oauth_client_available"]["ok"] is True
    assert data["live"] is None
    assert "Run `gsab doctor --live`" not in result.output


def status_payload(**overrides):
    payload = {
        "logged_in": False,
        "valid": False,
        "storage": "file",
        "token_cache": "/tmp/token.json",
        "service_account": None,
        "client_secrets": "/tmp/client.json",
        "adc_available": False,
    }
    payload.update(overrides)
    return payload


def test_auth_status_json_is_machine_readable(monkeypatch):
    monkeypatch.setattr(cli, "_status", lambda: status_payload(logged_in=True, valid=True))
    result = runner.invoke(app, ["auth", "status", "--json"])
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert data["logged_in"] is True
    assert data["valid"] is True


class LiveManager:
    instances = []

    def __init__(self, connection, schema):
        self.sheet_id = None
        self.deleted = False
        LiveManager.instances.append(self)

    async def create_sheet(self, title):
        self.sheet_id = "LIVE"
        return self.sheet_id

    async def insert(self, row):
        return None

    async def read(self, filters=None):
        return [{"id": 1}]

    async def query(self, sql):
        return [{"id": 1}]

    async def delete_sheet(self):
        self.deleted = True
        self.sheet_id = None


@pytest.mark.parametrize("kind", ["service_account", "adc_available"])
def test_doctor_live_accepts_service_account_and_adc(monkeypatch, kind):
    LiveManager.instances = []
    monkeypatch.setattr(sm_module, "SheetManager", LiveManager)
    info = status_payload(
        service_account="/tmp/sa.json" if kind == "service_account" else None,
        adc_available=kind == "adc_available",
    )
    monkeypatch.setattr(cli, "_status", lambda: info)
    result = runner.invoke(app, ["doctor", "--live"])
    assert result.exit_code == 0, result.output
    assert "All good" in result.output
    assert LiveManager.instances[0].deleted is True


@pytest.mark.parametrize("flags", [[], ["--json"]])
def test_doctor_live_fails_when_a_step_fails(monkeypatch, flags):
    class EmptyReadManager(LiveManager):
        async def read(self, filters):
            return []

    monkeypatch.setattr(sm_module, "SheetManager", EmptyReadManager)
    monkeypatch.setattr(cli, "_status", lambda: status_payload(adc_available=True))
    result = runner.invoke(app, ["doctor", "--live", *flags])
    assert result.exit_code == 1
    assert "All good" not in result.output


def test_doctor_live_cleanup_is_guarded_when_sheet_creation_fails(monkeypatch):
    class FailingManager:
        def __init__(self, connection, schema):
            self.sheet_id = None

        async def create_sheet(self, title):
            raise APIError("create failed")

        async def delete_sheet(self):
            raise AssertionError("nothing was created, so cleanup must not run")

    monkeypatch.setattr(sm_module, "SheetManager", FailingManager)
    monkeypatch.setattr(cli, "_status", lambda: status_payload(service_account="/tmp/sa.json"))
    result = runner.invoke(app, ["doctor", "--live"])
    assert result.exit_code == 1
    assert "create failed" in result.output


def test_init_scaffolds_without_clobbering_and_fastapi_variant(tmp_path):
    result = runner.invoke(app, ["init", str(tmp_path)])
    assert result.exit_code == 0
    assert (tmp_path / "schema.py").exists()
    assert (tmp_path / "app.py").exists()
    assert not (tmp_path / "api.py").exists()
    (tmp_path / "app.py").write_text("# mine", encoding="utf-8")
    assert runner.invoke(app, ["init", str(tmp_path)]).exit_code == 0
    assert (tmp_path / "app.py").read_text(encoding="utf-8") == "# mine"

    target = tmp_path / "api-project"
    assert runner.invoke(app, ["init", str(target), "--fastapi"]).exit_code == 0
    assert (target / "api.py").exists()


def test_cookbook_list_show_and_path_traversal_rejection(tmp_path):
    result = runner.invoke(app, ["cookbook", "list"])
    assert result.exit_code == 0 and "import_csv" in result.output
    output = tmp_path / "recipe.py"
    assert (
        runner.invoke(app, ["cookbook", "show", "import_csv", "--out", str(output)]).exit_code == 0
    )
    assert output.exists()
    assert runner.invoke(app, ["cookbook", "show", "nope"]).exit_code == 1
    result = runner.invoke(app, ["cookbook", "show", "../encryption"])
    assert result.exit_code == 1 and "No recipe" in result.output


def test_import_csv_converts_nan_and_nullable_pandas_missing_values(tmp_path, monkeypatch):
    pd = pytest.importorskip("pandas")
    frame = pd.DataFrame(
        {
            "plain_float": [1.5, float("nan")],
            "bool_with_blank": [True, float("nan")],
            "nullable_int": pd.Series([1, pd.NA], dtype="Int64"),
            "nullable_float": pd.Series([2.5, pd.NA], dtype="Float64"),
            "nullable_bool": pd.Series([True, pd.NA], dtype="boolean"),
            "nullable_string": pd.Series(["x", pd.NA], dtype="string"),
        }
    )
    monkeypatch.setattr(pd, "read_csv", lambda path: frame)
    captured = {}

    class ImportManager(sm_module.SheetManager):
        async def create_sheet(self, title):
            captured["schema"] = self.schema
            return "IMPORTED"

        async def bulk_insert(self, records):
            captured["rows"] = records
            assert [self.schema.validate(record) for record in records] == [[], []]
            return len(records)

    monkeypatch.setattr(sm_module, "SheetManager", ImportManager)
    csv_path = tmp_path / "input.csv"
    csv_path.write_text("x\n", encoding="utf-8")
    result = runner.invoke(app, ["import", str(csv_path)])
    assert result.exit_code == 0, result.output
    assert captured["rows"][1] == {
        "plain_float": None,
        "bool_with_blank": None,
        "nullable_int": None,
        "nullable_float": None,
        "nullable_bool": None,
        "nullable_string": None,
    }
    inferred = {field.name: field.field_type for field in captured["schema"].fields}
    assert inferred["bool_with_blank"].name == "BOOLEAN"
    assert inferred["nullable_int"].name == "INTEGER"
    assert inferred["nullable_float"].name == "FLOAT"
    assert inferred["nullable_bool"].name == "BOOLEAN"
    assert inferred["nullable_string"].name == "STRING"


def test_mcp_invocation_skips_update_notification(monkeypatch):
    pytest.importorskip("mcp")
    import gsab.mcp.server as mcp_server
    import gsab.utils.update_check as update_check

    calls = []
    monkeypatch.setattr(
        update_check, "notify_if_outdated", lambda stream=None: calls.append("notify")
    )
    monkeypatch.setattr(mcp_server, "main", lambda *args, **kwargs: None)
    assert runner.invoke(app, ["mcp"]).exit_code == 0
    assert calls == []
    assert runner.invoke(app, ["version"]).exit_code == 0
    assert calls == ["notify"]
