"""Edge cases: messy values, messy files, and user mistakes (16 cases, agreed with the user)."""

import csv
import io
from datetime import date, datetime
from decimal import Decimal

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from openpyxl import Workbook

from findata import definition, naming, values
from findata.models import Upload

from .conftest import CHART, col, sql
from .test_upload import CHART_CSV, chart_rows, confirm, send, spec, texts

pytestmark = pytest.mark.django_db


def xlsx_bytes(sheets: dict[str, list[list]]) -> bytes:
    """{sheet name: rows} -> an .xlsx file."""
    workbook = Workbook()
    workbook.remove(workbook.active)
    for title, rows in sheets.items():
        sheet = workbook.create_sheet(title)
        for row in rows:
            sheet.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def send_xlsx(client, dataset, content: bytes, sheet_label: str | None = None, mode="add_update"):
    """Upload an .xlsx through the screens, keeping the guessed mapping."""
    response = client.post(
        f"/findata/{dataset.id}/upload/", {"file": SimpleUploadedFile("data.xlsx", content)}
    )
    assert response.status_code == 302, response.content
    upload = Upload.objects.latest("id")
    query = {"sheet": sheet_label} if sheet_label else {}
    page = client.get(f"/findata/uploads/{upload.id}/map/", query)
    form = {f"map_{i}": name for i, name in enumerate(page.context["chosen_json"])}
    form.update(mode=mode, sheet=page.context["sheet"].label)
    response = client.post(f"/findata/uploads/{upload.id}/map/", form)
    upload.refresh_from_db()
    return upload, page


def sales_rows():
    return sql("SELECT voucher_no, line_no, voucher_date, amount FROM co_acme.sales ORDER BY 1, 2")


# ---------- A. messy values ----------


def test_1_negative_amount_in_brackets():
    """Accountants write -1500 as (1,500.00)."""
    assert values.convert("(1,500.00)", spec("decimal")) == Decimal("-1500.00")
    assert values.convert("(₹ 250)", spec("decimal")) == Decimal("-250.00")
    assert values.convert("(12)", spec("integer")) == -12
    for bad in ("(-5)", "()", "(1,500", "1,500)"):
        with pytest.raises(values.BadValue, match="isn't a number"):
            values.convert(bad, spec("decimal"))


def test_2_minus_sign_and_currency_symbol():
    assert values.convert("-250", spec("decimal")) == Decimal("-250.00")
    assert values.convert("₹1,500", spec("decimal")) == Decimal("1500.00")
    assert values.convert("-₹1,500", spec("decimal")) == Decimal("-1500.00")
    assert values.convert("Rs.1,50,000", spec("decimal")) == Decimal("150000.00")
    assert values.convert("$ 99.5", spec("decimal")) == Decimal("99.50")
    for bad in ("₹", "₹abc", "1,5"):
        with pytest.raises(values.BadValue, match="isn't a number"):
            values.convert(bad, spec("decimal"))


def test_3_extra_decimals_are_rounded_half_up_not_cut():
    assert values.convert("100.555", spec("decimal")) == Decimal("100.56")
    assert values.convert("100.554", spec("decimal")) == Decimal("100.55")


def test_4_excel_number_keeps_exact_decimals(acme, chart):
    content = xlsx_bytes(
        {
            "Sheet1": [
                ["Account Code", "Account Name", "Opening Balance"],
                ["A1", "Cash", 1500.1],
                ["A2", "Bank", 0.1 + 0.2],
            ]
        }
    )
    upload, _ = send_xlsx(acme, chart, content)
    confirm(acme, upload)
    balances = [row[3] for row in chart_rows()]
    assert balances == [Decimal("1500.10"), Decimal("0.30")]


def test_5_leap_days():
    assert values.convert("29-02-2024", spec("date")) == date(2024, 2, 29)
    with pytest.raises(values.BadValue, match="isn't a date"):
        values.convert("29-02-2025", spec("date"))


