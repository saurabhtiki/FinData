"""Phase 29: ✨ Make with AI — make and fine-tune a dashboard by chatting, with a live preview,
↶ Undo and 💾 Save. Fake AI answers only; the background work is waited for."""

import json
import threading

import pytest
from django.test import RequestFactory

from findata import ask, dashboard_ai
from findata.models import Dashboard, Workspace
from findata.transform.ai import providers
from findata.transform.state import registry
from tests.test_dashboards import findata_of, page
from tests.test_workspaces import browser, new_workspace, upload

pytestmark = pytest.mark.django_db

KEY = "sk-secret-KEY-123456"
HX = {"HTTP_HX_REQUEST": "true"}
BY_REGION = 'SELECT "Region", SUM("Sales") AS "Total" FROM "sales" GROUP BY 1 ORDER BY 1'
FIRST = page(("by_region", BY_REGION), body='<h1 style="color: blue">Sales</h1>')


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
    settings.FINDATA = {**settings.FINDATA, "WORKSPACE_DIR": tmp_path}
    registry.discard_all()
    yield tmp_path
    registry.discard_all()


@pytest.fixture
def alice(monkeypatch):
    client = browser("alice")
    set_up_ai(client, monkeypatch)
    return client


class FakeAi:
    """Scripted AI answers, in order; records the model, system text and messages sent."""

    def __init__(self, monkeypatch, *answers):
        self.answers = list(answers)
        self.sent = []  # (model, system, messages, max_tokens)
        monkeypatch.setattr(dashboard_ai, "chat", self)

    def __call__(self, settings, system, messages, timeout, max_tokens):
        self.sent.append((settings.model, system, [dict(m) for m in messages], max_tokens))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        if callable(answer):
            return answer()
        return answer


def whole(html, note="Made it.", name="Sales by region"):
    return json.dumps({"note": note, "name": name, "html": html})


def changes(*pairs, note="Changed it."):
    return json.dumps({"note": note, "changes": [{"find": f, "replace": r} for f, r in pairs]})


def set_up_ai(client, monkeypatch, dashboard_model=""):
    models = {"data": [{"id": "claude-sonnet-5-5"}, {"id": "claude-opus-5-5"}]}
    monkeypatch.setattr(
        providers, "send_request", lambda *args, **kwargs: (200, json.dumps(models).encode())
    )
    client.post(
        "/transform/ai/test/", {"provider": "claude", "api_key": KEY, "place": "rules"}, **HX
    )
    request = RequestFactory().get("/")
    request.session = client.session
    store, _ = registry.for_request(request)
    client.post(
        "/transform/ai/model/",
        {
            "model": "claude-sonnet-5-5",
            "dashboard_model": dashboard_model,
            "place": "rules",
            "candidate_id": store.ai_candidate.candidate_id,
        },
        **HX,
    )


def workspace_with_sales(client) -> Workspace:
    space = new_workspace(client)
    upload(client, space)
    return Workspace.objects.get(pk=int(space[1:]))


def start_draft(client, workspace, dashboard=None) -> str:
    data = {"dashboard": dashboard.pk} if dashboard else {}
    response = client.post(f"/findata/workspaces/{workspace.pk}/dashboards/ai/new/", data)
    assert response.status_code == 302
    return response["Location"].rstrip("/").split("/")[-1]


def the_draft(client, workspace, draft_id) -> dashboard_ai.Draft:
    store = registry.get(client.session[ask.session_key(workspace.pk)])
    return dashboard_ai.get_draft(store, draft_id)


def base(workspace, draft_id) -> str:
    return f"/findata/workspaces/{workspace.pk}/dashboards/ai/{draft_id}"


def send(client, workspace, draft_id, text, **extra) -> str:
    """Ask, then wait for the background work; the chat as it is afterwards."""
    response = client.post(f"{base(workspace, draft_id)}/ask/", {"request": text, **extra}, **HX)
    assert response.status_code == 200
    job = the_draft(client, workspace, draft_id).job
    if job is not None:
        job.thread.join(10)
    return client.get(f"{base(workspace, draft_id)}/status/", **HX).content.decode()


