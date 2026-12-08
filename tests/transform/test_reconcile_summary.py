"""Phase 19 step 2: the Reconcile summary card and the "Download reconciliation" workbook."""

import io

import openpyxl
import pandas as pd
import pytest

from findata.transform.engine.exceptions import TransformExportError
from findata.transform.engine.export_reconcile import build_reconcile_workbook, side_rows

from .conftest import csv_file

BOOKS = "Invoice No,Party,IGST\nInv-12,X,100\nINV 13,Y,50\nINV 14,Z,30\n"
PORTAL = "Inv Number,IGST\nINV12,100\ninv13,49\nINV99,7\n"
RECONCILE = {
    "operation": "reconcile",
    "in_left": "books",
    "in_right": "portal",
    "p_key_pairs__left": ["Invoice No"],
    "p_key_pairs__right": ["Inv Number"],
    "p_amount_pairs__left": ["IGST"],
    "p_amount_pairs__right": ["IGST"],
    "p_method": "Total per key",
    "p_tolerance": "0",
    "p_ignore_special": "on",
    "p_ignore_case": "on",
    "output_mode": "new",
    "output_name": "recon",
}


@pytest.fixture
def reconciled(client):
    client.post(
        "/transform/upload/",
        {"files": [csv_file("books.csv", BOOKS), csv_file("portal.csv", PORTAL)]},
    )
    response = client.post("/transform/step/save/", RECONCILE)
    assert response.status_code == 204, response.content.decode()
    return client


def _workbook(response) -> openpyxl.Workbook:
    assert response.status_code == 200, response.content[:300]
    return openpyxl.load_workbook(io.BytesIO(response.content))


@pytest.mark.django_db
def test_the_reconciled_table_shows_a_summary_card(reconciled):
    page = reconciled.get("/transform/?table=recon").content.decode()
    assert "IGST-IGST Reconciliation Summary" in page
    assert "Reconciliation method: Sum Value" in page
    assert "Total as per Left (IGST)" in page and "180.00" in page  # 100 + 50 + 30
    assert "156.00" in page  # Right: 100 + 49 + 7
    assert "24.00" in page  # Difference
    assert "-56.00" in page  # Unreconciled Right: 49 + 7, shown negative
    assert "Matched rows: 1 of 3 Left · 1 of 3 Right" in page
    assert "Download reconciliation" in page and "reconcile/download/?step=1" in page


@pytest.mark.django_db
def test_other_tables_show_no_card(reconciled):
    page = reconciled.get("/transform/?table=books").content.decode()
    assert "Reconciliation Summary" not in page


@pytest.mark.django_db
def test_the_download_has_the_agreed_layout(reconciled):
    book = _workbook(reconciled.get("/transform/reconcile/download/?step=1"))
    assert book.sheetnames == [
        "IGST-IGST Summary",
        "IGST-IGST Rec-L",
        "IGST-IGST Rec-R",
        "IGST-IGST Unrec-L",
        "IGST-IGST Unrec-R",
    ]
    summary = book["IGST-IGST Summary"]
    assert summary["A1"].value == "IGST-IGST Reconciliation Summary"
    assert (summary["C1"].value, summary["D1"].value) == ("Reconciliation Method", "Sum Value")
    lines = {
        summary.cell(row, 1).value: summary.cell(row, 2).value
        for row in range(4, summary.max_row + 1)
    }
    assert lines["Total IGST-IGST as per Left (IGST)"] == 180
    assert lines["Difference (Left - Right)"] == 24
    assert lines["Unreconciled IGST-IGST - Right"] == -56
    assert lines["Matching tolerance"] == 0
    assert "Reconciliation Method" not in lines  # no method row at the bottom

    unrec_left = book["IGST-IGST Unrec-L"]
    header = [cell.value for cell in unrec_left[1]]
    assert header == [
        "Row no.",
        "Match key",
        "Invoice No",
        "Party",
        "IGST",
        "IGST-IGST Status",
        "IGST-IGST Difference",
    ]
    assert [unrec_left.cell(row, 3).value for row in (2, 3)] == ["INV 13", "INV 14"]
    unrec_right = book["IGST-IGST Unrec-R"]
    assert [cell.value for cell in unrec_right[1]][:4] == [
        "Row no.",
        "Match key",
        "Inv Number",
        "IGST",
    ]


