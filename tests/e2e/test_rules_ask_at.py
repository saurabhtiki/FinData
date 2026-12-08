"""Ask AI's @ list (type @, pick a column) and a server error on Preview saying so, not nothing."""

from playwright.sync_api import expect

from findata import rules_views
from findata.models import Dataset
from findata.transform.ai.providers import AiSettings

from .conftest import create_dataset_from_sample, write_csv
from .test_rules_journey import shot

SALES_CSV = "Voucher no,Voucher date,Account code,Amount\nV1,2026-04-01,A1,10.00\n"


def test_at_lists_columns_and_a_crash_shows_a_message(acme_page, site, tmp_path, monkeypatch):
    page = acme_page
    page.set_viewport_size({"width": 1400, "height": 900})
    create_dataset_from_sample(page, site, write_csv(tmp_path, "s.csv", SALES_CSV), "Sales")
    sales = Dataset.objects.get(name="Sales")
    monkeypatch.setattr(
        rules_views, "_ai_settings", lambda request: AiSettings("claude", "", "k", "m")
    )

    page.goto(f"{site}/findata/{sales.id}/rules/new/?tab=ai")
    box = page.locator("textarea[name=request]")
    box.click()
    box.press_sequentially("amounts in @")
    listbox = page.get_by_role("listbox", name="Pick a column").last
    expect(listbox).to_contain_text("Sales.voucher_no")  # a bare @: each dataset, a few columns
    box.press_sequentially("Sales.amo")
    expect(listbox.get_by_role("option")).to_have_count(1)
    expect(listbox).to_contain_text("amount")
    shot(page, "7-ask-at-list")
    box.press("Enter")  # picks, does not send
    expect(box).to_have_value("amounts in @Sales.amount ")
    expect(listbox).to_be_hidden()

    # Preview crashes on the server: the page says so instead of doing nothing.
    def crash(request, dataset):
        raise RuntimeError("boom")

    monkeypatch.setattr(rules_views, "preview_response", crash)
    page.goto(f"{site}/findata/{sales.id}/rules/new/?check=limit")
    page.locator("#rule-check-form").get_by_role("button", name="Preview").click()
    expect(page.locator("#rule-preview").get_by_role("alert")).to_contain_text(
        "Something went wrong on the server"
    )
