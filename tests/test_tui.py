import pytest

from gsab import AccessPolicy
from gsab.tui.model import OPERATIONS, probe


def test_model_includes_sheet_lifecycle_operations_and_destructive_probe():
    for op in ("chart", "rename_sheet", "unshare", "delete_sheet"):
        assert op in OPERATIONS
    assert probe(AccessPolicy(read_only=True), "chart", "S")[0] is False
    blocked, detail = probe(AccessPolicy(confirm_destructive=True), "delete_sheet", "S")
    assert not blocked and "confirm" in detail
    assert probe(AccessPolicy(confirm_destructive=True), "delete_sheet", "S", confirm=True)[0]


async def test_load_mutates_policy_in_place_and_feed_is_bounded(tmp_path):
    pytest.importorskip("textual")
    from textual.widgets import Input, RichLog

    from gsab.tui.app import PolicyConsole

    path = tmp_path / "policy.json"
    AccessPolicy(read_only=True, allowed_sheets=["ONE"], max_share_role="reader").save(str(path))
    app = PolicyConsole()
    async with app.run_test(size=(160, 60)) as pilot:
        original = app.policy
        app.query_one("#profile_path", Input).value = str(path)
        await pilot.pause()
        await pilot.click("#load")
        await pilot.pause()
        assert app.policy is original
        assert app.policy.read_only is True
        assert app.policy.allowed_sheets == ["ONE"]
        assert app.policy.max_share_role == "reader"
        assert app.policy.on_activity is not None
        assert app.query_one("#feed", RichLog).max_lines == 1000


async def test_share_probe_resolves_default_role_in_activity_event():
    pytest.importorskip("textual")
    from textual.widgets import Select

    from gsab.tui.app import PolicyConsole

    app = PolicyConsole()
    async with app.run_test(size=(160, 60)) as pilot:
        app.policy.default_share_role = "writer"
        events = []
        feed_hook = app.policy.on_activity

        def capture(event):
            events.append(event)
            feed_hook(event)

        app.policy.on_activity = capture
        app.query_one("#op", Select).value = "share"
        await pilot.pause()
        await pilot.click("#check")
        await pilot.pause()
        assert events[-1]["op"] == "share"
        assert events[-1]["role"] == "writer"


def test_probe_matrix_and_event_formatting():
    from gsab.tui.model import event_for, format_event

    policy = AccessPolicy()
    assert all(probe(policy, op, "SHEET")[0] for op in OPERATIONS)
    readonly = AccessPolicy(read_only=True)
    assert probe(readonly, "read", "S")[0] is True
    assert probe(readonly, "query", "S")[0] is True
    for op in ("insert", "update", "upsert", "delete", "share", "create_sheet"):
        allowed, detail = probe(readonly, op, "S")
        assert not allowed and "read-only" in detail

    allowlist = AccessPolicy(allowed_sheets=["OK"])
    assert probe(allowlist, "read", "OK")[0] is True
    assert probe(allowlist, "read", "https://docs.google.com/spreadsheets/d/OK/edit")[0] is True
    assert "not a link" in probe(allowlist, "read", "https://example.com/")[1]
    allowed, detail = probe(allowlist, "read", "NOPE")
    assert not allowed and "allowed_sheets" in detail
    assert probe(allowlist, "create_sheet", "NOPE")[0] is True

    capped = AccessPolicy(max_share_role="reader")
    assert probe(capped, "share", "S", share_role="reader")[0] is True
    allowed, detail = probe(capped, "share", "S", share_role="writer")
    assert not allowed and "max_share_role" in detail
    assert probe(capped, "share", "S", share_role="editor")[0] is False
    allowed, detail = probe(AccessPolicy(allow_share=False), "share", "S")
    assert not allowed and "disabled" in detail

    assert event_for("read", "S", None) == {"op": "read", "sheet_id": "S"}
    assert event_for("share", "S", "writer") == {"op": "share", "sheet_id": "S", "role": "writer"}
    assert event_for("create_sheet", None, None) == {"op": "create_sheet"}
    assert format_event({"op": "create_sheet"}) == "create_sheet"
    assert format_event({"op": "read", "sheet_id": "S", "count": 3}) == (
        "read  (sheet_id=S, count=3)"
    )


async def test_app_probe_edit_persist_and_alias_profile(tmp_path):
    pytest.importorskip("textual")
    from textual.widgets import Button, Input, Select, Switch

    from gsab.tui.app import PolicyConsole

    app = PolicyConsole()
    async with app.run_test(size=(160, 60)) as pilot:
        app.query_one("#read_only", Switch).value = True
        await pilot.pause()
        assert app.policy.read_only is True
        feed_before = len(app.query_one("#feed").lines)
        app.query_one("#op", Select).value = "insert"
        await pilot.pause()
        await pilot.click("#check")
        await pilot.pause()
        assert len(app.query_one("#feed").lines) > feed_before
        app.query_one("#allowlist_enabled", Switch).value = True
        app.query_one("#new_sheet", Input).value = "https://docs.google.com/spreadsheets/d/SHEET1/"
        await pilot.pause()
        await pilot.click("#add_sheet")
        await pilot.pause()
        assert app.policy.allowed_sheets == ["SHEET1"]
        app.query_one("#new_sheet", Input).value = "https://example.com/"
        app.query_one("#add_sheet", Button).press()
        await pilot.pause()
        assert app.policy.allowed_sheets == ["SHEET1"]
        assert app.query_one("#new_sheet", Input).value, "a refused link stays to be corrected"
        path = str(tmp_path / "pol.json")
        app.query_one("#profile_path", Input).value = path
        await pilot.pause()
        await pilot.click("#save")
        await pilot.pause()

    reloaded = AccessPolicy.load(path)
    assert reloaded.read_only is True
    assert reloaded.allowed_sheets == ["SHEET1"]
    assert reloaded.on_activity is None

    alias_path = tmp_path / "aliased.json"
    alias_path.write_text('{"default_share_role": "editor"}', encoding="utf-8")
    aliased = PolicyConsole(str(alias_path))
    async with aliased.run_test(size=(160, 60)) as pilot:
        assert aliased.policy.default_share_role == "writer"
        aliased.query_one("#op", Select).value = "share"
        await pilot.pause()
        await pilot.click("#check")
        await pilot.pause()
        assert aliased.is_running


@pytest.mark.parametrize("typed", ["[/x]", "[red]S", "a[b", "\\[Q1]", "[:rocket:]"])
async def test_brackets_are_shown_as_typed(typed):
    pytest.importorskip("textual")
    from textual.widgets import Button, Input, RichLog, Switch

    from gsab.tui.app import PolicyConsole

    app = PolicyConsole()
    refused_as_a_link = "/" in typed
    added = [] if refused_as_a_link else [typed]

    def shown():
        return {
            "policy": app.policy.allowed_sheets == added,
            "list": [str(one.render()) for one in app.query("#allowlist Label")] == added,
            "feed": any(typed in line.text for line in app.query_one("#feed", RichLog).lines),
            "notice": any(
                f"could not load {typed}" in str(toast.render())
                for toast in app.screen.query("Toast")
            ),
        }

    async with app.run_test(size=(160, 60), notifications=True) as pilot:
        app.query_one("#allowlist_enabled", Switch).value = True
        for button, box in (
            ("#add_sheet", "#new_sheet"),
            ("#check", "#probe_sheet"),
            ("#load", "#profile_path"),
        ):
            app.query_one(box, Input).value = typed
            app.query_one(button, Button).press()
        for _ in range(200):
            if all(shown().values()):
                break
            await pilot.pause(0.05)
        assert all(shown().values()), shown()
