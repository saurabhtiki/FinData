"""Phase 7A: the main path a user walks, seen through a real browser."""

import re

from playwright.sync_api import expect

from .conftest import (
    CHART_CSV,
    confirm_upload,
    define_chart,
    link_sales_to_chart,
    undo_upload,
    upload_file_to_preview,
    write_csv,
)


def test_define_upload_preview_confirm_shows_rows(acme_page, site, tmp_path):
    dataset = define_chart(acme_page, site, tmp_path)
    data_file = write_csv(tmp_path, "chart.csv", CHART_CSV)

    upload_file_to_preview(acme_page, site, dataset.id, data_file)
    expect(acme_page.get_by_role("heading", name="Check before saving")).to_be_visible()
    new_box = acme_page.locator(".stat", has_text="New")
    expect(new_box.locator(".stat-value")).to_have_text("3")

    confirm_upload(acme_page)

    acme_page.goto(f"{site}/findata/{dataset.id}/")
    body = acme_page.locator("tbody")
    expect(body.get_by_text("Cash", exact=True)).to_be_visible()
    expect(body.get_by_text("Bank", exact=True)).to_be_visible()
    expect(body.get_by_text("Capital", exact=True)).to_be_visible()


def test_undo_removes_the_uploaded_rows(acme_page, site, tmp_path):
    dataset = define_chart(acme_page, site, tmp_path)
    data_file = write_csv(tmp_path, "chart.csv", CHART_CSV)
    upload_file_to_preview(acme_page, site, dataset.id, data_file)
    confirm_upload(acme_page)

    acme_page.goto(f"{site}/findata/{dataset.id}/history/")
    acme_page.get_by_role("link", name="Undo", exact=True).click()
    expect(acme_page.get_by_role("heading", name=re.compile("Undo chart.csv"))).to_be_visible()
    undo_upload(acme_page)

    acme_page.goto(f"{site}/findata/{dataset.id}/")
    expect(acme_page.get_by_text("No rows yet.")).to_be_visible()


def test_broken_link_is_blocked_with_a_clear_message(acme_page, site, tmp_path):
    chart = define_chart(acme_page, site, tmp_path)
    sales = link_sales_to_chart(acme_page, site, tmp_path)

    chart_file = write_csv(tmp_path, "chart.csv", CHART_CSV)
    upload_file_to_preview(acme_page, site, chart.id, chart_file)
    confirm_upload(acme_page)

    bad_sales = write_csv(
        tmp_path,
        "sales.csv",
        "Voucher no,Line no,Voucher date,Account code,Amount\nV9,1,2026-04-02,4010,99.00\n",
    )
    upload_file_to_preview(acme_page, site, sales.id, bad_sales)

    expect(acme_page.get_by_role("heading", name=re.compile("can't be saved yet"))).to_be_visible()
    expect(acme_page.get_by_text("is not in Chart of Accounts")).to_be_visible()
    expect(acme_page.get_by_text("Upload Chart of Accounts first.")).to_be_visible()
    expect(acme_page.get_by_role("button", name="Confirm")).to_have_count(0)


def test_click_the_header_row_and_fix_odd_values(acme_page, site, tmp_path):
    """Phase 11: Transform Data's row picker and odd-values look on a plain upload."""
    page = acme_page
    dataset = define_chart(page, site, tmp_path)
    titled = "Chart export April,,,\n" + CHART_CSV + "A4,Loan,Liabilities,N/A\nTotal,,,5100.50\n"
    data_file = write_csv(tmp_path, "april.csv", titled)
    page.goto(f"{site}/findata/{dataset.id}/upload/")
    page.locator("input[name=file]").first.set_input_files(str(data_file))
    page.get_by_role("button", name="Next: match columns").click()
    expect(page.get_by_role("heading", name="Check rows")).to_be_visible()
    page.get_by_title("Click to use row 2 as the column names").click()
    page.locator("input[name=bottom_0]").fill("1")
    expect(page.locator("tr", has_text="Total").first).to_have_class(re.compile("line-through"))
    page.get_by_role("button", name="Next: match columns").click()
    page.get_by_role("button", name="Next: preview").click()
    expect(page.get_by_text("Mostly numbers, but these values are not:")).to_be_visible()
    expect(page.get_by_text("×1")).to_be_visible()
    page.get_by_label("Make them 0").check()
    page.get_by_role("button", name="Next: preview").click()
    expect(page.get_by_role("heading", name="Check before saving")).to_be_visible()
    expect(page.locator(".stat", has_text="New").locator(".stat-value")).to_have_text("4")


def test_preview_shows_every_row_with_the_change_in_yellow(acme_page, site, tmp_path):
    """Phase 12: one change → the preview opens on Changed with old → new; All lists every row."""
    page = acme_page
    dataset = define_chart(page, site, tmp_path)
    upload_file_to_preview(page, site, dataset.id, write_csv(tmp_path, "chart.csv", CHART_CSV))
    confirm_upload(page)

    changed_csv = CHART_CSV.replace("A1,Cash,", "A1,Cash box,")
    upload_file_to_preview(page, site, dataset.id, write_csv(tmp_path, "may.csv", changed_csv))
    table = page.locator("#findata-preview tbody")
    expect(table.locator("tr")).to_have_count(1)
    cell = table.locator("td", has_text="Cash box")
    expect(cell).to_have_class(re.compile("bg-warning"))
    expect(cell.locator(".line-through")).to_have_text("Cash")
    expect(cell).to_have_attribute("title", "was Cash, now Cash box")

    page.locator("#findata-preview-views").get_by_role("link", name=re.compile("^All")).click()
    expect(table.locator("tr")).to_have_count(3)
    expect(table.locator("tr", has_text="Bank").locator(".badge")).to_have_text("Unchanged")

    header = page.locator("#findata-preview thead")
    opening = header.locator("a.sort-button", has_text="Opening Balance")
    expect(opening).to_be_visible()
    page.get_by_label("Only changed columns").check()
    expect(opening).to_have_count(0)
    expect(table.locator("tr")).to_have_count(3)

    confirm_upload(page)