@pytest.fixture
def made(alice, monkeypatch):
    """A workspace with a draft whose first page is FIRST."""
    workspace = workspace_with_sales(alice)
    draft_id = start_draft(alice, workspace)
    FakeAi(monkeypatch, whole(FIRST))
    send(alice, workspace, draft_id, "Sales by region")
    return workspace, draft_id


# ---------- starting ----------


def test_the_list_has_make_with_ai_and_an_empty_workspace_cannot(alice):
    full = workspace_with_sales(alice)
    empty = Workspace.objects.get(pk=int(new_workspace(alice, "Empty")[1:]))
    listed = alice.get(f"/findata/workspaces/{full.pk}/dashboards/").content.decode()
    assert (
        f"/findata/workspaces/{full.pk}/dashboards/ai/new/" in listed
        and "✨ Make with AI" in listed
    )
    listed = alice.get(f"/findata/workspaces/{empty.pk}/dashboards/").content.decode()
    assert "disabled>✨ Make with AI</button>" in listed


def test_make_with_ai_opens_an_empty_draft(alice):
    workspace = workspace_with_sales(alice)
    draft_id = start_draft(alice, workspace)
    shown = alice.get(f"{base(workspace, draft_id)}/").content.decode()
    assert "Describe the dashboard you want." in shown and "Make it" in shown
    assert KEY not in shown
    frame = alice.get(f"{base(workspace, draft_id)}/frame/")
    assert "Your dashboard will appear here." in frame.content.decode()
    assert "sandbox" in frame["Content-Security-Policy"]


def test_another_company_and_a_gone_draft_are_refused(alice):
    workspace = workspace_with_sales(alice)
    draft_id = start_draft(alice, workspace)
    other = browser("olga", company="globex")
    assert other.post(f"/findata/workspaces/{workspace.pk}/dashboards/ai/new/").status_code == 404
    assert other.get(f"{base(workspace, draft_id)}/").status_code == 404
    assert other.get(f"{base(workspace, draft_id)}/frame/").status_code == 404
    gone = alice.get(f"{base(workspace, 'nosuchdraft')}/").content.decode()
    assert "This draft is gone" in gone


# ---------- what the AI gets ----------


def test_the_ai_gets_the_rules_and_schema_but_no_rows(alice, monkeypatch):
    workspace = workspace_with_sales(alice)
    workspace.ai_notes = "Amounts are in rupees."
    workspace.dashboard_style = {"negatives_red": True}
    workspace.save()
    draft_id = start_draft(alice, workspace)
    ai = FakeAi(monkeypatch, whole(FIRST))
    send(alice, workspace, draft_id, "Sales by region")
    model, system, messages, max_tokens = ai.sent[0]
    assert '"Region"' in system and 'Table "sales"' in system  # the schema
    assert "Amounts are in rupees." in system and 'type="text/findata-sql"' in system
    assert "INV-2" not in system and "1900" not in system  # no rows
    assert messages == [{"role": "user", "content": "Make this dashboard: Sales by region"}]
    assert max_tokens == dashboard_ai.ANSWER_TOKENS and model == "claude-sonnet-5-5"


def test_sample_rows_go_only_when_ticked(alice, monkeypatch):
    workspace = workspace_with_sales(alice)
    draft_id = start_draft(alice, workspace)
    ai = FakeAi(monkeypatch, whole(FIRST))
    send(alice, workspace, draft_id, "Sales by region", send_rows="1")
    system = ai.sent[0][1]
    assert "INV-2" in system and "1900" in system
    assert system.count("INV-") <= dashboard_ai.SAMPLE_ROWS


def test_the_dashboard_model_is_used_for_dashboards(monkeypatch):
    client = browser("alice")
    set_up_ai(client, monkeypatch, dashboard_model="claude-opus-5-5")
    workspace = workspace_with_sales(client)
    draft_id = start_draft(client, workspace)
    ai = FakeAi(monkeypatch, whole(FIRST))
    chat = send(client, workspace, draft_id, "Sales by region")
    assert ai.sent[0][0] == "claude-opus-5-5"
    assert "claude-opus-5-5" in chat
    settings = registry.ai_settings_for(_request(client))
    assert settings.model == "claude-sonnet-5-5"  # Ask AI keeps its own model


