"""Phase 2: preview, header_row / skip_bottom, BLANK_WORDS, and fixing mixed columns."""

import datetime
import re

import pytest

from findata.core.fixes import FixRejected, bad_values, convert_column
from findata.core.loading import UploadRejected, load_file, preview_file
from tests.core.conftest import core_settings, csv_bytes, excel_bytes

LEDGER_ROWS = [
    ["ABC Ltd – Ledger Report"],
    ["Period: Apr–Mar 2026"],
    [],
    ["Date", "Account", "Amount"],
    ["01-04-2026", "Cash", "500"],
    ["02-04-2026", "Bank", "700"],
    ["Total", None, "1200"],
]


def ledger_csv() -> bytes:
    return csv_bytes(*(",".join(cell or "" for cell in row) for row in LEDGER_ROWS))


def ledger_xlsx(**extra_sheets) -> bytes:
    return excel_bytes({"Data": LEDGER_ROWS, **extra_sheets})


def kinds(dataset) -> dict:
    return {column.name: column.kind for column in dataset.columns}


def rows(workspace, dataset):
    return workspace.connection.execute(f"SELECT * FROM {dataset.table_name}").fetchall()


def column(dataset, name):
    return next(column for column in dataset.columns if column.name == name)


# ---------- preview ----------


def test_preview_excel_shows_rows_with_numbers_and_suggests_header(workspace):
    [preview] = preview_file(workspace, "ledger.xlsx", ledger_xlsx())
    assert preview.name == "Data"
    assert [row_no for row_no, _ in preview.top_rows] == [1, 2, 4, 5, 6, 7]  # row 3 is blank
    assert preview.top_rows[2] == (4, ["Date", "Account", "Amount"])
    assert preview.bottom_rows == []  # everything fits in the top rows
    assert preview.row_count == 6
    assert preview.suggested_header == 4
    assert workspace.datasets == {}  # nothing kept


def test_preview_csv_and_bottom_rows(workspace):
    lines = ["Title", "N,Sq"] + [f"{number},{number * number}" for number in range(1, 31)]
    [preview] = preview_file(workspace, "sq.csv", csv_bytes(*lines), top=5, bottom=2)
    assert [row_no for row_no, _ in preview.top_rows] == [1, 2, 3, 4, 5]
    assert preview.bottom_rows == [(31, ["29", "841"]), (32, ["30", "900"])]
    assert preview.suggested_header == 2


def test_suggested_header_passes_over_a_numbers_only_row(workspace):
    data = excel_bytes({"S": [[2026, 2027, 2028], ["Jan", "Feb", "Mar"], [1, 2, 3]]})
    [preview] = preview_file(workspace, "y.xlsx", data)
    assert preview.suggested_header == 2


def test_preview_refuses_json(workspace):
    with pytest.raises(UploadRejected, match="only for CSV and Excel"):
        preview_file(workspace, "a.json", b"[{}]")


# ---------- header_row / skip_bottom ----------


def test_csv_header_row_and_skip_bottom(workspace):
    # CSV row numbers skip blank lines (as the preview shows them): the header is row 3
    [dataset] = load_file(workspace, "l.csv", ledger_csv(), header_row=3, skip_bottom=1)
    assert kinds(dataset) == {"Date": "date", "Account": "text", "Amount": "integer"}
    assert rows(workspace, dataset) == [
        (datetime.date(2026, 4, 1), "Cash", 500),
        (datetime.date(2026, 4, 2), "Bank", 700),
    ]


def test_excel_header_row_uses_the_sheet_row(workspace):
    [dataset] = load_file(
        workspace, "l.xlsx", ledger_xlsx(), header_row={"Data": 4}, skip_bottom={"data": 1}
    )
    assert [c.name for c in dataset.columns] == ["Date", "Account", "Amount"]
    assert dataset.row_count == 2
    assert column(dataset, "Date").kind == "date"  # the Total row didn't spoil the type


def test_without_options_the_title_row_is_still_refused(workspace):
    with pytest.raises(UploadRejected, match="has data but no name"):
        load_file(workspace, "l.xlsx", ledger_xlsx())


def test_title_spread_over_many_cells_is_ignored(workspace):
    data = excel_bytes({"S": [["Ledger", "FY", "2026"], ["Code", "Name"], ["01", "Cash"]]})
    [dataset] = load_file(workspace, "t.xlsx", data, header_row={"S": 2}, keep_text=True)
    assert rows(workspace, dataset) == [("01", "Cash", 3)]


