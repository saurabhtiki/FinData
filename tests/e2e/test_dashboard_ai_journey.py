"""Phase 29: ✨ Make with AI in a real browser. Workspace "Sales" → 📊 Dashboards → ✨ Make with
AI → a starter idea → the preview shows the real total → a change ("make the heading green") →
↶ Undo → a page with a script error → 🔧 Ask AI to fix → 💾 Save → open it from the list →
✨ Fine-tune with AI. The AI is faked; everything else is real."""

import json

import pytest
from playwright.sync_api import expect

from findata import dashboard_ai, dashboard_ai_views
from findata.transform.ai.providers import AiSettings
from findata.transform.state import registry

from .test_dashboards_journey import sales_workspace_dashboards

TOTAL = 'SELECT SUM("Sales") AS "Total" FROM "sales"'
FIRST = (
    "<!doctype html><html><head><title>Sales</title></head><body>"
    f'<script type="text/findata-sql" name="total">{TOTAL}</script>'
    '<h1 id="title" style="color: blue">Sales</h1><p id="total"></p>'
    "<script>document.getElementById('total').textContent ="
    " (FINDATA.total || {rows: [{}]}).rows[0].Total;</script>"
    "</body></html>"
)
BROKEN = "<script>document.getElementById('nothing').textContent = 'x';</script></body>"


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


def change(find, replace, note):
    return json.dumps({"note": note, "changes": [{"find": find, "replace": replace}]})


def test_make_fine_tune_fix_and_save(acme_page, site, tmp_path, monkeypatch):
    page = acme_page
    page.set_viewport_size({"width": 1400, "height": 900})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    sales_workspace_dashboards(page, site, tmp_path)

    monkeypatch.setattr(
        dashboard_ai_views, "_ai_settings", lambda request: AiSettings("claude", "", "k", "m")
    )
    sent = []
    answers = [
        json.dumps({"note": "Made a page with the total.", "name": "Sales total", "html": FIRST}),
        change("color: blue", "color: green", "The heading is green now."),
        change("</body>", BROKEN, "Added a note."),
        change(BROKEN, "</body>", "Took the broken script out."),
    ]

    def fake_chat(settings, system, messages, timeout, max_tokens):
        sent.append(messages[-1]["content"])
        return answers.pop(0)

    monkeypatch.setattr(dashboard_ai, "chat", fake_chat)

    page.get_by_role("button", name="✨ Make with AI").click()
    expect(page.get_by_role("heading", name="✨ Make a dashboard with AI")).to_be_visible()
    expect(page.locator("#dash_ai_settings_dialog")).not_to_be_visible()  # set up: no auto-open
    frame = page.frame_locator("#dash-ai-frame")
    expect(frame.get_by_text("Your dashboard will appear here.")).to_be_visible()

    # A starter idea from the columns fills the box; Make it
    idea = page.locator("[data-idea]").first
    wanted = idea.get_attribute("data-idea")
    idea.click()
    expect(page.locator("#dash-ai-request")).to_have_value(wanted)
    page.get_by_role("button", name="Make it").click()
    expect(page.get_by_text("Made a page with the total.")).to_be_visible()
    expect(frame.locator("#total")).to_have_text("6800")
    assert wanted in sent[0]

    # Fine-tune, then Undo
    page.locator("#dash-ai-request").fill("Make the heading green")
    page.get_by_role("button", name="Change it").click()
    expect(page.get_by_text("The heading is green now.")).to_be_visible()
    expect(frame.locator("#title")).to_have_attribute("style", "color: green")
    page.get_by_role("button", name="↶ Undo").click()
    expect(page.get_by_text("undone", exact=True)).to_be_visible()
    expect(frame.locator("#title")).to_have_attribute("style", "color: blue")

    # A script error in the preview → 🔧 Ask AI to fix
    page.locator("#dash-ai-request").fill("Add a note")
    page.get_by_role("button", name="Change it").click()
    expect(page.get_by_text("Added a note.")).to_be_visible()
    expect(page.locator("#dash-ai-errors")).to_be_visible()
    expect(page.locator("#dash-ai-error-list")).to_contain_text("null")
    page.get_by_role("button", name="🔧 Ask AI to fix").click()
    expect(page.get_by_text("Took the broken script out.")).to_be_visible()
    assert "script errors" in sent[-1]
    expect(page.locator("#dash-ai-errors")).to_be_hidden()

    # 💾 Save with the AI's name, then open it from the list
    save = page.locator("#dash-ai-save")
    expect(save.get_by_role("textbox")).to_have_value("Sales total")
    save.get_by_role("button", name="💾 Save").click()
    expect(page.get_by_text("Saved “Sales total”.")).to_be_visible()
    page.get_by_role("link", name="← Dashboards").click()
    page.get_by_role("link", name="Open", exact=True).click()
    expect(page.get_by_role("heading", name="📊 Sales total")).to_be_visible()
    expect(page.frame_locator("#dashboard-frame").locator("#total")).to_have_text("6800")

    page.get_by_role("button", name="✨ Fine-tune with AI").click()
    expect(page.get_by_role("heading", name="✨ Fine-tune “Sales total”")).to_be_visible()
    expect(frame.locator("#total")).to_have_text("6800")
    # only the broken preview's own error (Playwright sees frames too), never a FinData page error
    assert set(errors) == {"Cannot set properties of null (setting 'textContent')"}
