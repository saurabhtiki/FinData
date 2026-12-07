"""Phase 3: check rows before loading, fix odd values, the recipe "needs" list, the picker."""

import io
import json
import time

import openpyxl
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings

from findata.transform.state import PENDING_MINUTES

from .conftest import csv_file, store_of

pytestmark = pytest.mark.django_db

HX = {"HTTP_HX_REQUEST": "true"}
LEDGER_ROWS = [
    ["ABC Ltd – Ledger Report"],
    ["Period: Apr–Mar 2026"],
    [],
    ["Date", "Account", "Amount"],
    ["01-04-2026", "Cash", 500],
    ["02-04-2026", "Bank", 700],
    ["Total", None, 1200],
]
LEDGER_CSV = "\n".join(",".join(str(cell or "") for cell in row) for row in LEDGER_ROWS) + "\n"
MIXED_CSV = "Item,Amount,Due\na,100,01-04-2026\nb,N/A,02-04-2026\nc,200,pending\nd,N/A,04-04-2026\n"


def ledger_xlsx() -> SimpleUploadedFile:
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Data"
    for row in LEDGER_ROWS:
        sheet.append(row)
    buffer = io.BytesIO()
    book.save(buffer)
    return SimpleUploadedFile("ledger.xlsx", buffer.getvalue())


def preview(client, *files):
    return client.post("/transform/upload/preview/", {"files": list(files)}, **HX)


def upload_id(client) -> str:
    return store_of(client).pending_files.upload_id


def load(client, **picks):
    """picks: header_0_0=3, skip_0_0=1 → the form's header-0-0 / skip-0-0 fields."""
    fields = {key.replace("_", "-"): value for key, value in picks.items()}
    return client.post("/transform/upload/load/", {"upload_id": upload_id(client), **fields}, **HX)


def finish(client, **choices):
    fields = {key.replace("_", "-"): value for key, value in choices.items()}
    staged_id = store_of(client).staged.staged_id
    return client.post("/transform/upload/fix/", {"staged_id": staged_id, **fields}, **HX)


# ---------- check rows ----------


def test_preview_csv_shows_numbered_rows_and_guesses_the_header(client):
    page = preview(client, csv_file("ledger.csv", LEDGER_CSV)).content.decode()
    assert "Check your rows" in page
    assert "header: 3," in page  # CSV rows skip blank lines: title, period, header
    assert "Period: Apr–Mar 2026" in page and "Total" in page
    assert store_of(client).uploads == {}  # nothing loaded yet


def test_preview_excel_names_the_sheet_and_uses_sheet_rows(client):
    page = preview(client, ledger_xlsx()).content.decode()
    assert "› sheet</span> Data" in page
    assert "header: 4," in page
    assert 'name="header-0-0"' in page and 'name="skip-0-0"' in page


def test_load_with_header_and_bottom_rows(client):
    preview(client, csv_file("ledger.csv", LEDGER_CSV))
    response = load(client, header_0_0=3, skip_0_0=1)
    assert response.status_code == 204 and "table=ledger" in response["HX-Redirect"]
    table = store_of(client).uploads["ledger"]
    assert list(table.frame.columns) == ["Date", "Account", "Amount"]
    assert table.frame["Amount"].tolist() == [500, 700]  # the Total row is gone
    assert store_of(client).pending_files is None


def test_excel_header_and_skip_are_per_sheet(client):
    preview(client, ledger_xlsx())
    load(client, header_0_0=4, skip_0_0=1)
    assert len(store_of(client).uploads["ledger"].frame) == 2


def test_a_blank_header_row_is_explained_and_the_files_wait(client):
    preview(client, ledger_xlsx())
    page = load(client, header_0_0=3).content.decode()
    assert "ledger.xlsx: Sheet “Data”: Header row 3 is blank" in page
    assert store_of(client).uploads == {} and store_of(client).datasets == {}
    assert load(client, header_0_0=4, skip_0_0=1).status_code == 204  # try again


def test_header_must_be_a_number(client):
    preview(client, csv_file("ledger.csv", LEDGER_CSV))
    page = load(client, header_0_0="abc").content.decode()
    assert "must be whole numbers" in page


def test_json_only_skips_the_preview(client):
    response = preview(client, csv_file("people.json", '[{"name": "Asha", "age": 30}]'))
    assert response.status_code == 204
    assert "people" in store_of(client).uploads