def test_6a_excel_date_and_midnight_datetime_cells(acme, sales):
    content = xlsx_bytes(
        {
            "Sheet1": [
                ["Voucher No", "Line No", "Voucher Date", "Amount"],
                ["S1", 1, date(2026, 4, 1), 10],
                ["S1", 2, datetime(2026, 4, 2, 0, 0), 20],
            ]
        }
    )
    upload, _ = send_xlsx(acme, sales, content)
    assert upload.problems == []
    confirm(acme, upload)
    assert [row[2] for row in sales_rows()] == [date(2026, 4, 1), date(2026, 4, 2)]


def test_6b_excel_date_stored_as_a_plain_number(acme, sales):
    """A date cell formatted as Number shows 45383 (= 01-04-2024)."""
    content = xlsx_bytes(
        {"Sheet1": [["Voucher No", "Line No", "Voucher Date", "Amount"], ["S1", 1, 45383, 10]]}
    )
    upload, _ = send_xlsx(acme, sales, content)
    assert upload.problems == [], texts(upload)
    confirm(acme, upload)
    assert sales_rows()[0][2] == date(2024, 4, 1)


@pytest.mark.parametrize("cell", ["45383", 45383, 45383.0, "45383.0"])
def test_6c_excel_day_number_in_any_shape(cell):
    assert values.convert(cell, spec("date")) == date(2024, 4, 1)


@pytest.mark.parametrize("cell", ["123", "20260401", "45383.5"])
def test_6d_other_numbers_are_still_not_dates(cell):
    with pytest.raises(values.BadValue, match="isn't a date"):
        values.convert(cell, spec("date"))


@pytest.mark.parametrize(
    "cell",
    [
        "2026-11-21 11:47:05.104442",
        "2026-11-21T11:47:05.1",
        "21-11-2026 11:47:05,999",
        datetime(2026, 11, 21, 11, 47, 5, 104442),
    ],
)
def test_6e_fractions_of_a_second_are_dropped(cell):
    """Database exports write 11:47:05.104442; the column keeps whole seconds."""
    moment = values.convert(cell, spec("datetime"))
    assert (moment.hour, moment.minute, moment.second, moment.microsecond) == (11, 47, 5, 0)


def test_6f_a_bad_date_and_time_says_date_and_time():
    with pytest.raises(values.BadValue, match="isn't a date and time"):
        values.convert("2026-11-21 11:47:05.x", spec("datetime"))


def test_7_hindi_and_very_long_text_are_kept(acme, chart):
    long_group = "x" * 5000
    upload, _ = send(acme, chart, f"Account Code,Account Name,Group\nA1,नकद खाता,{long_group}\n")
    confirm(acme, upload)
    assert chart_rows() == [("A1", "नकद खाता", long_group, None)]


# ---------- B. messy file layout ----------


def test_8_excel_csv_with_hidden_start_mark_still_maps(acme, chart):
    """Excel's "CSV UTF-8" puts an invisible mark (BOM) before the first heading."""
    upload, _ = send(acme, chart, "﻿" + CHART_CSV)
    assert upload.mapping.get("Account Code") == "account_code", upload.mapping
    confirm(acme, upload)
    assert [row[0] for row in chart_rows()] == ["A1", "A2"]


def test_9_empty_rows_are_skipped(acme, chart):
    text = "Account Code,Account Name\nA1,Cash\n,\nA2,Bank\n,\n,\n"
    upload, _ = send(acme, chart, text)
    assert upload.problems == [], texts(upload)
    assert upload.added == 2


def refused_upload(client, dataset, text):
    """Upload a CSV the reader refuses; returns (upload, problems page text)."""
    client.post(
        f"/findata/{dataset.id}/upload/", {"file": SimpleUploadedFile("d.csv", text.encode())}
    )
    upload = Upload.objects.latest("id")
    page = client.get(f"/findata/uploads/{upload.id}/map/", follow=True)
    assert page.redirect_chain[-1][0] == f"/findata/uploads/{upload.id}/problems/"
    return upload, page.content.decode()


