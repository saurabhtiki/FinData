"""Phase 20: under ACME, the Transform Data tab → 🏢 Company data → tick Payments (no login),
upload a bank file beside it → Reconcile the two."""

import pytest
from playwright.sync_api import expect

from findata.models import Dataset

from .conftest import (
    confirm_upload,
    create_dataset_from_sample,
    upload_file_to_preview,
    write_csv,
)

PAYMENTS = "Invoice No,Paid on,Amount\nINV-1,2026-12-01,100.50\nINV-2,2026-12-02,20\n"
BANK = "Ref,Amount\nINV-1,100.50\nINV-2,20\n"


@pytest.fixture(autouse=True)
def company_transform(settings):
    settings.TRANSFORM_DATA = {
        **settings.TRANSFORM_DATA,
        "SCOPE": "findata.transform_company.scope",
        "HEADER_TEMPLATE": "findata/partials/company_tabs.html",
        "COMPANY_DATA": "findata.transform_company",
        "SOURCES": ("company", "file"),
    }


def test_company_data_and_a_bank_file_reconciled(acme_page, site, tmp_path):
    page = acme_page
    sample = write_csv(tmp_path, "payments.csv", PAYMENTS)
    create_dataset_from_sample(page, site, sample, "Payments")
    upload_file_to_preview(page, site, Dataset.objects.get(name="Payments").id, sample)
    confirm_upload(page)

    page.goto(f"{site}/findata/")
    page.get_by_role("tab", name="Transform Data").click()
    # Company data is the first choice: its list shows by itself
    expect(page.get_by_text("Tick the datasets to work on")).to_be_visible()
    page.get_by_role("checkbox", name="Payments").check()
    page.get_by_role("button", name="Load").click()
    expect(page.get_by_text("Payments").first).to_be_visible()
    expect(page.get_by_role("cell", name="INV-2").first).to_be_visible()

    # A bank file beside it, from the "Add more data" box
    page.get_by_text("Add more data").click()
    page.get_by_role("radio", name="📄 File").click()
    page.locator("input[type=file]").first.set_input_files(
        str(write_csv(tmp_path, "bank.csv", BANK))
    )
    page.get_by_role("button", name="Upload").first.click()
    expect(page.get_by_role("heading", name="Check your rows")).to_be_visible()
    page.get_by_title("Read the files with these rows into tables").click()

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

    expect(page.get_by_text("Matched rows: 2 of 2 Left · 2 of 2 Right")).to_be_visible()
