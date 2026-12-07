"""Two screens a host app (e.g. FinData) can show too, so files look the same everywhere.

Row picker: click the row with the column names, skip the last N rows.

    blocks = sheet_blocks([("Sales.xlsx", "Jan", preview)], picks={"0": (4, 1)})
    {% for sheet in blocks %}
      {% include "transform_data/partials/row_picker.html" with header_name="header_"|add:sheet.key skip_name="bottom_"|add:sheet.key %}
    {% endfor %}

Odd values: a mostly-number column with a few "N/A" cells; the user picks what they become.

    fix = odd_block("odd_amount", "Amount", "number", [("N/A", 18)], HOST_CHOICES, where="Sales.xlsx")
    {% include "transform_data/partials/odd_values.html" with fix=fix %}
"""

from findata.core.loading import SheetPreview

KIND_WORDS = {"number": "numbers", "date": "dates", "boolean": "yes / no values"}

# (value, label, tooltip). "zero" is only offered for number columns.
BLANK = (
    "blank",
    "Make them blank",
    "Those cells become empty. Blanks are left out of totals and averages.",
)
ZERO = (
    "zero",
    "Make them 0",
    "Those cells become 0. Note: a 0 counts in averages, a blank does not.",
)
KEEP_TEXT = ("keep", "Keep as text", "Leave every value as it is; the column stays text")
TRANSFORM_CHOICES = (BLANK, ZERO, KEEP_TEXT)


def sheet_blocks(
    sheets: list[tuple[str, str, SheetPreview]], picks: dict[str, tuple[int, int]] | None = None
) -> list[dict]:
    """One block per CSV file or Excel sheet for row_picker.html.

    sheets: (file name, sheet name or "" for a CSV, preview). The block's key is its place in
    the list ("0", "1", ...). picks[key] = (header row, rows to skip) starts the picker there;
    otherwise the guessed header row and no skipped rows.
    """
    picks = picks or {}
    blocks = []
    for number, (file_name, sheet_name, preview) in enumerate(sheets):
        key = str(number)
        shown = preview.top_rows + preview.bottom_rows
        rows = [
            {"index": index, "number": row_no, "cells": cells}
            for index, (row_no, cells) in enumerate(shown)
        ]
        header, skip = picks.get(key) or (preview.suggested_header or 1, 0)
        blocks.append(
            {
                "key": key,
                "file_name": file_name,
                "sheet": sheet_name,
                "top_rows": rows[: len(preview.top_rows)],
                "bottom_rows": rows[len(preview.top_rows) :],
                "shown_count": len(shown),
                "top_count": len(preview.top_rows),
                "hidden_rows": preview.row_count - len(shown),
                "row_count": preview.row_count,
                "width": max((len(cells) for _, cells in shown), default=0),
                "header": header or 1,
                "skip": skip or 0,
            }
        )
    return blocks


def odd_block(
    key: str,
    column: str,
    kind: str,
    bad_values: list[tuple[str, int]],
    choices,
    *,
    where: str = "",
    picked: str = "",
) -> dict:
    """One column for odd_values.html. key = the radio buttons' field name; kind = "number",
    "date" or "boolean"; choices = (value, label, tooltip) tuples; picked = the value ticked
    first (default: the first choice)."""
    offered = [
        {"value": value, "label": label, "tip": tip}
        for value, label, tip in choices
        if value != "zero" or kind == "number"
    ]
    values = [choice["value"] for choice in offered]
    return {
        "key": key,
        "column": column,
        "where": where,
        "kind": kind,
        "kind_words": KIND_WORDS.get(kind, kind),
        "bad_values": bad_values,
        "choices": offered,
        "picked": picked if picked in values else (values[0] if values else ""),
    }