def test_a_dashboard_model_not_in_the_list_is_refused(monkeypatch):
    client = browser("alice")
    set_up_ai(client, monkeypatch, dashboard_model="gpt-nonsense")
    assert registry.ai_settings_for(_request(client)) is None


def _request(client):
    request = RequestFactory().get("/")
    request.session = client.session
    return request


# ---------- making and fine-tuning ----------


def test_a_made_page_is_checked_and_previewed_with_real_data(alice, made):
    workspace, draft_id = made
    draft = the_draft(alice, workspace, draft_id)
    assert draft.page == FIRST and draft.name == "Sales by region"
    chat = alice.get(f"{base(workspace, draft_id)}/status/", **HX).content.decode()
    assert "Made it." in chat and "Change it" in chat and 'data-version="1"' in chat
    frame = alice.get(f"{base(workspace, draft_id)}/frame/").content.decode()
    rows = findata_of(frame)["by_region"]["rows"]
    assert {row["Region"] for row in rows} == {"North", "South", "East", "West"}
    assert Dashboard.objects.count() == 0  # nothing saved yet


def test_a_change_is_applied_and_sent_with_the_page_and_earlier_requests(alice, made, monkeypatch):
    workspace, draft_id = made
    ai = FakeAi(monkeypatch, changes(("color: blue", "color: green"), note="Green now."))
    chat = send(alice, workspace, draft_id, "Make the title green")
    assert "Green now." in chat
    assert "color: green" in the_draft(alice, workspace, draft_id).page
    message = ai.sent[0][2][0]["content"]
    assert "1. Sales by region" in message and FIRST in message
    assert message.endswith("Change it: Make the title green")


def test_a_change_that_does_not_match_asks_once_for_the_whole_page(alice, made, monkeypatch):
    workspace, draft_id = made
    second = FIRST.replace("Sales</h1>", "Sales by region</h1>")
    ai = FakeAi(monkeypatch, changes(("not in the page", "x")), whole(second))
    send(alice, workspace, draft_id, "Rename the title")
    assert the_draft(alice, workspace, draft_id).page == second
    assert "is not in the page" in ai.sent[1][2][-1]["content"]


def test_a_bad_query_is_sent_back_once(alice, made, monkeypatch):
    workspace, draft_id = made
    bad = page(("by_region", 'SELECT "Regoin" FROM "sales"'))
    ai = FakeAi(monkeypatch, whole(bad), changes(('"Regoin"', '"Region"')))
    send(alice, workspace, draft_id, "Just the regions")
    assert the_draft(alice, workspace, draft_id).page == bad.replace("Regoin", "Region")
    fix = ai.sent[1][2][-1]["content"]
    assert "does not pass FinData's check" in fix and "Regoin" in fix


def test_a_page_that_still_fails_is_not_kept(alice, made, monkeypatch):
    workspace, draft_id = made
    bad = page(("by_region", 'SELECT "Regoin" FROM "sales"'))
    FakeAi(monkeypatch, whole(bad), whole(bad))
    chat = send(alice, workspace, draft_id, "Just the regions")
    assert "could not make a page that passes the check" in chat
    assert the_draft(alice, workspace, draft_id).page == FIRST


def test_a_question_back_changes_nothing(alice, made, monkeypatch):
    workspace, draft_id = made
    FakeAi(monkeypatch, json.dumps({"question": "Which column holds the amount?"}))
    chat = send(alice, workspace, draft_id, "Add totals")
    assert "Which column holds the amount?" in chat
    assert the_draft(alice, workspace, draft_id).version == 1


def test_a_cut_off_answer_says_ask_for_fewer_things(alice, made, monkeypatch):
    workspace, draft_id = made
    FakeAi(monkeypatch, providers.AiCutOff("cut"))
    chat = send(alice, workspace, draft_id, "Add everything")
    assert dashboard_ai.CUT_OFF in chat