def test_an_unreadable_file_is_named_and_the_others_wait(client):
    page = preview(
        client, csv_file("notes.txt", "hello"), csv_file("ledger.csv", LEDGER_CSV)
    ).content.decode()
    assert "notes.txt: Only CSV" in page
    assert [file.name for file in store_of(client).pending_files.files] == ["ledger.csv"]


def test_an_old_or_expired_upload_is_refused(client):
    preview(client, csv_file("ledger.csv", LEDGER_CSV))
    stale = client.post("/transform/upload/load/", {"upload_id": "old"}, **HX)
    assert "no longer waiting" in stale.content.decode()
    store_of(client).pending_files.made_at = time.monotonic() - (PENDING_MINUTES + 1) * 60
    expired = client.post("/transform/upload/load/", {"upload_id": "x"}, **HX)
    assert "no longer waiting" in expired.content.decode()
    assert store_of(client).pending_files is None


def test_waiting_files_count_towards_memory(client):
    preview(client, csv_file("ledger.csv", LEDGER_CSV))
    assert store_of(client).memory_used_bytes >= len(LEDGER_CSV.encode())


@override_settings(TRANSFORM_DATA={"SOURCES": ("sql",)})
def test_preview_refused_when_files_are_switched_off(client):
    page = preview(client, csv_file("ledger.csv", LEDGER_CSV)).content.decode()
    assert "switched off" in page


# ---------- fix odd values ----------


def staged_mixed(client):
    preview(client, csv_file("money.csv", MIXED_CSV))
    return load(client, header_0_0=1)


def test_mixed_columns_open_the_fix_screen(client):
    response = staged_mixed(client)
    page = response.content.decode()
    assert response["HX-Retarget"] == "#upload-dialog-body"
    assert "Fix a few odd values" in page
    assert "Mostly numbers" in page and "N/A" in page and "×2" in page
    assert "Mostly dates" in page and "pending" in page
    assert page.count('value="zero"') == 1  # only the number column offers 0
    assert store_of(client).uploads == {}  # not added until Finish


def test_fix_blank_zero_and_keep(client):
    staged_mixed(client)
    response = finish(client, fix_0_1="zero", fix_0_2="keep")
    assert response.status_code == 204
    frame = store_of(client).uploads["money"].frame
    assert frame["Amount"].tolist() == [100, 0, 200, 0]
    assert frame["Due"].tolist()[2] == "pending"  # kept as text
    assert store_of(client).datasets == {}  # DuckDB copy dropped


def test_fix_blank_makes_numbers_with_blanks(client):
    staged_mixed(client)
    finish(client, fix_0_1="blank", fix_0_2="blank")
    frame = store_of(client).uploads["money"].frame
    assert frame["Amount"].isna().sum() == 2 and frame["Amount"].sum() == 300
    assert frame["Due"].dtype.kind == "M"


def test_zero_for_a_date_column_is_refused_and_can_be_retried(client):
    staged_mixed(client)
    page = finish(client, fix_0_1="blank", fix_0_2="zero").content.decode()
    assert "Due: Only a number column can use 0" in page
    assert store_of(client).staged is not None and store_of(client).uploads == {}
    assert finish(client, fix_0_2="blank").status_code == 204
    assert store_of(client).uploads["money"].frame["Amount"].sum() == 300


def test_a_clean_file_skips_the_fix_screen(client):
    preview(client, csv_file("ledger.csv", LEDGER_CSV))
    assert load(client, header_0_0=3, skip_0_0=1).status_code == 204


def test_staged_tables_are_dropped_by_a_new_upload_and_by_start_over(client):
    staged_mixed(client)
    assert store_of(client).datasets  # held in DuckDB while waiting
    preview(client, csv_file("ledger.csv", LEDGER_CSV))
    assert store_of(client).staged is None and store_of(client).datasets == {}
    staged_mixed(client)
    client.post("/transform/start-over/")
    assert store_of(client) is None or store_of(client).staged is None


# ---------- recipe: what's still needed ----------


def recipe_file(*tables) -> SimpleUploadedFile:
    payload = {"kind": "transform-data recipe", "name": "R", "tables": list(tables), "steps": []}
    return csv_file("R.json", json.dumps(payload))


INVOICE = {
    "name": "Invoice",
    "file_name": "sql: erp on db1",
    "sheet_name": "Invoice",
    "columns": ["InvoiceNo", "Amount"],
}


