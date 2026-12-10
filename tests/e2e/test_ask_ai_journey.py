"""Phase 24: Ask AI in a real browser. New workspace "Sales" with a file → ✨ Ask AI from the
list → a chart answer (drawn by Chart.js, rows a click away) → a follow-up as a table →
"How was this calculated?" → New chat. The AI is faked; everything else is real."""

import json

import pytest
from playwright.sync_api import expect

from findata import ask, ask_views
from findata.transform.ai.providers import AiSettings
from findata.transform.state import registry

from .conftest import write_csv
from .test_rules_journey import shot

SALES = "Month,Region,Sales\n2026-04,North,1200\n2026-04,South,800\n2026-05,North,700\n2026-06,East,4100\n"
BY_MONTH = 'SELECT "Month", SUM("Sales") AS "Total sales" FROM "sales" GROUP BY 1 ORDER BY 1'
BY_REGION = 'SELECT "Region", SUM("Sales") AS "Total sales" FROM "sales" GROUP BY 1 ORDER BY 2 DESC'


@pytest.fixture(autouse=True)
def workspaces_on(settings, tmp_path):
    settings.TRANSFORM_DATA = {
        **settings.TRANSFORM_DATA,
        "SCOPE": "findata.transform_company.scope",
        "HEADER_TEMPLATE": "findata/partials/company_tabs.html",
        "COMPANY_DATA": "findata.transform_company",
        "WORKSPACES": "findata.transform_workspaces",
        "SOURCES": ("company", "file", "sql", "api"),
    }
    settings.FINDATA = {**settings.FINDATA, "WORKSPACE_DIR": tmp_path / "workspaces"}
    registry.discard_all()
    yield
    registry.discard_all()


def test_ask_for_a_chart_then_a_table(acme_page, site, tmp_path, monkeypatch):
    page = acme_page
    page.set_viewport_size({"width": 1300, "height": 900})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    page.goto(f"{site}/findata/")
    page.get_by_role("tab", name="Transform Data").click()
    page.get_by_role("button", name="+ New workspace").click()
    page.get_by_placeholder("Name, e.g. Bank recon").fill("Sales")
    page.get_by_role("button", name="Create and open").click()
    page.get_by_role("radio", name="File").first.click()
    page.locator("input[type=file]").first.set_input_files(
        str(write_csv(tmp_path, "sales.csv", SALES))
    )
    page.get_by_role("button", name="Upload").first.click()
    expect(page.get_by_role("heading", name="Check your rows")).to_be_visible()
    page.get_by_title("Read the files with these rows into tables").click()
    expect(page.get_by_text("Saved ✓")).to_be_visible()

    # The AI is set up (faked) and answers in order: a chart, its words, a table, its words
    monkeypatch.setattr(
        ask_views, "_ai_settings", lambda request: AiSettings("claude", "", "k", "m")
    )
    answers = [
        json.dumps(
            {"sql": BY_MONTH, "chart": {"type": "line", "x": "Month", "y": ["Total sales"]}}
        ),
        "Sales peaked in June at 4,100.",
        json.dumps({"sql": BY_REGION}),
        "East sold the most: 4,100.",
    ]
    monkeypatch.setattr(ask, "chat", lambda *args: answers.pop(0))

    page.get_by_role("link", name="← Workspaces").click()
    page.get_by_role("link", name="✨ Ask AI").click()
    expect(page.get_by_role("heading", name="✨ Ask AI")).to_be_visible()
    expect(page.get_by_text("Asking about:")).to_contain_text("Sales")
    expect(page.locator("#ask_settings_dialog")).not_to_be_visible()  # set up: no auto-open

    # Phase 25: suggestions made from this workspace's columns fill the box
    page.get_by_role("button", name="How many rows are in sales?").click()
    expect(page.get_by_label("Your question")).to_have_value("How many rows are in sales?")

    # Phase 25: notes for the AI, saved with the workspace
    page.get_by_role("button", name="📝 Notes for the AI").click()
    notes = page.get_by_label("Notes for the AI")
    notes.fill("Sales are in lakhs.")
    expect(page.locator("#ask-notes")).to_contain_text("19 / 2000")
    page.locator("#ask-notes").get_by_role("button", name="Save").click()
    expect(page.get_by_text("Saved. The next question uses these notes.")).to_be_visible()
    shot(page, "25-ask-notes")
    expect(page.locator("#ask-notes-on")).to_have_text("on")  # shown without a reload
    page.get_by_role("button", name="Close").first.click()

    # A chart answer: drawn, with the rows a click away
    box = page.get_by_label("Your question")
    box.fill("Sales by month")
    box.press("Shift+Enter")  # a new line, not sent
    expect(box).to_have_value("Sales by month\n")
    box.press_sequentially("as a line")
    box.press("Enter")  # sent
    expect(page.get_by_text("Sales peaked in June at 4,100.")).to_be_visible()
    canvas = page.locator("canvas[role=img]")
    expect(canvas).to_be_visible()
    drawn = canvas.evaluate(
        "c => { const chart = Chart.getChart(c); return chart && [chart.config.type, chart.data.labels] }"
    )
    assert drawn == ["line", ["2026-04", "2026-05", "2026-06"]]
    page.get_by_text("See the rows").click()
    expect(page.get_by_role("cell", name="2026-06")).to_be_visible()
    shot(page, "24-ask-chart")

    # A follow-up as a table; the chart above is still drawn after the chat is redrawn
    box.fill("Which region sold the most?")
    page.get_by_role("button", name="Ask", exact=True).click()
    expect(page.get_by_text("East sold the most: 4,100.")).to_be_visible()
    expect(page.locator("canvas[role=img]")).to_have_count(1)
    assert page.locator("canvas[role=img]").evaluate("c => Boolean(Chart.getChart(c))")
    latest = page.locator("section[data-latest]")
    expect(latest.get_by_role("cell", name="East")).to_be_visible()
    latest.get_by_text("How was this calculated?").click()
    expect(latest.locator("pre")).to_contain_text("ORDER BY 2 DESC")
    expect(box).to_have_value("")  # answered: the box is empty again
    shot(page, "24-ask-table")

    page.get_by_role("button", name="↺ New chat").click()
    expect(page.get_by_text("Ask a question about Sales's tables.")).to_be_visible()
    expect(page.locator("canvas")).to_have_count(0)
    assert errors == []
