"""Phase 18: pick a check from the picker that reads other data (Missing match), preview, save,
then see the finding clear by itself when that other data gets the missing row."""

from playwright.sync_api import expect

from findata.models import Dataset, Finding

from .conftest import (
    CHART_CSV,
    confirm_upload,
    create_dataset_from_sample,
    define_chart,
    upload_file_to_preview,
    write_csv,
)
from .test_rules_journey import shot

SALES_CSV = (
    "Voucher no,Line no,Voucher date,Account code,Amount\n"
    "V1,1,2026-04-01,A1,10.00\n"
    "V2,1,2026-04-02,A9,20.00\n"
)


def test_missing_match_reads_other_data_and_reruns_when_it_changes(acme_page, site, tmp_path):
    page = acme_page
    page.set_viewport_size({"width": 1400, "height": 900})
    chart = define_chart(page, site, tmp_path)
    upload_file_to_preview(page, site, chart.id, write_csv(tmp_path, "chart.csv", CHART_CSV))
    confirm_upload(page)
    create_dataset_from_sample(page, site, write_csv(tmp_path, "s.csv", SALES_CSV), "Sales")
    sales = Dataset.objects.get(name="Sales")
    upload_file_to_preview(page, site, sales.id, write_csv(tmp_path, "sales.csv", SALES_CSV))
    confirm_upload(page)

    # The picker: search finds the check by a word from its example.
    page.goto(f"{site}/findata/{sales.id}/rules/new/")
    page.get_by_placeholder("Search checks").fill("vendor list")
    page.locator("a.card", has_text="Missing match in other data").click()
    expect(page.get_by_role("heading", name="1 · Missing match in other data")).to_be_visible()

    # Picking the other data reloads the form with its columns.
    form = page.locator("#rule-check-form")
    form.locator("select[name=other]").select_option(label="Chart of Accounts")
    expect(form.locator("select[name=match_other]").first).to_be_visible()
    form.locator("select[name=match_main]").first.select_option(label="Account code")
    form.locator("select[name=match_other]").first.select_option(label="Account Code")
    shot(page, "5-missing-match-form")
    form.get_by_role("button", name="Preview").click()
    preview = page.locator("#rule-preview")
    expect(preview.get_by_text("No match in Chart of Accounts for Account code A9")).to_be_visible()
    page.locator("#rule-name").fill("Unknown account")
    preview.get_by_role("button", name="Save rule").click()
    expect(page.get_by_role("alert").filter(has_text="Saved “Unknown account”")).to_be_visible()
    expect(
        page.locator("#findata-findings tbody").get_by_role("cell", name="V2", exact=True).first
    ).to_be_visible()
    # the found row's own columns show as columns of the table
    expect(page.locator("#findata-findings thead")).to_contain_text("Account code")
    expect(page.locator("#findata-findings tbody")).to_contain_text("A9")
    shot(page, "6-missing-match-saved")

    # A9 arrives in Chart of Accounts: the Sales rule runs again and the finding clears.
    with_a9 = write_csv(tmp_path, "chart2.csv", CHART_CSV + "A9,Suspense,Assets,0\n")
    upload_file_to_preview(page, site, chart.id, with_a9)
    confirm_upload(page)
    assert list(Finding.objects.values_list("row_key", "status")) == [("V2", Finding.CLEARED)]
