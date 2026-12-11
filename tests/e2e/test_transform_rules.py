"""Phase 17: a flag rule on a Transform table, the Errors & flags card, and the Flags sheet."""

import os
import re

import openpyxl
from playwright.sync_api import expect

from .conftest import write_csv

SHOTS = os.environ.get("FINDATA_SHOTS", "")
SALES = (
    "Invoice,Region,Sales,Cost\nINV-1,North,1200,800\nINV-2,South,2500,1900\nINV-3,North,700,650\n"
)


def shot(page, name):
    if SHOTS:
        page.screenshot(path=os.path.join(SHOTS, f"{name}.png"), full_page=True)


def test_a_check_rule_on_a_table_shows_its_rows_and_downloads_a_flags_sheet(page, site, tmp_path):
    page.set_viewport_size({"width": 1400, "height": 900})
    page.goto(f"{site}/transform/")
    page.locator("input[type=file]").first.set_input_files(
        str(write_csv(tmp_path, "sales.csv", SALES))
    )
    page.get_by_role("button", name="Upload").first.click()
    page.get_by_title("Read the files with these rows into tables").click()
    page.get_by_role("tab", name="Errors & flags").click()  # the rules have their own tab
    expect(page.get_by_text("No rules yet.")).to_be_visible()
    shot(page, "t1-card-empty")

    page.get_by_role("link", name="+ New rule on sales").click()
    page.get_by_role("tab", name="💰 Amounts that stand out").click()
    page.locator("a.card", has_text="Finds rows where a number is below").click()
    expect(page.get_by_role("heading", name="1 · Limit")).to_be_visible()
    form = page.locator("#rule-check-form")
    form.locator("select[name=column]").select_option("Sales")
    form.locator("input[name=limit]").fill("1000")
    form.get_by_role("button", name="Preview").click()
    preview = page.locator("#rule-preview")
    expect(preview.get_by_text("in 3 rows")).to_be_visible()
    preview.get_by_label("Flag").check()
    shot(page, "t2-new-rule")
    preview.get_by_role("button", name="Save rule").click()

    expect(page.get_by_role("alert").filter(has_text="Added the flag rule").first).to_be_visible()
    card = page.locator("#transform-rules")  # Phase 28: tables, not cards
    expect(card.get_by_text("Sales is 700 (below 1,000)").first).to_be_visible()  # All found rows
    card.get_by_role("tab", name="Rules (1)").click()
    card.get_by_role("link", name="Sales below 1,000").click()
    expect(card.get_by_role("columnheader", name=re.compile("^Region"))).to_be_visible()
    expect(card.get_by_role("cell", name="North").first).to_be_visible()
    shot(page, "t3-card")

    page.get_by_role("button", name="Download", exact=True).click()
    dialog = page.locator("#download_dialog")
    expect(dialog.get_by_label("Flags sheet")).to_be_checked()
    with page.expect_download() as download:
        dialog.get_by_role("button", name="Download").click()
    with open(download.value.path(), "rb") as handle:  # the saved file has no .xlsx ending
        book = openpyxl.load_workbook(handle)
    assert "Flags" in book.sheetnames and book["Flags"]["C2"].value == 3
