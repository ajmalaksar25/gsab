"""Google Sheets links, accepted wherever GSAB takes a spreadsheet id."""

from __future__ import annotations

import re

from ..exceptions.custom_exceptions import ValidationError


def parse_sheet_link(value: str) -> tuple[str, int | None]:
    """Split a Google Sheets link or id into the spreadsheet id and the tab's gid, if it has one."""
    value = value.strip()
    if "/" not in value:
        return value, None
    host, path, query, fragment = re.fullmatch(
        r"(?:https?://)?([^/?#]*)([^?#]*)\??([^#]*)#?(.*)", value, re.DOTALL | re.IGNORECASE
    ).groups()
    host = host.lower()
    found = None
    if host == "docs.google.com":
        found = re.search(r"/spreadsheets/(?:.+?/)?d/(?!e/)([\w-]+)", path)
    elif host == "drive.google.com":
        found = re.search(r"/file/(?:.+?/)?d/([\w-]+)", path) or re.search(
            r"(?:^|&)id=([\w-]+)", query
        )
    if not found:
        raise ValidationError(
            f"{value} is not a link to a Google Sheet. Open the sheet and copy the address "
            "from the browser: https://docs.google.com/spreadsheets/d/..."
        )
    gid = re.search(r"(?:^|&)gid=(\d+)", f"{fragment}&{query}")
    return found[1], int(gid[1]) if gid else None


def sheet_url(sheet_id: str, gid: int | None = None) -> str:
    """Link to a spreadsheet, or to one of its tabs."""
    tab = "" if gid is None else f"#gid={gid}"
    return f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit{tab}"
