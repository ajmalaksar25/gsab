"""GSAB access-control TUI (optional ``tui`` extra)."""

from __future__ import annotations


def run(policy_path: str | None = None) -> None:
    """Launch the access-control TUI (needs ``pip install "gsab[tui]"``)."""
    from .app import run as _run

    _run(policy_path)
