"""Phase 9: set a periodic report's expected dates while creating it, then change them on the Dates page."""

from playwright.sync_api import expect

from findata.models import Dataset

from .conftest import write_csv


def test_expected_dates_set_in_editor_and_changed_on_dates_page(acme_page, site, tmp_path):
    page = acme_page
    sample = write_csv(tmp_path, "receivables.csv", "Party,Amount\nP1,10.50\nP2,20.00\n")
    page.goto(f"{site}/findata/new/")
    page.locator("input[name=sample]").set_input_files(str(sample))
    page.get_by_role("button", name="Read the file").click()
    page.get_by_placeholder("e.g. Chart of Accounts").fill("Receivables")

    expected_card = page.get_by_text("Expected dates", exact=True)
    expect(expected_card).to_be_hidden()  # only periodic reports expect dates
    page.locator("select[title='Decides how uploads update it']").select_option(
        label="Periodic report"
    )
    expect(expected_card).to_be_visible()

    page.get_by_role("radio", name="Weekly").click()
    page.get_by_label("Every").fill("2")
    page.get_by_role("button", name="Mon", exact=True).click()
    page.get_by_role("button", name="Thu", exact=True).click()
    page.get_by_label("Starting from").fill("2026-01-05")
    expect(page.get_by_text("Every 2 weeks on Mon, Thu (from 05-01-2026)")).to_be_visible()
    page.get_by_role("button", name="Create dataset").click()
    page.get_by_text("Created Receivables").wait_for()

    report = Dataset.objects.get(name="Receivables")
    assert report.schedule == {
        "type": "weekly",
        "every": 2,
        "weekdays": [0, 3],
        "start": "2026-01-05",
    }

    page.goto(f"{site}/findata/{report.id}/dates/")
    page.locator(
        "summary", has_text="Expected: Every 2 weeks on Mon, Thu (from 05-01-2026)"
    ).click()
    page.get_by_role("radio", name="Monthly").click()
    page.get_by_label("Every").fill("3")
    page.get_by_label("Starting from").fill("2026-03-31")
    page.get_by_role("button", name="Save", exact=True).click()
    expect(
        page.get_by_role("alert").filter(has_text="now expected: Month-end, every 3 months")
    ).to_be_visible()
    report.refresh_from_db()
    assert report.schedule == {"type": "monthly", "every": 3, "day": "end", "start": "2026-03-31"}