@pytest.mark.django_db
def test_the_normal_download_still_has_the_result_table(reconciled):
    book = _workbook(reconciled.get("/transform/download/?tables=recon"))
    assert "recon" in book.sheetnames


@pytest.mark.django_db
def test_a_later_step_on_the_table_hides_the_card_and_refuses_the_download(reconciled):
    response = reconciled.post(
        "/transform/step/save/",
        {
            "operation": "drop_columns",
            "in_source": "recon",
            "p_columns": ["Match key"],
            "output_mode": "replace",
            "output_name": "recon",
        },
    )
    assert response.status_code == 204, response.content.decode()
    page = reconciled.get("/transform/?table=recon").content.decode()
    assert "Reconciliation Summary" not in page
    response = reconciled.get("/transform/reconcile/download/?step=1", follow=True)
    assert "was changed by a later step" in response.content.decode()


@pytest.mark.django_db
@pytest.mark.parametrize("step", ["x", "", "9"])
def test_a_bad_step_number_is_refused(reconciled, step):
    response = reconciled.get(f"/transform/reconcile/download/?step={step}", follow=True)
    page = response.content.decode()
    assert "step number" in page or "is gone" in page


def test_side_rows_strip_the_prefix_and_keep_only_that_side():
    result = pd.DataFrame(
        {
            "Side": ["Left", "Right"],
            "Row no.": [1, 1],
            "Match key": ["A", "A"],
            "L: Amt": [5.0, None],
            "R: Amt": [None, 5.0],
            "Amt-Amt Status": ["Matched", "Matched"],
            "Amt-Amt Difference": [0.0, 0.0],
        }
    )
    left = side_rows(result, "Amt-Amt", "Left", matched=True)
    assert list(left.columns) == [
        "Row no.",
        "Match key",
        "Amt",
        "Amt-Amt Status",
        "Amt-Amt Difference",
    ]
    assert left["Amt"].tolist() == [5.0]


def test_a_long_label_keeps_the_sheet_suffix():
    long_name = "A really long column name for tax"
    result = pd.DataFrame(
        {
            "Side": ["Left"],
            "Match key": ["A"],
            f"L: {long_name}": [1.0],
            f"R: {long_name}": [None],
            f"{long_name}-{long_name} Status": ["Unmatched"],
            f"{long_name}-{long_name} Difference": [1.0],
        }
    )
    params = {
        "key_pairs": [{"left": "K", "right": "K"}],
        "amount_pairs": [{"left": long_name, "right": long_name}],
        "method": "Total per key",
    }
    book = openpyxl.load_workbook(io.BytesIO(build_reconcile_workbook(result, params)))
    assert all(len(name) <= 31 for name in book.sheetnames)
    assert [name.rsplit(" ", 1)[-1] for name in book.sheetnames] == [
        "Summary",
        "Rec-L",
        "Rec-R",
        "Unrec-L",
        "Unrec-R",
    ]


def test_too_many_rows_for_excel_is_a_plain_error(monkeypatch):
    from findata.transform.engine import export_reconcile
    from findata.transform.engine.cleaner.exceptions import ExportError

    def refuse(name, frame):
        raise ExportError(f"'{name}' has too many rows")

    monkeypatch.setattr(export_reconcile, "check_limits", refuse)
    result = pd.DataFrame(
        {"Side": ["Left"], "L: A": [1.0], "R: A": [None], "A-A Status": ["Unmatched"]}
    )
    params = {"amount_pairs": [{"left": "A", "right": "A"}], "method": "Total per key"}
    with pytest.raises(TransformExportError, match="too many rows"):
        build_reconcile_workbook(result, params)


def test_a_source_column_named_like_an_added_one_is_kept_apart():
    result = pd.DataFrame(
        {
            "Side": ["Left"],
            "Row no.": [1],
            "Match key": ["A"],
            "L: Row no.": ["R-7"],
            "L: Amt": [5.0],
            "R: Amt": [None],
            "Amt-Amt Status": ["Unmatched"],
        }
    )
    left = side_rows(result, "Amt-Amt", "Left", matched=False)
    assert list(left.columns) == ["Row no.", "Match key", "Row no. (Left)", "Amt", "Amt-Amt Status"]


@pytest.mark.django_db
def test_a_unicode_digit_step_is_a_plain_refusal(reconciled):
    response = reconciled.get("/transform/reconcile/download/?step=%C2%B2", follow=True)
    assert response.status_code == 200
    assert "step number" in response.content.decode()