def test_cancel_drops_the_answer(alice, made, monkeypatch):
    workspace, draft_id = made
    release = threading.Event()

    def slow():
        release.wait(10)
        return changes(("color: blue", "color: red"))

    FakeAi(monkeypatch, slow)
    url = base(workspace, draft_id)
    working = alice.post(f"{url}/ask/", {"request": "Red"}, **HX).content.decode()
    assert "Working…" in working and 'hx-trigger="every 2s"' in working
    job = the_draft(alice, workspace, draft_id).job
    chat = alice.post(f"{url}/cancel/", **HX).content.decode()
    assert "Cancelled. Nothing was changed." in chat and "every 2s" not in chat
    release.set()
    job.thread.join(10)
    assert the_draft(alice, workspace, draft_id).page == FIRST


def test_undo_goes_back_and_forgets_the_request(alice, made, monkeypatch):
    workspace, draft_id = made
    FakeAi(monkeypatch, changes(("color: blue", "color: green")))
    send(alice, workspace, draft_id, "Green")
    chat = alice.post(f"{base(workspace, draft_id)}/undo/", **HX).content.decode()
    draft = the_draft(alice, workspace, draft_id)
    assert draft.page == FIRST and draft.version == 3 and "undone" in chat
    ai = FakeAi(monkeypatch, changes(("color: blue", "color: red")))
    send(alice, workspace, draft_id, "Red")
    assert "Green" not in ai.sent[0][2][0]["content"]


def test_undo_keeps_twenty_steps():
    draft = dashboard_ai.Draft(pages=[f"page {number}" for number in range(21)])  # 0 … 20
    store = type("Store", (), {"lock": threading.RLock()})()
    job = dashboard_ai.Job("x")
    draft.job = job
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(dashboard_ai, "make_page", lambda *args: ({"note": "n"}, "page 21"))
        dashboard_ai._run(store, draft, job, None, "", "", "")
    assert len(draft.pages) == dashboard_ai.MAX_UNDO + 1 and draft.pages[0] == "page 1"
    for _ in range(dashboard_ai.MAX_UNDO):
        dashboard_ai.undo(store, draft)
    assert draft.page == "page 1"


# ---------- saving ----------


def test_save_makes_a_dashboard_and_a_taken_name_is_refused(alice, made):
    workspace, draft_id = made
    url = f"{base(workspace, draft_id)}/save/"
    saved = alice.post(url, {"mode": "new", "name": "Sales by region"}, **HX).content.decode()
    dashboard = Dashboard.objects.get()
    assert "Saved “Sales by region”" in saved and dashboard.source == "ai"
    assert dashboard.html == FIRST and dashboard.queries[0]["name"] == "by_region"
    assert dashboard.created_by == "alice"
    again = alice.post(url, {"mode": "new", "name": "sales BY region"}, **HX).content.decode()
    assert "already has a dashboard called" in again and Dashboard.objects.count() == 1


def test_save_again_saves_over_it(alice, made, monkeypatch):
    workspace, draft_id = made
    url = f"{base(workspace, draft_id)}/save/"
    alice.post(url, {"mode": "new", "name": "Sales"}, **HX)
    FakeAi(monkeypatch, changes(("color: blue", "color: green")))
    send(alice, workspace, draft_id, "Green")
    alice.post(url, {"mode": "over"}, **HX)
    dashboard = Dashboard.objects.get()
    assert "color: green" in dashboard.html and dashboard.name == "Sales"


def test_someone_saving_meanwhile_is_warned(alice, made):
    workspace, draft_id = made
    url = f"{base(workspace, draft_id)}/save/"
    alice.post(url, {"mode": "new", "name": "Sales"}, **HX)
    dashboard = Dashboard.objects.get()
    dashboard.changed_by, dashboard.html = "priya", FIRST.replace("Sales<", "Priya's<")
    dashboard.save()
    warned = alice.post(url, {"mode": "over"}, **HX).content.decode()
    assert "priya changed this dashboard at" in warned and "Save over it" in warned
    assert "Priya's" in Dashboard.objects.get().html  # not saved over yet
    alice.post(url, {"mode": "over", "confirm": "1"}, **HX)
    assert Dashboard.objects.get().html == FIRST
    alice.post(url, {"mode": "new", "name": "Sales 2"}, **HX)
    assert Dashboard.objects.count() == 2


