"""Browser tests (Playwright). Run on purpose: uv run pytest -m e2e   (add --headed to watch).

A real test server runs on the throw-away test database. Each company has its own Postgres
schema (co_acme ...), which the normal database clean-up does not drop, so we drop them here.
"""

import pytest
from django.db import connection
from playwright.sync_api import expect
from psycopg import sql

from demo.hooks import COMPANIES
from findata.company import schema_for
from findata.models import Dataset


def pytest_collection_modifyitems(config, items):
    browser_tests = [i for i in items if "e2e" in str(i.fspath).replace("\\", "/")]
    for item in browser_tests:
        item.add_marker(pytest.mark.e2e)
    if (
        browser_tests
    ):  # only when browser tests are collected: keep a screenshot + trace of failures
        config.option.screenshot = "only-on-failure"
        config.option.tracing = "retain-on-failure"


@pytest.fixture(scope="session", autouse=True)
def allow_orm_beside_playwright():
    """Playwright's sync API runs inside an event loop, where Django refuses plain database
    calls from the test body. These tests run one at a time, so this is safe. It is switched on
    when the first browser test starts and off after the last one, so the normal tests that run
    before are not affected. (Session scope: Django's own database clean-up also needs it.)"""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("DJANGO_ALLOW_ASYNC_UNSAFE", "true")
        yield


@pytest.fixture(autouse=True)
def clean_company_schemas(transactional_db):
    yield
    with connection.cursor() as cursor:
        for key in COMPANIES:
            cursor.execute(
                sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema_for(key)))
            )


@pytest.fixture(autouse=True)
def upload_folder(settings, tmp_path):
    settings.FINDATA = {**settings.FINDATA, "UPLOAD_DIR": str(tmp_path / "uploads")}


@pytest.fixture
def site(live_server):
    return live_server.url


@pytest.fixture
def acme_page(page, site):
    """A browser page already working on ACME, like a user who picked it from the dropdown."""
    pick_company(page, site, "ACME Ltd")
    return page


def pick_company(page, site, company_name):
    page.goto(f"{site}/findata/")
    with page.expect_navigation():
        page.get_by_label("Company").select_option(label=company_name)
    expect(page.get_by_label("Company").locator("option:checked")).to_have_text(company_name)


def write_csv(tmp_path, file_name, text):
    path = tmp_path / file_name
    path.write_text(text, encoding="utf-8")
    return path


def create_dataset_from_sample(page, site, sample_path, dataset_name):
    """New dataset → From a sample file → keep the guessed columns → Create dataset."""
    page.goto(f"{site}/findata/new/")
    page.locator("input[name=sample]").set_input_files(str(sample_path))
    page.get_by_role("button", name="Read the file").click()
    page.get_by_placeholder("e.g. Chart of Accounts").fill(dataset_name)
    page.get_by_role("button", name="Create dataset").click()
    page.get_by_text(f"Created {dataset_name}").wait_for()


def upload_file_to_preview(page, site, dataset_id, file_path):
    """Upload screen → check rows (accept the guess) → match columns (accept the guesses) → preview."""
    page.goto(f"{site}/findata/{dataset_id}/upload/")
    page.locator("input[name=file]").first.set_input_files(str(file_path))
    page.get_by_role("button", name="Next: match columns").click()
    expect(page.get_by_role("heading", name="Check rows")).to_be_visible()
    page.get_by_role("button", name="Next: match columns").click()
    page.get_by_role("button", name="Next: preview").click()


def confirm_upload(page):
    """Press Confirm and wait until the save is finished (the History page says "Saved into")."""
    page.get_by_role("button", name="Confirm").click()
    expect(page.get_by_role("alert").filter(has_text="Saved into")).to_be_visible()


def undo_upload(page):
    """On the Undo screen: press the button and wait for the "Undone" message."""
    page.get_by_role("button", name="Undo this upload").click()
    expect(page.get_by_role("alert").filter(has_text="Undone:")).to_be_visible()


def link_column_to_dataset(page, column_label, target_option):
    """On the dataset editor: set the "Links to" of the column with this label, then save."""
    rows = page.locator("tbody tr")
    for index in range(rows.count()):
        row = rows.nth(index)
        if row.get_by_placeholder("e.g. Ledger Name").input_value() == column_label:
            links_to = row.locator("select").filter(has=page.locator("option", has_text="— none —"))
            links_to.select_option(label=target_option)
            return
    raise AssertionError(f"No column called {column_label!r} on the editor screen")


CHART_CSV = (
    "Account Code,Account Name,Group,Opening Balance\n"
    "A1,Cash,Assets,100\n"
    "A2,Bank,Assets,5000.50\n"
    "A3,Capital,Equity,0\n"
)


def define_chart(page, site, tmp_path):
    sample = write_csv(tmp_path, "chart_sample.csv", CHART_CSV)
    create_dataset_from_sample(page, site, sample, "Chart of Accounts")
    return Dataset.objects.get(name="Chart of Accounts")


def link_sales_to_chart(page, site, tmp_path):
    """Define Sales from a sample and link its Account code to Chart of Accounts."""
    sales_sample = write_csv(
        tmp_path,
        "sales_sample.csv",
        "Voucher no,Line no,Voucher date,Account code,Amount\nV1,1,2026-04-01,A1,10.00\n",
    )
    create_dataset_from_sample(page, site, sales_sample, "Sales")
    sales = Dataset.objects.get(name="Sales")
    # Link Sales.Account code → Chart of Accounts (the step the screen offers on the editor).
    page.goto(f"{site}/findata/{sales.id}/edit/")
    link_column_to_dataset(page, "Account code", "Chart of Accounts (Account Code)")
    page.get_by_role("button", name="Save changes").click()
    page.get_by_text("Saved changes to Sales").wait_for()
    return sales
