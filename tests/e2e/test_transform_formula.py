"""Phase 16: Transform's tabbed step picker and the richer calculated column box."""

from playwright.sync_api import expect

from .conftest import write_csv

SALES = (
    "Invoice,Region,Sales,Cost\nINV-1,North,1200,800\nINV-2,South,2500,1900\nINV-3,North,700,650\n"
)


def test_tabs_search_and_a_formula_built_by_clicking(page, site, tmp_path):
    page.goto(f"{site}/transform/")
    page.locator("input[type=file]").first.set_input_files(
        str(write_csv(tmp_path, "sales.csv", SALES))
    )
    page.get_by_role("button", name="Upload").first.click()
    expect(page.get_by_role("heading", name="Check your rows")).to_be_visible()
    page.get_by_title("Read the files with these rows into tables").click()
    page.get_by_role("button", name="+ Add a step").click()

    # Tabs: one group at a time; search looks in every group
    dialog = page.locator("#step_dialog")
    dialog.get_by_role("tab", name="Calculated columns").click()
    expect(dialog.get_by_role("button", name="Add a calculated column")).to_be_visible()
    expect(dialog.get_by_role("button", name="Join two tables")).to_be_hidden()
    dialog.get_by_placeholder("Search steps").fill("join")
    expect(dialog.get_by_role("button", name="Join two tables")).to_be_visible()
    dialog.get_by_role("tab", name="All").click()
    expect(dialog.get_by_role("button", name="Sort rows")).to_be_visible()

    # A function chip puts a sample in; a clicked column fills its [blank]
    dialog.get_by_role("button", name="Add a calculated column").click()
    dialog.locator("input[name=p_new_column]").fill("Size")
    dialog.locator("[data-sample^='IF(']").click()
    box = dialog.locator("textarea")
    expect(box).to_have_value('IF([Field?] > 10, "Yes", "No")')
    dialog.locator("[data-name='Sales']").click()
    expect(box).to_have_value('IF([Sales] > 10, "Yes", "No")')
    expect(dialog.get_by_text("✓ Looks good")).to_be_visible()

    # The IF / Else if helper writes an IFS
    box.fill("")
    dialog.get_by_text("IF / Else if — build by clicking").click()
    builder = dialog.locator("details").first
    builder.get_by_label("Column", exact=True).select_option("Sales")
    builder.get_by_label("Test", exact=True).select_option(">")
    builder.get_by_label("Value", exact=True).fill("2000")
    builder.get_by_label("Result", exact=True).fill("Big")
    builder.get_by_label("Else", exact=True).fill("Small")
    builder.get_by_role("button", name="Insert").click()
    expect(box).to_have_value('IF([Sales] > 2000, "Big", "Small")')
    expect(dialog.get_by_text("✓ Looks good")).to_be_visible()
    dialog.get_by_role("button", name="Add step").click()
    expect(page.get_by_role("cell", name="Big")).to_be_visible()