def test_excel_options_are_per_sheet(workspace):
    summary = [["Item", "Qty"], ["Pen", 2]]
    data = ledger_xlsx(Summary=summary)
    datasets = load_file(workspace, "b.xlsx", data, header_row={"Data": 4}, skip_bottom={"Data": 1})
    by_name = {dataset.name: dataset for dataset in datasets}
    assert by_name["b – Data"].row_count == 2
    assert rows(workspace, by_name["b – Summary"]) == [("Pen", 2)]  # today's rule


def test_keep_text_file_rows_stay_real(workspace):
    [dataset] = load_file(
        workspace,
        "l.xlsx",
        ledger_xlsx(),
        header_row={"Data": 4},
        skip_bottom={"Data": 1},
        keep_text=True,
    )
    assert rows(workspace, dataset) == [
        ("01-04-2026", "Cash", "500", 5),
        ("02-04-2026", "Bank", "700", 6),
    ]


@pytest.mark.parametrize(
    ("file_name", "options", "message"),
    [
        ("l.xlsx", {"header_row": {"Data": 99}}, "past the end of the file (its last row is 7)"),
        ("l.xlsx", {"header_row": {"Data": 3}}, "Header row 3 is blank"),
        ("l.xlsx", {"header_row": {"Data": 4}, "skip_bottom": {"Data": 3}}, "leaves no data rows"),
        ("l.xlsx", {"header_row": 4}, "This is an Excel file — say which sheet"),
        (
            "l.xlsx",
            {"header_row": {"Dta": 4}},
            "There is no sheet “Dta”. Sheets in this file: Data.",
        ),
        ("l.csv", {"header_row": {"Data": 4}}, "This is a CSV file"),
        ("l.csv", {"header_row": 0}, "header_row must be a row number"),
        ("l.csv", {"skip_bottom": -1}, "skip_bottom must be a number"),
        ("l.json", {"header_row": 1}, "only be set for CSV and Excel"),
    ],
)
def test_wrong_row_options_are_named(workspace, file_name, options, message):
    data = {"l.xlsx": ledger_xlsx(), "l.csv": ledger_csv(), "l.json": b"[{}]"}[file_name]
    with pytest.raises(UploadRejected, match=re.escape(message)):
        load_file(workspace, file_name, data, **options)
    assert workspace.datasets == {}


# ---------- BLANK_WORDS ----------


@core_settings(BLANK_WORDS=["N/A", " - "])
def test_blank_words_become_blank(workspace):
    data = csv_bytes("Amount,Note", "5,ok", " n/a ,x", "-,N/A ", "7,fine")
    [dataset] = load_file(workspace, "b.csv", data)
    assert kinds(dataset) == {"Amount": "integer", "Note": "text"}
    # a row of only blank words ("-,N/A") is a blank row, so it is skipped
    assert rows(workspace, dataset) == [(5, "ok"), (None, "x"), (7, "fine")]
    assert column(dataset, "Amount").blanks == 1


@core_settings(BLANK_WORDS="N/A")
def test_blank_words_as_one_text_value(workspace):
    [dataset] = load_file(workspace, "b.csv", csv_bytes("Code,Qty", "N,1", "N/A,2"))
    assert [row[0] for row in rows(workspace, dataset)] == ["N", None]  # not split into letters


@core_settings(MAX_ROWS=3)
def test_excel_title_and_total_rows_do_not_count_toward_the_row_limit(workspace):
    sheet = [["Report"], ["FY 2026"], ["N", "Sq"], [1, 1], [2, 4], [3, 9], ["Total", 14]]
    [dataset] = load_file(
        workspace, "t.xlsx", excel_bytes({"S": sheet}), header_row={"S": 3}, skip_bottom={"S": 1}
    )
    assert dataset.row_count == 3


def test_json_accepts_nothing_to_skip(workspace):
    [dataset] = load_file(workspace, "a.json", b'[{"a": 1}]', header_row=None, skip_bottom=0)
    assert dataset.row_count == 1


def test_misfit_examples_match_bad_values(workspace):
    [dataset] = load_file(workspace, "c.csv", csv_bytes("Amount", "100", "200", '"1,2"'))
    assert column(dataset, "Amount").mixed_examples == ["“1,2” (row 4)"]
    assert bad_values(workspace, dataset, "Amount") == [("1,2", 1)]


