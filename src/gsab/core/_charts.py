"""Internal Google Sheets chart-spec helpers."""

from collections.abc import Mapping
from typing import Any

from ..exceptions.custom_exceptions import ValidationError
from .schema import Field

_BASIC_CHARTS = frozenset({"COLUMN", "BAR", "LINE", "AREA", "SCATTER", "COMBO", "STEPPED_AREA"})
_CHART_TYPES = _BASIC_CHARTS | {"PIE"}


def validate_chart_args(
    kind: str, x: str, y: str | list[str], field_map: Mapping[str, Field]
) -> tuple[str, list[str]]:
    kind = kind.upper()
    if kind not in _CHART_TYPES:
        raise ValidationError(
            f"Unknown chart kind '{kind}'. Use one of: {', '.join(sorted(_CHART_TYPES))}."
        )
    y_fields = [y] if isinstance(y, str) else list(y)
    if not y_fields:
        raise ValidationError("chart() needs at least one y field to plot.")
    if kind == "PIE" and len(y_fields) > 1:
        raise ValidationError("A PIE chart plots exactly one y field.")
    for name in [x, *y_fields]:
        if name not in field_map:
            raise ValidationError(f"Unknown field '{name}'. Fields: {', '.join(field_map)}.")
        if field_map[name].encrypted:
            raise ValidationError(f"Google cannot chart encrypted field '{name}'.")
    return kind, y_fields


def source_range(sheet_id: int, rows: int, col: int) -> dict[str, Any]:
    return {
        "sources": [
            {
                "sheetId": sheet_id,
                "startRowIndex": 0,
                "endRowIndex": rows,
                "startColumnIndex": col,
                "endColumnIndex": col + 1,
            }
        ]
    }


def chart_spec(
    kind: str,
    title: str,
    schema_name: str,
    sheet_id: int,
    rows: int,
    x_index: int,
    y_indices: list[int],
) -> dict[str, Any]:
    spec_title = title or schema_name
    if kind == "PIE":
        return {
            "title": spec_title,
            "pieChart": {
                "legendPosition": "RIGHT_LEGEND",
                "domain": {"sourceRange": source_range(sheet_id, rows, x_index)},
                "series": {"sourceRange": source_range(sheet_id, rows, y_indices[0])},
            },
        }
    return {
        "title": spec_title,
        "basicChart": {
            "chartType": kind,
            "legendPosition": "BOTTOM_LEGEND",
            "headerCount": 1,
            "domains": [{"domain": {"sourceRange": source_range(sheet_id, rows, x_index)}}],
            "series": [
                {
                    "series": {"sourceRange": source_range(sheet_id, rows, index)},
                    "targetAxis": "BOTTOM_AXIS" if kind == "BAR" else "LEFT_AXIS",
                    **({"type": "LINE" if position else "COLUMN"} if kind == "COMBO" else {}),
                }
                for position, index in enumerate(y_indices)
            ],
        },
    }


def add_chart_request(spec: dict[str, Any], sheet_id: int, anchor_col: int) -> dict[str, Any]:
    return {
        "addChart": {
            "chart": {
                "spec": spec,
                "position": {
                    "overlayPosition": {
                        "anchorCell": {
                            "sheetId": sheet_id,
                            "rowIndex": 0,
                            "columnIndex": anchor_col,
                        }
                    }
                },
            }
        }
    }
