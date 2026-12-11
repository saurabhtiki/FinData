"""Phase 28 in a real browser: name an Excel sheet "Sales" while loading it, a flag rule's rows
in the Errors & flags tables, then Done editing → 👁 View (no Remove) → ✏️ Switch to edit."""

import io
import re

import openpyxl
import pytest
from playwright.sync_api import expect

from findata.transform.state import registry


@pytest.fixture(autouse=True)
def workspaces_on(settings, tmp_path):
    settings.TRANSFORM_DATA = {
        **settings.TRANSFORM_DATA,
        "SCOPE": "findata.transform_company.scope",
        "HEADER_TEMPLATE": "findata/partials/company_tabs.html",
        "COMPANY_DATA": "findata.transform_company",
        "WORKSPACES": "findata.transform_workspaces",
        "SOURCES": ("company", "file", "sql", "api"),
    }
    settings.FINDATA = {**settings.FINDATA, "WORKSPACE_DIR": tmp_path / "workspaces"}
    registry.discard_all()
    yield
    registry.discard_all()


def excel_file(tmp_path):
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Sheet1"
    for row in [["Invoice", "Region", "Sales"], ["INV-1", "North", 1200], ["INV-2", "South", 700],
                ["INV-3", "Mumbai", 650]]:  # fmt: skip
        sheet.append(row)
    path = tmp_path / "FILE.xlsx"
    buffer = io.BytesIO()
    book.save(buffer)
    path.write_bytes(buffer.getvalue())
    return path


def test_name_a_sheet_see_rule_rows_and_view_only(acme_page, site, tmp_path):
    page = acme_page
    page.set_viewport_size({"width": 1400, "height": 900})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(f"{site}/findata/")
    page.get_by_role("tab", name="Transform Data").click()
    page.get_by_role("button", name="+ New workspace").click()
    page.get_by_placeholder("Name, e.g. Bank recon").fill("Monthly")
    page.get_by_role("button", name="Create and open").click()

    # Load the Excel file as "Sales", not "FILE"
    page.get_by_role("radio", name="File").first.click()
    page.locator("input[type=file]").first.set_input_files(str(excel_file(tmp_path)))
    page.get_by_role("button", name="Upload").first.click()
    name_box = page.get_by_label("Table name for FILE.xlsx › Sheet1")
    expect(name_box).to_have_value("FILE")
    name_box.fill("Sales")
    page.get_by_title("Read the files with these rows into tables").click()
    expect(page.get_by_text("Saved ✓")).to_be_visible()
    expect(page.get_by_title(re.compile(r"^Show “Sales”"))).to_be_visible()

    # A flag rule: its rows in the All table, then its own table with the row's columns
    page.get_by_role("tab", name="Errors & flags").click()
    page.get_by_role("link", name="+ New rule on Sales").click()
    page.get_by_role("tab", name="💰 Amounts that stand out").click()
    page.locator("a.card", has_text="Finds rows where a number is below").click()
    form = page.locator("#rule-check-form")
    form.locator("select[name=column]").select_option("Sales")
    form.locator("input[name=limit]").fill("1000")
    form.get_by_role("button", name="Preview").click()
    preview = page.locator("#rule-preview")
    expect(preview).to_contain_text("2 rows found in 3 rows")
    preview.get_by_label("Flag").check()
    preview.get_by_role("button", name="Save rule").click()
    panel = page.locator("#rules-panel")
    expect(panel.get_by_text("2 flag rows")).to_be_visible()
    panel.get_by_placeholder("Find a row, e.g. Mumbai").fill("650")
    expect(panel.get_by_text("Sales is 700 (below 1,000)")).to_have_count(0)
    expect(panel.get_by_text("Sales is 650 (below 1,000)")).to_be_visible()
    panel.get_by_role("tab", name="Rules (1)").click()
    expect(panel.get_by_role("button", name="Remove")).to_be_visible()
    panel.get_by_role("link", name="Sales below 1,000").click()
    expect(panel.get_by_role("columnheader", name=re.compile("^Region"))).to_be_visible()
    expect(panel.get_by_role("cell", name="Mumbai")).to_be_visible()
    panel.get_by_role("button", name="← Rules").click()  # and back again
    expect(panel.get_by_role("link", name="Sales below 1,000")).to_be_visible()

    # Done editing → 👁 View: the same tables, nothing to remove; ✏️ Switch to edit
    page.get_by_role("button", name="Done editing").click()
    expect(page.get_by_text("👁 View only")).to_be_visible()
    page.get_by_role("tab", name="Errors & flags").click()
    panel.get_by_role("tab", name="Rules (1)").click()
    expect(panel.get_by_role("link", name="Sales below 1,000")).to_be_visible()
    expect(panel.get_by_role("button", name="Remove")).to_have_count(0)
    page.get_by_role("link", name="✏️ Switch to edit").click()
    expect(page.get_by_role("button", name="Done editing")).to_be_visible()

    # The list: the name opens View, ✏️ Edit opens to work
    page.get_by_role("link", name="← Workspaces").click()
    expect(page.get_by_role("link", name="👁 View")).to_be_visible()
    expect(page.get_by_role("link", name="✏️ Edit")).to_be_visible()
    assert not errors, errors
