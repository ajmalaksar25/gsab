"""GSAB access-control TUI (optional ``tui`` extra)."""

from __future__ import annotations

from typing import Optional


def run(policy_path: Optional[str] = None) -> None:
    """Launch the access-control TUI (needs ``pip install "gsab[tui]"``)."""
    from .app import run as _run

    _run(policy_path)
