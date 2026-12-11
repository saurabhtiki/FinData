"""Phase 21: a saved workspace, start to end. New workspace "Bank recon" → 🏢 Payments + a bank
file → a Reconcile step → open it again from the list → new version "April" (Payments fills
itself, the bank file waits) → ⟳ Update data with April's file → Update again → ↶ Undo."""

import pytest
from playwright.sync_api import expect

from findata.models import Dataset
from findata.transform.state import registry

from .conftest import (
    confirm_upload,
    create_dataset_from_sample,
    upload_file_to_preview,
    write_csv,
)

PAYMENTS = "Invoice No,Paid on,Amount\nINV-1,2026-12-01,100.50\nINV-2,2026-12-02,20\n"
BANK_MARCH = "Ref,Amount\nINV-1,100.50\nINV-2,20\n"
BANK_APRIL = "Ref,Amount\nINV-1,100.50\nINV-2,20\nINV-3,7\n"
BANK_APRIL_LATE = "Ref,Amount\nINV-1,100.50\nINV-2,20\nINV-3,7\nINV-4,9\n"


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


def add_reconcile_step(page):
    page.get_by_role("button", name="+ Add a step").click()
    dialog = page.locator("#step_dialog")
    dialog.get_by_placeholder("Search steps").fill("reconcile")
    dialog.get_by_role("button", name="Reconcile two tables").click()
    busy = page.locator(".htmx-request")
    dialog.locator("select[name=in_left]").select_option("Payments")
    expect(busy).to_have_count(0)
    dialog.locator("select[name=in_right]").select_option("bank")
    expect(busy).to_have_count(0)
    expect(dialog.locator("select[name=p_key_pairs__right] option[value='Ref']")).to_be_attached()
    dialog.locator("select[name=p_key_pairs__left]").select_option("Invoice No")
    dialog.locator("select[name=p_key_pairs__right]").select_option("Ref")
    dialog.locator("select[name=p_amount_pairs__left]").select_option("Amount")
    expect(dialog.locator("select[name=p_amount_pairs__right]")).to_have_value("Amount")
    dialog.locator("input[name=output_name]").fill("recon")
    dialog.get_by_role("button", name="Add step").click()


def update_with_bank_file(page, path):
    page.get_by_role("link", name="⟳ Update data").click()
    expect(page.get_by_role("heading", name="⟳ Update data")).to_be_visible()
    page.locator("input[type=file]").first.set_input_files(str(path))
    page.get_by_role("button", name="Update data").click()


def test_workspace_month_to_month(acme_page, site, tmp_path):
    page = acme_page
    sample = write_csv(tmp_path, "payments.csv", PAYMENTS)
    create_dataset_from_sample(page, site, sample, "Payments")
    upload_file_to_preview(page, site, Dataset.objects.get(name="Payments").id, sample)
    confirm_upload(page)

    # The Transform Data tab opens on the list of workspaces
    page.goto(f"{site}/findata/")
    page.get_by_role("tab", name="Transform Data").click()
    expect(page.get_by_role("heading", name="Workspaces")).to_be_visible()
    page.get_by_role("button", name="+ New workspace").click()
    page.get_by_placeholder("Name, e.g. Bank recon").fill("Bank recon")
    page.get_by_role("button", name="Create and open").click()
    expect(page.get_by_role("heading", name="Bank recon")).to_be_visible()

    # 🏢 Payments (its list loads when scrolled into view, under the four source cards),
    # then a bank file beside it, then a step
    page.mouse.wheel(0, 600)
    page.get_by_role("checkbox", name="Payments").check()
    page.get_by_role("button", name="Load").click()
    expect(page.get_by_role("cell", name="INV-2").first).to_be_visible()
    page.get_by_text("Add more data").click()
    page.get_by_role("radio", name="📄 File").click()
    page.locator("input[type=file]").first.set_input_files(
        str(write_csv(tmp_path, "bank.csv", BANK_MARCH))
    )
    page.get_by_role("button", name="Upload").first.click()
    expect(page.get_by_role("heading", name="Check your rows")).to_be_visible()
    page.get_by_title("Read the files with these rows into tables").click()
    add_reconcile_step(page)
    expect(page.get_by_text("Matched rows: 2 of 2 Left · 2 of 2 Right")).to_be_visible()
    expect(page.get_by_text("Saved ✓")).to_be_visible()

    # Server memory gone (like a restart): opening it again from the list gives the same work
    registry.discard_all()
    page.get_by_role("link", name="← Workspaces").click()
    page.get_by_role("link", name="Bank recon").first.click()  # Phase 28: the name opens 👁 View
    expect(page.get_by_text("👁 View only")).to_be_visible()
    expect(page.get_by_text("Matched rows: 2 of 2 Left · 2 of 2 Right")).to_be_visible()
    page.get_by_role("link", name="✏️ Switch to edit").click()
    expect(page.get_by_role("button", name="Done editing")).to_be_visible()

    # + New version "April": Payments fills itself, the bank file waits for April's file
    page.get_by_role("button", name="Version 1").click()
    page.get_by_role("button", name="+ New version…").click()
    page.get_by_placeholder("Name, e.g. April").fill("April")
    page.get_by_role("button", name="Make the version").click()
    expect(page.get_by_role("heading", name="⟳ Update data")).to_be_visible()
    expect(page.get_by_text("waiting for data")).to_be_visible()
    page.locator("input[type=file]").first.set_input_files(
        str(write_csv(tmp_path, "bank_april.csv", BANK_APRIL))
    )
    page.get_by_role("button", name="Update data").click()
    expect(page.get_by_text("Data updated.")).to_be_visible()  # once: not also in the host frame
    expect(page.get_by_text("bank: waiting → 3 rows").first).to_be_visible()
    expect(page.get_by_text("Matched rows: 2 of 2 Left · 2 of 3 Right")).to_be_visible()

    # A late bank file: Update again, then ↶ Undo puts April's first file back
    update_with_bank_file(page, write_csv(tmp_path, "bank_late.csv", BANK_APRIL_LATE))
    expect(page.get_by_text("bank: 3 → 4 rows").first).to_be_visible()
    expect(page.get_by_text("Matched rows: 2 of 2 Left · 2 of 4 Right")).to_be_visible()
    page.get_by_role("button", name="↶ Undo last update").click()
    expect(page.get_by_text("The data from before the last update is back.")).to_be_visible()
    expect(page.get_by_text("Matched rows: 2 of 2 Left · 2 of 3 Right")).to_be_visible()

    # The March work is kept, frozen
    page.get_by_role("button", name="April").click()
    page.get_by_role("link", name="Version 1").click()
    expect(page.get_by_text("🧊 Frozen")).to_be_visible()
    expect(page.get_by_text("Matched rows: 2 of 2 Left · 2 of 2 Right")).to_be_visible()
