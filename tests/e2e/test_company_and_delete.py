"""Phase 7B: company isolation, deleting a dataset, and the row search, seen through a real browser."""

from django.db import connection
from playwright.sync_api import expect

from findata.company import schema_for
from findata.models import Dataset

from .conftest import (
    CHART_CSV,
    confirm_upload,
    define_chart,
    link_sales_to_chart,
    pick_company,
    upload_file_to_preview,
    write_csv,
)


def open_dataset_menu(page, dataset_name):
    page.get_by_role("button", name=f"More actions for {dataset_name}").click()


def test_company_cannot_see_another_companys_data(acme_page, site, tmp_path):
    chart = define_chart(acme_page, site, tmp_path)
    upload_file_to_preview(acme_page, site, chart.id, write_csv(tmp_path, "chart.csv", CHART_CSV))
    confirm_upload(acme_page)

    pick_company(acme_page, site, "Globex Pvt Ltd")
    acme_page.goto(f"{site}/findata/")
    expect(acme_page.get_by_role("heading", name="Datasets")).to_be_visible()
    expect(acme_page.get_by_label("Company").locator("option:checked")).to_have_text(
        "Globex Pvt Ltd"
    )
    expect(acme_page.get_by_role("link", name="Chart of Accounts")).to_have_count(0)

    pick_company(acme_page, site, "ACME Ltd")
    acme_page.goto(f"{site}/findata/{chart.id}/")
    body = acme_page.locator("tbody")
    for account_name in ("Cash", "Bank", "Capital"):
        expect(body.get_by_text(account_name, exact=True)).to_be_visible()


def test_delete_dataset_cancel_keeps_it_and_delete_removes_it(acme_page, site, tmp_path):
    chart = define_chart(acme_page, site, tmp_path)
    table_name = chart.table_name
    acme_page.goto(f"{site}/findata/")
    chart_link = acme_page.get_by_role("link", name="Chart of Accounts", exact=True)

    open_dataset_menu(acme_page, "Chart of Accounts")
    acme_page.get_by_role("button", name="Delete…").click()
    dialog = acme_page.locator("#findata-delete")
    expect(dialog.get_by_role("heading", name="Delete Chart of Accounts?")).to_be_visible()
    dialog.get_by_role("button", name="Cancel").click()
    expect(dialog).to_be_hidden()
    expect(chart_link).to_be_visible()

    open_dataset_menu(acme_page, "Chart of Accounts")
    acme_page.get_by_role("button", name="Delete…").click()
    dialog.get_by_role("button", name="Delete", exact=True).click()
    expect(
        acme_page.get_by_role("alert").filter(has_text="Deleted Chart of Accounts")
    ).to_be_visible()
    expect(chart_link).to_have_count(0)
    assert not Dataset.objects.filter(name="Chart of Accounts").exists()
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM information_schema.tables WHERE table_schema = %s AND table_name = %s",
            [schema_for("acme"), table_name],
        )
        assert cursor.fetchone()[0] == 0


def test_dataset_that_others_link_to_cannot_be_deleted(acme_page, site, tmp_path):
    chart = define_chart(acme_page, site, tmp_path)
    link_sales_to_chart(acme_page, site, tmp_path)

    acme_page.goto(f"{site}/findata/")
    open_dataset_menu(acme_page, "Chart of Accounts")
    menu = acme_page.locator(f"#findata-menu-{chart.id}")
    expect(menu.get_by_text("Delete (linked)")).to_have_attribute(
        "title", "Can't delete: Sales link(s) to it"
    )
    expect(menu.get_by_role("button", name="Delete…")).to_have_count(0)


def test_row_search_narrows_and_clears(acme_page, site, tmp_path):
    chart = define_chart(acme_page, site, tmp_path)
    upload_file_to_preview(acme_page, site, chart.id, write_csv(tmp_path, "chart.csv", CHART_CSV))
    confirm_upload(acme_page)

    acme_page.goto(f"{site}/findata/{chart.id}/")
    body = acme_page.locator("tbody")
    search_box = acme_page.get_by_label("Find a row")

    search_box.fill("Cash")
    expect(body.get_by_text("Cash", exact=True)).to_be_visible()
    expect(body.get_by_text("Bank", exact=True)).to_have_count(0)
    expect(body.get_by_text("Capital", exact=True)).to_have_count(0)

    search_box.fill("")
    for account_name in ("Cash", "Bank", "Capital"):
        expect(body.get_by_text(account_name, exact=True)).to_be_visible()
