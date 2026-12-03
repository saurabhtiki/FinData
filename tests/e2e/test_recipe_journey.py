"""Phase 10: month 1 builds a recipe through Transform Data; month 2 runs it straight to preview."""

from playwright.sync_api import expect

from .conftest import CHART_CSV, confirm_upload, define_chart, write_csv


def test_recipe_month_one_then_month_two(acme_page, site, tmp_path):
    page = acme_page
    dataset = define_chart(page, site, tmp_path)

    # Month 1: one input, built in Transform Data, mapped, confirmed
    page.goto(f"{site}/findata/{dataset.id}/upload/")
    page.get_by_role("link", name="Clean with Transform Data first").click()
    page.get_by_label("Name").fill("Accounts")
    page.get_by_role("button", name="Add input").click()
    expect(page.get_by_text("Saved the input “Accounts”.")).to_be_visible()
    page.get_by_role("link", name="Next: build the recipe").click()
    page.locator("input[type=file]").set_input_files(str(write_csv(tmp_path, "apr.csv", CHART_CSV)))
    page.get_by_role("button", name="Build recipe in Transform Data").click()
    # Phase 11: month 1 asks for the rows with Transform Data's row picker
    expect(page.get_by_role("heading", name="Check rows")).to_be_visible()
    page.get_by_title("Click to use row 1 as the column names").click()
    expect(page.get_by_label("Row 1 is the header")).to_be_checked()
    page.get_by_role("button", name="Next →").click()
    expect(page.get_by_text("Opened from FinData")).to_be_visible()
    page.get_by_role("button", name="Use this table in FinData").click()
    page.get_by_role("button", name="Next: preview").click()
    expect(page.get_by_role("heading", name="Check before saving")).to_be_visible()
    confirm_upload(page)

    # Month 2: another file name; same columns → straight to the preview
    may = CHART_CSV + "A4,Petty cash,Assets,5\n"
    page.goto(f"{site}/findata/{dataset.id}/upload/")
    expect(page.get_by_text("Filled by a recipe")).to_be_visible()
    page.get_by_role("link", name="Run recipe").click()
    page.locator("input[type=file]").set_input_files(str(write_csv(tmp_path, "may.csv", may)))
    page.get_by_role("button", name="Next: run").click()
    expect(page.get_by_role("heading", name="Check before saving")).to_be_visible()
    expect(page.locator(".stat", has_text="New").locator(".stat-value")).to_have_text("1")
    confirm_upload(page)

    # Edit recipe opens Transform Data with the steps (not a run)
    page.goto(f"{site}/findata/{dataset.id}/recipe/")
    page.locator("input[type=file]").set_input_files(str(write_csv(tmp_path, "jun.csv", may)))
    page.get_by_role("button", name="Edit recipe").click()
    expect(page.get_by_text("Opened from FinData")).to_be_visible()
