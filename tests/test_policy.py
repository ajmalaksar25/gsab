import json

import pytest

from gsab import AccessPolicy
from gsab.exceptions import PolicyError, ValidationError


def test_default_policy_is_permissive():
    policy = AccessPolicy()
    policy.ensure_writable("insert")
    policy.ensure_sheet_allowed("ANY")
    assert policy.resolve_share_role(None) == "reader"


def test_guardrails_and_role_resolution():
    with pytest.raises(PolicyError):
        AccessPolicy(read_only=True).ensure_writable("insert")
    policy = AccessPolicy(allowed_sheets=["A", "B"])
    policy.ensure_sheet_allowed("A")
    with pytest.raises(PolicyError):
        policy.ensure_sheet_allowed("C")
    assert AccessPolicy().resolve_share_role("editor") == "writer"
    assert AccessPolicy().resolve_share_role("comment") == "commenter"
    with pytest.raises(ValidationError):
        AccessPolicy().resolve_share_role("owner")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"default_share_role": "owner"},
        {"default_share_role": "writer", "max_share_role": "reader"},
        {"allowed_sheets": "SHEET"},
        {"allowed_sheets": ["OK", 7]},
    ],
)
def test_invalid_constructor_policy_shape_is_rejected(kwargs):
    with pytest.raises(ValidationError):
        AccessPolicy(**kwargs)


def test_share_role_caps_aliases_and_disabled_sharing():
    with pytest.raises(PolicyError):
        AccessPolicy(max_share_role="reader").resolve_share_role("writer")
    with pytest.raises(PolicyError):
        AccessPolicy(allow_share=False).resolve_share_role("reader")
    policy = AccessPolicy(default_share_role="editor", max_share_role="edit")
    assert policy.default_share_role == "writer"
    assert policy.max_share_role == "writer"


def test_confirm_destructive_requires_confirm():
    policy = AccessPolicy(confirm_destructive=True)
    with pytest.raises(PolicyError):
        policy.ensure_destructive_ok("delete", confirm=False)
    policy.ensure_destructive_ok("delete", confirm=True)


def test_activity_hook_fires_and_errors_do_not_propagate():
    events = []
    AccessPolicy(on_activity=events.append).emit({"op": "read"})
    assert events == [{"op": "read"}]

    def boom(event):
        raise RuntimeError("hook failure must not propagate")

    AccessPolicy(on_activity=boom).emit({"op": "read"})


def test_save_load_round_trip_canonicalizes_roles_and_ignores_unknown_keys(tmp_path):
    path = str(tmp_path / "policy.json")
    AccessPolicy(read_only=True, allowed_sheets=["A"], max_share_role="editor").save(path)
    loaded = AccessPolicy.load(path)
    assert loaded.read_only is True
    assert loaded.allowed_sheets == ["A"]
    assert loaded.max_share_role == "writer"
    assert loaded.on_activity is None

    path = tmp_path / "policy.json"
    path.write_text(
        '{"read_only": true, "bogus": 1, "default_share_role": "viewer",'
        '"max_share_role": "comment"}',
        encoding="utf-8",
    )
    loaded = AccessPolicy.load(str(path))
    assert loaded.read_only is True
    assert loaded.default_share_role == "reader"
    assert loaded.max_share_role == "commenter"

    path.write_text('{"allowed_sheets": "SHEET"}', encoding="utf-8")
    with pytest.raises(ValidationError):
        AccessPolicy.load(str(path))


def test_load_rejects_a_profile_that_is_not_an_object(tmp_path):
    path = tmp_path / "policy.json"
    path.write_text("[]", encoding="utf-8")
    with pytest.raises(ValidationError, match="expected a JSON object"):
        AccessPolicy.load(str(path))


@pytest.mark.parametrize("field", ["read_only", "allow_share", "confirm_destructive"])
@pytest.mark.parametrize("value", ["false", "true", None])
def test_load_names_the_switch_that_is_not_true_or_false(tmp_path, field, value):
    path = tmp_path / "policy.json"
    path.write_text(json.dumps({field: value}), encoding="utf-8")
    with pytest.raises(ValidationError, match=f"{field} must be true or false"):
        AccessPolicy.load(str(path))


@pytest.mark.parametrize("field", ["default_share_role", "max_share_role"])
@pytest.mark.parametrize("value", [None, 123, ["reader"]])
def test_load_names_the_role_field_that_is_not_text(tmp_path, field, value):
    path = tmp_path / "policy.json"
    path.write_text(json.dumps({field: value}), encoding="utf-8")
    with pytest.raises(ValidationError, match=field):
        AccessPolicy.load(str(path))


def test_save_does_not_copy_the_activity_hook(tmp_path):
    class Sink:
        def __deepcopy__(self, memo):
            raise RuntimeError("the activity hook must not be deep-copied on save")

        def __call__(self, event):
            pass

    path = str(tmp_path / "policy.json")
    AccessPolicy(read_only=True, allowed_sheets=["A"], on_activity=Sink()).save(path)
    loaded = AccessPolicy.load(path)
    assert loaded.read_only is True and loaded.allowed_sheets == ["A"]
