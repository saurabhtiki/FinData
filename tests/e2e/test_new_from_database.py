"""Phase 8: New dataset → From a database → a SQLite file, seen through a real browser."""

import sqlite3

from playwright.sync_api import expect

from findata.models import Dataset

SHOP = """
CREATE TABLE parties (id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE sales (no TEXT PRIMARY KEY, party_id INTEGER REFERENCES parties (id), day TEXT);
INSERT INTO parties VALUES (1, 'Asha Traders'), (2, 'Bharat Stores');
INSERT INTO sales VALUES ('S1', 1, '2026-04-01'), ('S2', 2, '2026-04-02');
"""


def test_two_linked_tables_from_a_sqlite_file(acme_page, site, tmp_path):
    path = tmp_path / "shop.db"
    connection = sqlite3.connect(path)
    connection.executescript(SHOP)
    connection.close()

    acme_page.goto(f"{site}/findata/new/")
    acme_page.locator("#from-database input[type=file]").set_input_files(str(path))
    acme_page.get_by_role("button", name="Next: tick tables").click()
    expect(acme_page.get_by_role("heading", name="Tick tables from shop.db")).to_be_visible()
    acme_page.get_by_role("button", name="All tables").click()
    acme_page.get_by_role("button", name="Next: review").click()

    expect(acme_page.get_by_role("heading", name="Create 2 datasets from shop.db")).to_be_visible()
    acme_page.locator("input[x-model='guess.name']").first.fill("Customers")
    acme_page.get_by_role("button", name="Create 2 datasets").click()
    expect(acme_page.get_by_role("alert").filter(has_text="Created 2 datasets")).to_be_visible()

    sales = Dataset.objects.get(company_key="acme", name="Sales")
    assert sales.kind == "transaction"
    acme_page.goto(f"{site}/findata/{sales.id}/edit/")
    links_to = acme_page.locator("tbody select").filter(
        has=acme_page.locator("option", has_text="— none —")
    )
    expect(links_to.nth(1).locator("option:checked")).to_contain_text("Customers")
