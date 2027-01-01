"""AccessPolicy — client-side guardrails for what a SheetManager (and the MCP/TUI) may do."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

from ..exceptions.custom_exceptions import PolicyError, ValidationError
from ..utils.links import parse_sheet_link

_ROLE_RANK = {"reader": 0, "commenter": 1, "writer": 2}
_ROLE_ALIASES = {
    "viewer": "reader",
    "view": "reader",
    "comment": "commenter",
    "editor": "writer",
    "edit": "writer",
}


def _norm_role(role: Any, name: str = "share role") -> str:
    """Normalize a share role (aliasing the Sheets UI term 'editor' -> 'writer')."""
    lowered = role.lower() if isinstance(role, str) else None
    normalized = _ROLE_ALIASES.get(lowered, lowered)
    if normalized not in _ROLE_RANK:
        raise ValidationError(
            f"{name} must be one of {', '.join(_ROLE_RANK)} "
            "('editor' is accepted as an alias for 'writer')."
        )
    return normalized


@dataclass
class AccessPolicy:
    """Guardrails for a ``SheetManager`` (and the MCP / TUI surfaces over it)."""

    read_only: bool = False
    allowed_sheets: list[str] | None = None
    allow_share: bool = True
    default_share_role: str = "reader"
    max_share_role: str = "writer"
    confirm_destructive: bool = False
    on_activity: Callable[[dict[str, Any]], None] | None = None

    def __post_init__(self) -> None:
        for name in ("read_only", "allow_share", "confirm_destructive"):
            if getattr(self, name) not in (True, False):
                raise ValidationError(f"{name} must be true or false, not {getattr(self, name)!r}.")
        self.default_share_role = _norm_role(self.default_share_role, "default_share_role")
        self.max_share_role = _norm_role(self.max_share_role, "max_share_role")
        if _ROLE_RANK[self.default_share_role] > _ROLE_RANK[self.max_share_role]:
            raise ValidationError(
                f"default_share_role '{self.default_share_role}' exceeds max_share_role "
                f"'{self.max_share_role}'."
            )
        if self.allowed_sheets is not None and (
            isinstance(self.allowed_sheets, str)
            or not isinstance(self.allowed_sheets, list)
            or not all(isinstance(sheet_id, str) for sheet_id in self.allowed_sheets)
        ):
            raise ValidationError(
                "allowed_sheets must be None or a list of spreadsheet ids or links."
            )
        try:
            self._allowed_ids()
        except ValidationError as e:
            raise ValidationError(f"allowed_sheets: {e}") from e

    def _allowed_ids(self) -> set[str]:
        return {parse_sheet_link(allowed)[0] for allowed in self.allowed_sheets or []}

    def ensure_writable(self, op: str) -> None:
        """Raise ``PolicyError`` if the policy is read-only."""
        if self.read_only:
            raise PolicyError(f"AccessPolicy is read-only — '{op}' is not allowed.")

    def ensure_sheet_allowed(self, sheet_id: str) -> None:
        """Raise ``PolicyError`` if ``sheet_id`` is outside an explicit allowlist."""
        sheet_id, _ = parse_sheet_link(sheet_id)
        if self.allowed_sheets is not None and sheet_id not in self._allowed_ids():
            raise PolicyError(
                f"Sheet {sheet_id} is not in this AccessPolicy's allowed_sheets. "
                "Add it to allowed_sheets to operate on it."
            )

    def ensure_destructive_ok(self, op: str, confirm: bool) -> None:
        """Raise ``PolicyError`` if a destructive op needs confirmation and didn't get it."""
        if self.confirm_destructive and not confirm:
            raise PolicyError(
                f"'{op}' is destructive and this AccessPolicy requires confirmation — "
                "pass confirm=True (or confirm in the TUI / MCP) to proceed."
            )

    def resolve_share_role(self, role: str | None) -> str:
        """Apply the default, normalize aliases, and cap at ``max_share_role``."""
        if not self.allow_share:
            raise PolicyError("Sharing is disabled by this AccessPolicy (allow_share=False).")
        chosen = _norm_role(role) if role else _norm_role(self.default_share_role)
        cap = _norm_role(self.max_share_role)
        if _ROLE_RANK[chosen] > _ROLE_RANK[cap]:
            raise PolicyError(
                f"share role '{chosen}' exceeds this AccessPolicy's max_share_role '{cap}'."
            )
        return chosen

    def emit(self, event: dict[str, Any]) -> None:
        """Fire the ``on_activity`` hook for visibility; swallow any error it raises."""
        if self.on_activity:
            with contextlib.suppress(Exception):
                self.on_activity(event)

    def save(self, path: str) -> None:
        """Write the policy to a JSON profile (the ``on_activity`` hook is not stored)."""
        data = {f.name: getattr(self, f.name) for f in fields(self) if f.name != "on_activity"}
        Path(path).write_text(json.dumps(data, indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: str) -> AccessPolicy:
        """Read a policy from a JSON profile, ignoring unknown / non-serializable keys."""
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValidationError(
                f"{path} is not an AccessPolicy profile (expected a JSON object)."
            )
        known = {f.name for f in fields(cls)} - {"on_activity"}
        return cls(**{k: v for k, v in raw.items() if k in known})
