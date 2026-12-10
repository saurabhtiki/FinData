"""Phase 23: on the Dates page, tick two dates, Delete ticked, confirm, then one Undo."""

from playwright.sync_api import expect

from tests.conftest import col, define, sql

from .conftest import undo_upload


def saved_days():
    return [
        row[0] for row in sql("SELECT DISTINCT _as_of_date::text FROM co_acme.stock ORDER BY 1")
    ]


def test_tick_two_dates_delete_them_and_undo(acme_page, site):
    page = acme_page
    report = define(
        "acme",
        {"name": "Stock", "kind": "snapshot", "description": "",
         "columns": [col("Item", is_key=True), col("Qty", "integer")]},
    )  # fmt: skip
    sql(
        "INSERT INTO co_acme.stock (_as_of_date, item, qty) VALUES "
        "('2026-10-31','A',1), ('2026-11-30','A',2), ('2026-11-30','B',3), ('2026-12-05','A',4)"
    )
    page.goto(f"{site}/findata/{report.id}/dates/")
    expect(page.get_by_role("button", name="Delete ticked")).to_be_hidden()
    page.get_by_label("Tick 31-10-2026").check()
    page.get_by_label("Tick 30-11-2026").check()
    expect(page.get_by_text("2 dates ticked")).to_be_visible()
    page.get_by_role("button", name="Delete ticked").click()

    expect(page.get_by_role("heading", name="Remove 2 dates from Stock?")).to_be_visible()
    page.get_by_role("button", name="Remove 3 rows").click()
    expect(
        page.get_by_role("alert").filter(has_text="Removed 2 dates from Stock (3 rows)")
    ).to_be_visible()
    assert saved_days() == ["2026-12-05"]

    page.get_by_role("button", name="Tick all on this page").click()
    expect(page.get_by_text("1 date ticked")).to_be_visible()
    page.get_by_role("button", name="Clear").click()
    expect(page.get_by_role("button", name="Delete ticked")).to_be_hidden()

    page.goto(f"{site}/findata/{report.id}/history/")
    expect(page.get_by_text("Removed 2 dates (31-10-2026, 30-11-2026)")).to_be_visible()
    page.get_by_role("link", name="Undo", exact=True).click()
    undo_upload(page)
    assert saved_days() == ["2026-10-31", "2026-11-30", "2026-12-05"]