def test_the_panel_lists_missing_tables_and_missing_columns(loaded):
    sales = {"name": "sales", "file_name": "sales.csv", "columns": ["Invoice", "Sales", "Extra"]}
    page = loaded.post(
        "/transform/recipe/load/", {"recipe": recipe_file(INVOICE, sales)}, follow=True
    ).content.decode()
    assert "This recipe needs these tables" in page
    assert "expects 1 more table: Invoice (from a database)" in page
    assert "from erp on db1 - Invoice" in page and ">InvoiceNo</span>" in page
    assert "1 column missing" in page  # sales is loaded but has no "Extra"
    assert "⬇ Blank CSV" in page


def test_blank_csv_has_only_the_header(loaded):
    loaded.post("/transform/recipe/load/", {"recipe": recipe_file(INVOICE)})
    response = loaded.get("/transform/recipe/template/", {"name": "invoice"})
    assert response["Content-Disposition"].endswith('"Invoice.csv"')
    assert response.content.decode("utf-8") == "﻿InvoiceNo,Amount\r\n"
    assert loaded.get("/transform/recipe/template/", {"name": "nope"}).status_code == 400


def test_the_panel_goes_once_the_table_is_added(loaded):
    loaded.post("/transform/recipe/load/", {"recipe": recipe_file(INVOICE)})
    loaded.post(
        "/transform/upload/", {"files": [csv_file("Invoice.csv", "InvoiceNo,Amount\nA,5\n")]}
    )
    assert "This recipe needs these tables" not in loaded.get("/transform/").content.decode()


def test_clearing_steps_forgets_the_recipe_tables(loaded):
    loaded.post("/transform/recipe/load/", {"recipe": recipe_file(INVOICE)})
    loaded.post("/transform/steps/clear/")
    assert "This recipe needs these tables" not in loaded.get("/transform/").content.decode()


# ---------- the source picker ----------


def test_the_small_box_uses_pills(loaded):
    page = loaded.get("/transform/").content.decode()
    assert "Add from:" in page and 'class="join"' in page


@override_settings(TRANSFORM_DATA={"SOURCES": ("file", "api")})
def test_a_sources_subset_shows_only_those_cards(client):
    page = client.get("/transform/").content.decode()
    assert page.count('role="radio"') == 2
    assert ">Web API</span>" in page and ">Database</span>" not in page


def test_nested_json_keeps_its_child_table(client):
    """It used to crash: removing the main list also removed its child table."""
    data = '[{"id": 1, "items": [{"sku": "a"}, {"sku": "b"}]}, {"id": 2, "items": [{"sku": "c"}]}]'
    client.post("/transform/upload/", {"files": [csv_file("orders.json", data)]})
    assert set(store_of(client).uploads) == {"orders", "orders – items"}
    assert len(store_of(client).uploads["orders – items"].frame) == 3


def test_a_second_load_with_the_same_id_adds_nothing(client):
    preview(client, csv_file("ledger.csv", LEDGER_CSV))
    old_id = upload_id(client)
    load(client, header_0_0=3, skip_0_0=1)
    again = client.post("/transform/upload/load/", {"upload_id": old_id, "header-0-0": 3}, **HX)
    assert "no longer waiting" in again.content.decode()
    assert list(store_of(client).uploads) == ["ledger"]


def test_blank_csv_escapes_formula_like_names(loaded):
    table = dict(INVOICE, columns=["=HYPERLINK(1)", "Amount"])
    loaded.post("/transform/recipe/load/", {"recipe": recipe_file(table)})
    body = loaded.get("/transform/recipe/template/", {"name": "Invoice"}).content.decode()
    assert body == "\ufeff'=HYPERLINK(1),Amount\r\n"


def test_undoing_every_step_drops_the_needs_panel(loaded):
    loaded.post(
        "/transform/step/save/",
        {
            "operation": "add_calculated_column",
            "in_source": "sales",
            "p_new_column": "Profit",
            "p_expression": "[Sales] - [Cost]",
            "p_decimals": "",
            "output_mode": "in_place",
        },
    )
    recipe = json.loads(loaded.post("/transform/recipe/save/", {"name": "R"}).content)
    recipe["tables"].append(INVOICE)
    loaded.post("/transform/recipe/load/", {"recipe": csv_file("R.json", json.dumps(recipe))})
    assert "This recipe needs these tables" in loaded.get("/transform/").content.decode()
    loaded.post("/transform/step/undo/")
    assert "This recipe needs these tables" not in loaded.get("/transform/").content.decode()


@override_settings(TRANSFORM_DATA={"SOURCES": ()})
def test_no_sources_says_adding_data_is_off(client):
    assert "Adding data is switched off" in client.get("/transform/").content.decode()