def test_10_same_heading_twice_gets_a_clear_message(acme, chart):
    _, page = refused_upload(acme, chart, "Account Code,Account Name,Account Name\nA1,Cash,Bank\n")
    assert "is used twice (column 2 and column 3)" in page
    assert chart_rows() == []


def test_11_xlsx_with_several_sheets_reads_the_picked_one(acme, chart):
    content = xlsx_bytes(
        {
            "Summary": [["Total"], [999]],
            "Data": [["Account Code", "Account Name"], ["A1", "Cash"], ["A2", "Bank"]],
        }
    )
    first, page = send_xlsx(acme, chart, content)
    labels = [sheet.label for sheet in page.context["sheets"]]
    assert len(labels) == 2
    first.refresh_from_db()
    acme.post(f"/findata/uploads/{first.id}/cancel/")
    data_label = next(label for label in labels if "Data" in label)
    upload, _ = send_xlsx(acme, chart, content, sheet_label=data_label)
    assert upload.problems == [], texts(upload)
    confirm(acme, upload)
    assert [row[0] for row in chart_rows()] == ["A1", "A2"]


def test_11b_headers_only_sheet_is_skipped_with_a_note(acme, chart):
    content = xlsx_bytes(
        {
            "CaptionData": [["Account Code", "Caption"]],
            "Data": [["Account Code", "Account Name"], ["A1", "Cash"]],
        }
    )
    upload, page = send_xlsx(acme, chart, content)
    assert [sheet.label for sheet in page.context["sheets"]] == ["data.xlsx › Data"]
    assert (
        "Sheet “CaptionData”: The file has a header row but no data rows" in page.content.decode()
    )
    assert upload.problems == [], texts(upload)
    confirm(acme, upload)
    assert [row[0] for row in chart_rows()] == ["A1"]


def test_12_two_part_key_with_a_blank_part_is_listed_and_nothing_saved(acme, sales):
    text = "Voucher No,Line No,Voucher Date,Amount\nS1,1,01-04-2026,10\nS1,,01-04-2026,20\n"
    upload, _ = send(acme, sales, text)
    assert upload.problems[0]["row"] == 3
    assert "Line no is blank, but it's required." in texts(upload)
    assert sales_rows() == []


# ---------- C. safety and user mistakes ----------


def test_13_confirm_twice_saves_once(acme, chart):
    upload, _ = send(acme, chart, CHART_CSV)
    first = confirm(acme, upload)
    second = confirm(acme, upload)
    assert first.status_code == second.status_code == 200
    assert len(chart_rows()) == 2
    assert Upload.objects.filter(status=Upload.DONE).count() == 1


def test_14_headers_only_file_is_refused_so_it_cannot_wipe_data(acme, chart):
    confirm(acme, send(acme, chart, CHART_CSV + "A3,Petty,Assets,1\n")[0])
    _, page = refused_upload(acme, chart, "Account Code,Account Name\n")
    assert "header row but no data rows" in page
    assert len(chart_rows()) == 3


def test_15_downloaded_csv_cannot_run_excel_formulas(acme, chart):
    upload, _ = send(acme, chart, 'Account Code,Account Name\nA1,"=HYPERLINK(""http://x"")"\n')
    confirm(acme, upload)
    response = acme.get(f"/findata/{chart.id}/?export=csv")
    text = b"".join(response.streaming_content).decode("utf-8-sig")
    row = list(csv.reader(io.StringIO(text)))[1]
    assert row[1].startswith("'="), row


def test_16_odd_labels_become_safe_names_and_typed_names_are_checked():
    assert naming.to_db_name('"; DROP TABLE x') == "drop_table_x"
    assert naming.name_problem("drop-table")
    payload = {**CHART, "columns": [*CHART["columns"], col("Bad", name="x; drop table y")]}
    checked = definition.check("acme", payload)
    assert not checked.ok
