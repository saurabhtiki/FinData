"""Phase 30: under ACME, Transform Data → 🏢 Company data → tick Sales → ＋ Filter rows →
Region is one of North (picked from the list) → the live count → Load brings North only."""

import pytest
from playwright.sync_api import expect

from findata.models import Dataset

from .conftest import confirm_upload, create_dataset_from_sample, upload_file_to_preview, write_csv

SALES = "Bill,Region,Amount\nS1,North,100\nS2,West,200\nS3,North,50\n"


@pytest.fixture(autouse=True)
def company_transform(settings):
    settings.TRANSFORM_DATA = {
        **settings.TRANSFORM_DATA,
        "SCOPE": "findata.transform_company.scope",
        "HEADER_TEMPLATE": "findata/partials/company_tabs.html",
        "COMPANY_DATA": "findata.transform_company",
        "SOURCES": ("company", "file"),
    }


def test_filter_rows_before_loading(acme_page, site, tmp_path):
    page = acme_page
    sample = write_csv(tmp_path, "sales.csv", SALES)
    create_dataset_from_sample(page, site, sample, "Sales")
    upload_file_to_preview(page, site, Dataset.objects.get(name="Sales").id, sample)
    confirm_upload(page)

    page.goto(f"{site}/findata/")
    page.get_by_role("tab", name="Transform Data").click()
    page.get_by_role("checkbox", name="Sales").check()
    page.get_by_role("button", name="＋ Filter rows").click()
    page.get_by_title("The column to filter on").select_option("Region")

    # the list shows the column's values with their rows, most rows first
    page.get_by_placeholder("Search or type a value").click()
    choices = page.locator("ul.menu a")
    expect(choices.first).to_contain_text("North")
    expect(choices.first).to_contain_text("2")
    choices.filter(has_text="North").click()
    expect(page.get_by_text("≈ 2 rows will load")).to_be_visible()

    page.get_by_role("button", name="Load").click()
    expect(page.get_by_role("cell", name="S3").first).to_be_visible()
    expect(page.get_by_role("cell", name="S2")).to_have_count(0)
    expect(page.get_by_text("company: Sales (1 filter)").first).to_be_attached()
