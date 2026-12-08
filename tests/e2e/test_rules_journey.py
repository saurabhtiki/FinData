"""Make an error rule with a check (named at the top), see what it finds, save it."""

import os

from playwright.sync_api import expect

from .conftest import CHART_CSV, confirm_upload, define_chart, upload_file_to_preview, write_csv

SHOTS = os.environ.get("FINDATA_SHOTS", "")  # a folder: save screenshots there to look at


def shot(page, name):
    if SHOTS:
        page.screenshot(path=os.path.join(SHOTS, f"{name}.png"), full_page=True)


def test_make_a_limit_rule_preview_and_save(acme_page, site, tmp_path):
    page = acme_page
    page.set_viewport_size({"width": 1400, "height": 900})
    dataset = define_chart(page, site, tmp_path)
    upload_file_to_preview(
        page,
        site,
        dataset.id,
        write_csv(tmp_path, "chart.csv", CHART_CSV + "A4,Loan,Liability,-50\n"),
    )
    confirm_upload(page)

    page.goto(f"{site}/findata/{dataset.id}/rules/")
    shot(page, "1-rules-empty")
    page.get_by_role("link", name="+ New rule").click()
    shot(page, "1b-check-picker")
    page.get_by_role("tab", name="💰 Amounts that stand out").click()
    page.locator("a.card", has_text="Finds rows where a number is below").click()
    expect(page.get_by_role("heading", name="1 · Limit")).to_be_visible()
    form = page.locator("#rule-check-form")
    form.locator("select[name=column]").select_option(label="Opening Balance")
    form.get_by_role("button", name="+ Add a test").click()  # an "Only rows where" line
    form.locator("select[name=filter_column]").select_option(label="Opening Balance")
    form.locator("select[name=filter_op]").select_option(label="is less than")
    form.locator("input[name=filter_value]").fill("1")
    form.get_by_role("button", name="Preview").click()
    preview = page.locator("#rule-preview")
    expect(preview.get_by_text("A4")).to_be_visible()
    expect(page.locator("#rule-name")).to_have_value("Opening Balance below 0")  # suggested
    shot(page, "2-new-rule-preview")
    preview.get_by_role("button", name="Save rule").click()

    expect(
        page.get_by_role("alert").filter(has_text="Saved “Opening Balance below 0”")
    ).to_be_visible()
    expect(
        page.locator("#findata-findings tbody").get_by_role("cell", name="A4").first
    ).to_be_visible()
    shot(page, "3-rule-detail")

    row = page.locator("#findata-findings tbody tr", has_text="A4")
    expect(row.get_by_role("cell", name="Opening Balance below 0")).to_be_visible()  # Rule column
    expect(row.get_by_role("button", name="Waive")).to_have_count(0)

    page.goto(f"{site}/findata/{dataset.id}/rules/")
    expect(page.get_by_role("link", name="Opening Balance below 0")).to_be_visible()
    shot(page, "4-rules-list")
