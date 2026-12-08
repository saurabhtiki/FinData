"""The check form as in My Insights: the Should equal box (starters, chips, live check, IF builder)
and the filter box with "Any one of these"."""

import os

from playwright.sync_api import expect

from .conftest import CHART_CSV, confirm_upload, define_chart, upload_file_to_preview, write_csv

SHOTS = os.environ.get("FINDATA_SHOTS", "")  # a folder: save screenshots there to look at


def shot(page, name):
    if SHOTS:
        page.screenshot(path=os.path.join(SHOTS, f"{name}.png"), full_page=True)


def test_should_equal_box_and_any_one_of_these(acme_page, site, tmp_path):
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

    # Wrong calculation: a starter, then column chips fill its [blanks]; the box checks as you type.
    page.goto(f"{site}/findata/{dataset.id}/rules/new/?check=calculation")
    form = page.locator("#rule-check-form")
    form.locator("select[name=check_column]").select_option(label="Opening Balance")
    box = form.locator("textarea[name=expected]")
    form.get_by_role("button", name="A + B", exact=True).click()
    expect(box).to_have_value("[A?] + [B?]")
    chip = form.get_by_role("button", name="Opening Balance", exact=False).first
    chip.click()
    chip.click()
    expect(box).to_have_value("[Opening Balance] + [Opening Balance]")
    expect(form.get_by_text("✓ Looks good — gives a number")).to_be_visible()
    box.fill("[Opening Balance] +")
    expect(form.get_by_text("✗")).to_be_visible()

    # The IF builder writes the formula from clicks.
    box.fill("")
    form.get_by_text("IF / Else if — build by clicking").click()
    builder = form.locator("details", has_text="IF / Else if")
    builder.get_by_label("Column").select_option(label="Group")
    builder.get_by_label("Value").fill("Assets")
    builder.get_by_label("Result").fill("1")
    builder.get_by_label("Else").fill("0")
    builder.get_by_role("button", name="Insert").click()
    expect(box).to_have_value('IF([Group] = "Assets", 1, 0)')
    shot(page, "6-should-equal-box")

    # Custom filter: Opening Balance below 1 OR Group is one of Equity, Liability.
    page.goto(f"{site}/findata/{dataset.id}/rules/new/?check=custom")
    form = page.locator("#rule-check-form")
    first = form.locator("li").first
    first.locator("select[name=filter_column]").select_option(label="Opening Balance")
    first.locator("select[name=filter_op]").select_option(label="is between")
    first.locator("input[name=filter_value]").fill("-100")
    first.locator("input[name=filter_value2]").fill("200")
    form.get_by_role("button", name="+ Add a test").last.click()  # into "Any one of these"
    form.get_by_role("button", name="+ Add a test").last.click()
    anyone = form.locator("li").filter(has=page.locator("input[name=filter_group][value=any]"))
    expect(anyone).to_have_count(2)
    anyone.nth(0).locator("select[name=filter_column]").select_option(label="Group")
    anyone.nth(0).locator("select[name=filter_op]").select_option(label="is one of")
    anyone.nth(0).locator("input[name=filter_value]").fill("equity, Liability")
    anyone.nth(1).locator("select[name=filter_column]").select_option(label="Account Code")
    anyone.nth(1).locator("select[name=filter_op]").select_option(label="starts with")
    anyone.nth(1).locator("input[name=filter_value]").fill("A1")
    page.locator("#rule-name").fill("Small or not assets")
    form.get_by_role("button", name="Preview").click()
    preview = page.locator("#rule-preview")
    expect(preview.get_by_text("3 rows found")).to_be_visible()  # A1 (100), A3 and A4
    shot(page, "7-any-one-of-these")
    preview.get_by_role("button", name="Save rule").click()
    expect(page.get_by_role("alert").filter(has_text="Saved “Small or not assets”")).to_be_visible()
    expect(page.locator("#findata-findings thead")).to_contain_text("Rule")
