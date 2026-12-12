"""Phase 13: edit rows on the Data screen, review the edits, confirm, see them in History."""

import re

from playwright.sync_api import expect

from .conftest import CHART_CSV, confirm_upload, define_chart, upload_file_to_preview, write_csv


def test_edit_a_cell_delete_ticked_review_and_confirm(acme_page, site, tmp_path):
    page = acme_page
    dataset = define_chart(page, site, tmp_path)
    upload_file_to_preview(page, site, dataset.id, write_csv(tmp_path, "chart.csv", CHART_CSV))
    confirm_upload(page)

    page.goto(f"{site}/findata/{dataset.id}/")
    page.get_by_label("Edit rows").check()
    expect(page.get_by_role("button", name="+ Add row")).to_be_visible()

    # Edit A1's name in the pop-up form
    body = page.locator("#findata-data tbody")
    body.locator("tr", has_text="Cash").get_by_role("button", name="Edit").click()
    form = page.locator("#findata-row-form")
    name_input = form.locator("input[name=c_account_name]")
    expect(name_input).to_have_value("Cash")
    name_input.fill("Cash box")
    form.get_by_role("button", name="Keep this change").click()
    expect(page.get_by_text("1 change not saved")).to_be_visible()
    expect(body.locator("tr", has_text="Cash").locator(".badge")).to_have_text("edited")

    # Tick Capital: one ticked row offers the Edit form, not "Set a column"
    body.locator("tr", has_text="Capital").locator("input[name=row_tick]").check()
    expect(page.get_by_role("button", name="Set a column…")).to_be_hidden()
    page.get_by_role("button", name="Edit row…").click()
    expect(form.locator("input[name=c_account_name]")).to_have_value("Capital")
    form.get_by_role("button", name="Cancel").click()

    # ...and delete it
    page.once("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="Delete ticked").click()
    expect(page.get_by_text("2 changes not saved")).to_be_visible()

    page.get_by_role("button", name="Review & save").click()
    expect(page.get_by_role("heading", name="Check your edits")).to_be_visible()
    cell = page.locator("#findata-preview tbody td", has_text="Cash box")
    expect(cell).to_have_class(re.compile("bg-warning"))
    confirm_upload(page)
    expect(page.locator("tbody").get_by_text("Screen edits", exact=True).first).to_be_visible()

    page.goto(f"{site}/findata/{dataset.id}/")
    rows = page.locator("#findata-data tbody")
    expect(rows.get_by_text("Cash box", exact=True)).to_be_visible()
    expect(rows.get_by_text("Capital", exact=True)).to_have_count(0)
