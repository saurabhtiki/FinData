"""Phase 22: describe and link the tables of a saved workspace. New workspace → two files
(invoices, lines) → describe Inv_No → link invoices.Inv_No → lines.Inv_No → open the workspace
again: the description and the relationship (with its check) are still there."""

import pytest
from playwright.sync_api import expect

from findata.transform.state import registry

from .conftest import write_csv

INVOICES = "Inv_No,Customer\nINV-1,Asha\nINV-2,Ravi\n"
LINES = "Inv_No,Item,Qty\nINV-1,Pen,2\nINV-1,Ink,1\nINV-2,Pad,5\nINV-9,Cap,1\n"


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


def test_describe_and_link_tables(acme_page, site, tmp_path):
    page = acme_page
    page.goto(f"{site}/findata/")
    page.get_by_role("tab", name="Transform Data").click()
    page.get_by_role("button", name="+ New workspace").click()
    page.get_by_placeholder("Name, e.g. Bank recon").fill("Invoices")
    page.get_by_role("button", name="Create and open").click()
    expect(page.get_by_role("heading", name="Invoices")).to_be_visible()

    # Two files at once: invoices and their lines
    page.get_by_role("radio", name="File").first.click()
    page.locator("input[type=file]").first.set_input_files(
        [
            str(write_csv(tmp_path, "invoices.csv", INVOICES)),
            str(write_csv(tmp_path, "lines.csv", LINES)),
        ]
    )
    page.get_by_role("button", name="Upload").first.click()
    expect(page.get_by_role("heading", name="Check your rows")).to_be_visible()
    page.get_by_title("Read the files with these rows into tables").click()
    expect(page.get_by_role("tab", name="Relationships")).to_be_visible()

    # Column descriptions: kept as you type
    page.get_by_role("tab", name="Column descriptions").click()
    page.get_by_role("link", name="invoices").click()
    page.get_by_label("Description of Inv_No").fill("Invoice number, one per bill")
    expect(page.get_by_text("Saved ✓")).to_be_visible()

    # Relationships: invoices.Inv_No → lines.Inv_No, checked on the tables
    page.get_by_role("tab", name="Relationships").click()
    page.get_by_label("Parent table").select_option("invoices")
    page.get_by_label("Parent column").select_option("Inv_No")
    page.get_by_label("Child table").select_option("lines")
    page.get_by_label("Child column").select_option("Inv_No")
    page.get_by_role("button", name="Add", exact=True).click()
    expect(page.get_by_text("✓ Parent column is unique")).to_be_visible()
    expect(page.get_by_text("⚠ 1 child row has no parent")).to_be_visible()  # INV-9

    # Server memory gone (like a restart): open the workspace again from the list
    registry.discard_all()
    page.get_by_role("link", name="← Workspaces").click()
    page.get_by_role("link", name="Invoices").first.click()
    page.get_by_role("tab", name="Relationships").click()
    expect(page.get_by_text("⚠ 1 child row has no parent")).to_be_visible()
    page.get_by_role("tab", name="Column descriptions").click()
    page.get_by_role("link", name="invoices").click()
    expect(page.get_by_label("Description of Inv_No")).to_have_value("Invoice number, one per bill")
