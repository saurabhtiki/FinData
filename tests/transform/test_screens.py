"""The row picker and odd-values pieces that host apps (FinData) show too."""

from django.template.loader import render_to_string

from findata.core.loading import SheetPreview
from findata.transform.screens import (
    BLANK,
    KEEP_TEXT,
    TRANSFORM_CHOICES,
    ZERO,
    odd_block,
    sheet_blocks,
)

TITLE_REPORT = SheetPreview(
    name="Jan",
    top_rows=[(1, ["Sales report"]), (2, ["Region", "Amount"]), (3, ["North", "10"])],
    bottom_rows=[(9, ["Total", "99"])],
    row_count=9,
    suggested_header=2,
)


def test_a_sheet_starts_on_the_guessed_header_with_nothing_skipped():
    [block] = sheet_blocks([("Sales.xlsx", "Jan", TITLE_REPORT)])
    assert (block["key"], block["header"], block["skip"]) == ("0", 2, 0)
    assert block["hidden_rows"] == 5  # 9 rows, 4 shown
    assert [row["number"] for row in block["bottom_rows"]] == [9]


def test_a_remembered_pick_wins_over_the_guess():
    [block] = sheet_blocks([("Sales.xlsx", "Jan", TITLE_REPORT)], picks={"0": (1, 1)})
    assert (block["header"], block["skip"]) == (1, 1)


def test_zero_is_only_offered_for_number_columns():
    dates = odd_block("odd_day", "Day", "date", [("N/A", 2)], TRANSFORM_CHOICES)
    numbers = odd_block("odd_amount", "Amount", "number", [("N/A", 2)], TRANSFORM_CHOICES)
    assert [choice["value"] for choice in dates["choices"]] == ["blank", "keep"]
    assert [choice["value"] for choice in numbers["choices"]] == ["blank", "zero", "keep"]


def test_the_picked_choice_is_ticked_and_an_unknown_one_falls_back_to_the_first():
    assert odd_block("k", "A", "number", [], (BLANK, ZERO), picked="zero")["picked"] == "zero"
    assert odd_block("k", "A", "date", [], (BLANK, ZERO), picked="zero")["picked"] == "blank"
    assert odd_block("k", "A", "number", [], (KEEP_TEXT,), picked="")["picked"] == "keep"


def test_the_row_picker_uses_the_callers_field_names():
    [block] = sheet_blocks([("Sales.xlsx", "Jan", TITLE_REPORT)], picks={"0": (2, 1)})
    html = render_to_string(
        "transform_data/partials/row_picker.html",
        {"sheet": block, "header_name": "header_0", "skip_name": "bottom_0"},
    )
    assert 'name="header_0"' in html and 'name="bottom_0"' in html
    assert "header: 2, skip: 1" in html
    assert "Sales report" in html and "⋯ 5 more rows ⋯" in html


def test_the_odd_values_show_each_value_with_its_count():
    fix = odd_block(
        "odd_amount",
        "Amount",
        "number",
        [("N/A", 18), ("-", 3)],
        TRANSFORM_CHOICES,
        where="Sales.xlsx",
        picked="zero",
    )
    html = render_to_string("transform_data/partials/odd_values.html", {"fix": fix})
    assert "N/A" in html and "×18" in html and "×3" in html and "in Sales.xlsx" in html
    assert 'value="zero" checked' in html and 'value="blank" checked' not in html