def test_convert_keeps_codes_with_a_leading_zero(workspace):
    [dataset] = load_file(workspace, "c.csv", csv_bytes("Bin", "007", "120", "N/A"))
    with pytest.raises(FixRejected, match="start with 0"):
        convert_column(workspace, dataset, "Bin")
    assert [row[0] for row in rows(workspace, dataset)] == ["007", "120", "N/A"]


def test_blank_words_off_by_default(workspace):
    lines = ["Amount"] + [str(number) for number in range(5)] + ["N/A"]
    [dataset] = load_file(workspace, "b.csv", csv_bytes(*lines))
    assert column(dataset, "Amount").kind == "text"
    assert column(dataset, "Amount").mixed


@core_settings(BLANK_WORDS=["N/A"])
def test_blank_words_not_used_with_keep_text(workspace):
    [dataset] = load_file(workspace, "b.csv", csv_bytes("Amount", "5", "N/A"), keep_text=True)
    assert [row[0] for row in rows(workspace, dataset)] == ["5", "N/A"]


@core_settings(BLANK_WORDS=["NA"])
def test_blank_words_do_not_touch_column_names(workspace):
    [dataset] = load_file(workspace, "b.csv", csv_bytes("NA,Qty", "x,1"))
    assert [c.name for c in dataset.columns] == ["NA", "Qty"]


# ---------- fixing mixed columns ----------


def mixed_amounts(workspace):
    data = csv_bytes("Item,Amount", "a,100", "b,N/A", "c,200", "d,-", "e,N/A", "f,", "g,300")
    [dataset] = load_file(workspace, "m.csv", data)
    return dataset


def test_bad_values_with_counts(workspace):
    dataset = mixed_amounts(workspace)
    assert column(dataset, "Amount").mixed_kind == "number"
    assert bad_values(workspace, dataset, "Amount") == [("N/A", 2), ("-", 1)]


def test_convert_with_blank(workspace):
    dataset = mixed_amounts(workspace)
    profile = convert_column(workspace, dataset, "Amount")
    assert profile.kind == "integer" and not profile.mixed and profile.note == ""
    assert profile.blanks == 4  # 3 odd values + the cell that was already blank
    assert profile.samples == ["100", "200", "300"]
    amounts = [row[1] for row in rows(workspace, dataset)]
    assert amounts == [100, None, 200, None, None, None, 300]


def test_convert_with_zero_keeps_real_blanks(workspace):
    dataset = mixed_amounts(workspace)
    convert_column(workspace, dataset, "Amount", bad_values="zero")
    assert [row[1] for row in rows(workspace, dataset)] == [100, 0, 200, 0, 0, None, 300]
    assert column(dataset, "Amount").blanks == 1  # the cell that was blank stays blank


def test_convert_decimal_numbers(workspace):
    [dataset] = load_file(workspace, "d.csv", csv_bytes("Rate", "1.5", '"1,200.25"', "NA"))
    convert_column(workspace, dataset, "Rate")
    assert column(dataset, "Rate").kind == "number"
    assert [row[0] for row in rows(workspace, dataset)] == [1.5, 1200.25, None]


def test_convert_a_date_column(workspace):
    data = csv_bytes("Due", "01-04-2026", "pending", "03-04-2026")
    [dataset] = load_file(workspace, "d.csv", data)
    assert column(dataset, "Due").mixed_kind == "date"
    convert_column(workspace, dataset, "Due")
    assert column(dataset, "Due").kind == "date"
    assert [row[0] for row in rows(workspace, dataset)] == [
        datetime.date(2026, 4, 1),
        None,
        datetime.date(2026, 4, 3),
    ]


def test_zero_refused_for_dates(workspace):
    [dataset] = load_file(workspace, "d.csv", csv_bytes("Due", "01-04-2026", "x", "03-04-2026"))
    with pytest.raises(FixRejected, match="Only a number column can use 0"):
        convert_column(workspace, dataset, "Due", bad_values="zero")
    assert column(dataset, "Due").mixed  # nothing changed


@pytest.mark.parametrize(
    ("name", "choice", "message"),
    [
        ("Name", "blank", "nothing to convert"),
        ("Nope", "blank", "There is no column “Nope”"),
        ("Amount", "drop", 'Choose "blank" or "zero"'),
    ],
)
def test_convert_refusals(workspace, name, choice, message):
    data = csv_bytes("Name,Amount", "Pen,1", "Ink,N/A", "Pad,3")
    [dataset] = load_file(workspace, "r.csv", data)
    with pytest.raises(FixRejected, match=message):
        convert_column(workspace, dataset, name, bad_values=choice)
