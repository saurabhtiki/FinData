"""Phase 19: reconcile two tables — pick tables, pair columns, a replace row, run, read the
summary card, download the reconciliation workbook."""

import openpyxl
from playwright.sync_api import expect

from .conftest import write_csv

BOOKS = "Invoice No,Party,IGST\nInv-12,ABC Pvt Ltd,100\nINV 13,XYZ,50\n"
PORTAL = "Inv Number,IGST\nINV12,100\ninv13,49\n"


def test_reconcile_two_tables_end_to_end(page, site, tmp_path):
    page.goto(f"{site}/transform/")
    page.locator("input[type=file]").first.set_input_files(
        [
            str(write_csv(tmp_path, "books.csv", BOOKS)),
            str(write_csv(tmp_path, "portal.csv", PORTAL)),
        ]
    )
    page.get_by_role("button", name="Upload").first.click()
    expect(page.get_by_role("heading", name="Check your rows")).to_be_visible()
    page.get_by_title("Read the files with these rows into tables").click()

    page.get_by_role("button", name="+ Add a step").click()
    dialog = page.locator("#step_dialog")
    dialog.get_by_placeholder("Search steps").fill("reconcile")
    dialog.get_by_role("button", name="Reconcile two tables").click()

    # Picking a table redraws the form: wait for each redraw before the next pick
    busy = page.locator(".htmx-request")
    dialog.locator("select[name=in_left]").select_option("books")
    expect(busy).to_have_count(0)
    dialog.locator("select[name=in_right]").select_option("portal")
    expect(busy).to_have_count(0)
    expect(
        dialog.locator("select[name=p_key_pairs__right] option[value='Inv Number']")
    ).to_be_attached()
    expect(
        dialog.locator("select[name=p_key_pairs__left] option[value='Invoice No']")
    ).to_be_attached()

    # Key columns: one pair is there already
    keys = dialog.locator("select[name=p_key_pairs__left]")
    expect(keys).to_have_count(1)
    keys.select_option("Invoice No")
    dialog.locator("select[name=p_key_pairs__right]").select_option("Inv Number")

    # Columns to reconcile: picking IGST on the left fills IGST on the right by itself
    dialog.locator("select[name=p_amount_pairs__left]").select_option("IGST")
    expect(dialog.locator("select[name=p_amount_pairs__right]")).to_have_value("IGST")
    expect(dialog.get_by_text("IGST-IGST", exact=True)).to_be_visible()

    # A replace row (not needed to match here, but it must post and be kept)
    dialog.get_by_role("button", name="+ Add row").click()
    dialog.locator("input[name=p_replace_values__find]").fill("PVT LTD")

    dialog.locator("input[name=p_tolerance]").fill("1")
    dialog.locator("input[name=output_name]").fill("recon")
    dialog.get_by_role("button", name="Add step").click()

    # The summary card under the result
    expect(page.get_by_role("heading", name="IGST-IGST Reconciliation Summary")).to_be_visible()
    expect(page.get_by_text("Reconciliation method: Sum Value")).to_be_visible()
    expect(page.get_by_text("Matched rows: 2 of 2 Left · 2 of 2 Right")).to_be_visible()
    expect(page.get_by_role("cell", name="INV12").first).to_be_visible()

    with page.expect_download() as download_info:
        page.get_by_role("link", name="⬇ Download reconciliation").click()
    download = download_info.value
    assert download.suggested_filename == "recon reconciliation.xlsx"
    saved = tmp_path / download.suggested_filename
    download.save_as(saved)
    book = openpyxl.load_workbook(saved)
    assert book.sheetnames[0] == "IGST-IGST Summary"
    assert book["IGST-IGST Summary"]["D1"].value == "Sum Value"