def test_fine_tune_a_saved_dashboard_starts_from_its_page(alice, made, monkeypatch):
    workspace, draft_id = made
    alice.post(f"{base(workspace, draft_id)}/save/", {"mode": "new", "name": "Sales"}, **HX)
    dashboard = Dashboard.objects.get()
    tune_id = start_draft(alice, workspace, dashboard)
    draft = the_draft(alice, workspace, tune_id)
    assert draft.page == FIRST and not draft.can_undo
    shown = alice.get(f"{base(workspace, tune_id)}/").content.decode()
    assert "✨ Fine-tune “Sales”" in shown


def test_nothing_to_save_before_the_ai_made_a_page(alice):
    workspace = workspace_with_sales(alice)
    draft_id = start_draft(alice, workspace)
    said = alice.post(f"{base(workspace, draft_id)}/save/", {"mode": "new", "name": "X"}, **HX)
    assert "nothing to save yet" in said.content.decode() and not Dashboard.objects.exists()


# ---------- the preview's linked queries ----------


def test_the_preview_answers_its_own_linked_queries(alice, monkeypatch):
    workspace = workspace_with_sales(alice)
    draft_id = start_draft(alice, workspace)
    linked = (
        '<!doctype html><html><head></head><body><script type="text/findata-sql" name="rows" '
        'mode="linked">SELECT "Invoice" FROM "sales" WHERE ($region IS NULL OR "Region" = $region)'
        "</script></body></html>"
    )
    FakeAi(monkeypatch, whole(linked))
    send(alice, workspace, draft_id, "Invoices")
    asked = alice.post(
        f"{base(workspace, draft_id)}/query/",
        json.dumps({"name": "rows", "values": {"region": "South"}}),
        content_type="application/json",
    )
    assert asked.json()["result"]["total"] == 1
    unknown = alice.post(
        f"{base(workspace, draft_id)}/query/",
        json.dumps({"name": "other"}),
        content_type="application/json",
    )
    assert unknown.status_code == 400


# ---------- step 2: Fine-tune buttons, starter ideas, 🔧 Ask AI to fix ----------


def test_starter_ideas_come_from_the_columns_until_there_is_a_page(alice, monkeypatch):
    workspace = workspace_with_sales(alice)
    draft_id = start_draft(alice, workspace)
    shown = alice.get(f"{base(workspace, draft_id)}/").content.decode()
    assert "Ideas from your columns" in shown
    store = registry.get(alice.session[ask.session_key(workspace.pk)])
    found = dashboard_ai.ideas(store)
    assert 1 <= len(found) <= 4 and any("Sales" in idea for idea in found)
    assert all(f'data-idea="{idea}"' in shown for idea in found)
    FakeAi(monkeypatch, whole(FIRST))
    chat = send(alice, workspace, draft_id, found[0])
    assert "Ideas from your columns" not in chat


def test_every_dashboard_has_fine_tune(alice, made):
    workspace, draft_id = made
    alice.post(f"{base(workspace, draft_id)}/save/", {"mode": "new", "name": "Sales"}, **HX)
    dashboard = Dashboard.objects.get()
    listed = alice.get(f"/findata/workspaces/{workspace.pk}/dashboards/").content.decode()
    assert "✨ Fine-tune" in listed and "dashboard-ai" in listed
    opened = alice.get(
        f"/findata/workspaces/{workspace.pk}/dashboards/{dashboard.pk}/"
    ).content.decode()
    assert "✨ Fine-tune with AI" in opened and f'name="dashboard" value="{dashboard.pk}"' in opened
    bad = alice.post(f"/findata/workspaces/{workspace.pk}/dashboards/ai/new/", {"dashboard": "x"})
    assert bad.status_code == 404


def test_the_preview_tells_its_script_errors_and_offers_a_fix(alice, made):
    workspace, draft_id = made
    frame = alice.get(f"{base(workspace, draft_id)}/frame/").content.decode()
    assert 'findata: "error"' in frame
    assert frame.index('findata: "error"') < frame.index("<h1")  # before the page's own scripts
    shown = alice.get(f"{base(workspace, draft_id)}/").content.decode()
    assert "🔧 Ask AI to fix" in shown and 'told.findata !== "error"' in shown


# ---------- review fixes ----------


def test_undo_never_goes_below_a_fine_tuned_dashboards_own_page():
    draft = dashboard_ai.Draft(pages=["saved"] + [f"ai {n}" for n in range(1, 21)], floor=1)
    store = type("Store", (), {"lock": threading.RLock()})()
    job = dashboard_ai.Job("x")
    draft.job = job
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(dashboard_ai, "make_page", lambda *args: ({"note": "n"}, "ai 21"))
        dashboard_ai._run(store, draft, job, None, "", "", "")
    assert draft.pages[0] == "saved" and draft.pages[1] == "ai 2" and draft.floor == 1
    for _ in range(dashboard_ai.MAX_UNDO):
        dashboard_ai.undo(store, draft)
    assert draft.page == "saved" and not draft.can_undo


def test_changes_that_never_apply_get_a_plain_message(alice, made, monkeypatch):
    workspace, draft_id = made
    FakeAi(monkeypatch, changes(("nope", "x")), changes(("nope again", "x")))
    chat = send(alice, workspace, draft_id, "Rename the title")
    assert "change could not be applied to the page. Try again" in chat
    assert "find text of change" not in chat


def test_checking_while_working_leaves_the_save_box_alone(alice, made, monkeypatch):
    workspace, draft_id = made
    release = threading.Event()

    def slow():
        release.wait(10)
        return changes(("color: blue", "color: green"))

    FakeAi(monkeypatch, slow)
    asked = alice.post(
        f"{base(workspace, draft_id)}/ask/", {"request": "Green"}, **HX
    ).content.decode()
    assert 'id="dash-ai-save"' in asked and 'hx-swap-oob="true"' in asked  # buttons now disabled
    polled = alice.get(f"{base(workspace, draft_id)}/status/", **HX).content.decode()
    assert "Working…" in polled and 'id="dash-ai-save"' not in polled
    release.set()
    the_draft(alice, workspace, draft_id).job.thread.join(10)
    done = alice.get(f"{base(workspace, draft_id)}/status/", **HX).content.decode()
    assert 'id="dash-ai-save"' in done and 'hx-swap-oob="true"' in done
    shown = alice.get(f"{base(workspace, draft_id)}/").content.decode()
    assert shown.count('id="dash-ai-save"') == 1 and "hx-swap-oob" not in shown


def test_save_on_a_gone_draft_replaces_the_chat(alice):
    workspace = workspace_with_sales(alice)
    start_draft(alice, workspace)
    said = alice.post(f"{base(workspace, 'nosuchdraft')}/save/", {"mode": "new", "name": "X"}, **HX)
    assert "This draft is gone" in said.content.decode()
    assert said["HX-Retarget"] == "#dash-ai-chat" and said["HX-Reswap"] == "outerHTML"


def test_an_older_claude_model_is_asked_again_with_its_own_answer_limit(monkeypatch):
    bodies = []
    refused = {"error": {"message": "max_tokens: 16000 > 8192, which is the maximum allowed"}}
    answer = {"content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn"}

    def fake_send(method, url, headers, data, timeout):
        bodies.append(json.loads(data))
        if len(bodies) == 1:
            return 400, json.dumps(refused).encode()
        return 200, json.dumps(answer).encode()

    monkeypatch.setattr(providers, "send_request", fake_send)
    settings = providers.AiSettings("claude", "", KEY, "claude-3-5-sonnet")
    text = providers.chat(settings, "s", [{"role": "user", "content": "hi"}], 5, 16000)
    assert text == "ok" and [body["max_tokens"] for body in bodies] == [16000, 8192]
