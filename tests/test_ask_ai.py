"""Phase 24: Ask AI about a workspace — the button, the chat page, text, table and chart answers,
"How was this calculated?", one retry, the 10-message chat, safety. Fake AI replies only."""

import json
import logging
from decimal import Decimal

import pytest
from django.contrib.staticfiles import finders
from django.test import RequestFactory

from findata import ask
from findata.models import Workspace
from findata.rules import sqlguard
from findata.transform.ai import providers
from findata.transform.state import registry
from tests.test_workspaces import browser, new_workspace, upload

pytestmark = pytest.mark.django_db

KEY = "sk-secret-KEY-123456"
HX = {"HTTP_HX_REQUEST": "true"}
MODELS = {"data": [{"id": "claude-opus-5-5"}]}
TOP_CUSTOMER = 'SELECT "Customer ID", SUM("Sales") AS "Total sales" FROM "sales" GROUP BY 1 ORDER BY 2 DESC LIMIT 1'
BY_REGION = 'SELECT "Region", SUM("Sales") AS "Total sales" FROM "sales" GROUP BY 1 ORDER BY 1'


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
def alice():
    return browser("alice")


class FakeAi:
    """Scripted AI answers, in order; records what was sent."""

    def __init__(self, monkeypatch, *answers):
        self.answers = list(answers)
        self.sent = []  # (system, messages)
        monkeypatch.setattr(ask, "chat", self)

    def __call__(self, settings, system, messages, timeout):
        self.sent.append((system, [dict(message) for message in messages]))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def sql_reply(sql):
    return json.dumps({"sql": sql})


def set_up_ai(client, monkeypatch):
    """Test connection, then Save a model, through the shared setup box (place=rules)."""
    monkeypatch.setattr(
        providers, "send_request", lambda *args, **kwargs: (200, json.dumps(MODELS).encode())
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
            "model": "claude-opus-5-5",
            "place": "rules",
            "candidate_id": store.ai_candidate.candidate_id,
        },
        **HX,
    )


def workspace_with_sales(client) -> Workspace:
    space = new_workspace(client)
    upload(client, space)
    return Workspace.objects.get(pk=int(space[1:]))


def ask_question(client, workspace, question):
    return client.post(
        f"/findata/workspaces/{workspace.pk}/ask/question/", {"question": question}, **HX
    ).content.decode()


# ---------- the button ----------


def test_the_row_has_ask_ai_before_open_and_greyed_without_tables(alice):
    empty = Workspace.objects.get(pk=int(new_workspace(alice, "Empty")[1:]))
    full = workspace_with_sales(alice)
    listed = alice.get("/findata/workspaces/").content.decode()
    assert f'href="/findata/workspaces/{full.pk}/ask/"' in listed
    assert f"/findata/workspaces/{empty.pk}/ask/" not in listed
    assert "Load a table first, then ask questions about it." in listed
    row = listed[listed.index(f"/findata/workspaces/{full.pk}/ask/") :]
    assert row.index("✨ Ask AI") < row.index(">Open<")


def test_a_read_only_person_sees_it_and_can_open_the_chat(alice, settings):
    workspace = workspace_with_sales(alice)
    settings.FINDATA = {**settings.FINDATA, "CAN_UPLOAD": "tests.test_workspaces.nobody"}
    viewer = browser("vera")
    assert (
        f"/findata/workspaces/{workspace.pk}/ask/"
        in viewer.get("/findata/workspaces/").content.decode()
    )
    page = viewer.get(f"/findata/workspaces/{workspace.pk}/ask/")
    assert page.status_code == 200 and "Asking about:" in page.content.decode()


def test_another_companys_workspace_is_refused(alice):
    workspace = workspace_with_sales(alice)
    other = browser("olga", company="globex")
    assert other.get(f"/findata/workspaces/{workspace.pk}/ask/").status_code == 404
    assert (
        other.post(
            f"/findata/workspaces/{workspace.pk}/ask/question/", {"question": "x"}
        ).status_code
        == 404
    )


def test_the_chat_never_takes_the_edit_lock(alice):
    workspace = workspace_with_sales(alice)
    alice.post(f"/findata/workspaces/{workspace.pk}/done/")
    bob = browser("bob")
    bob.get(f"/findata/workspaces/{workspace.pk}/ask/")
    assert Workspace.objects.get(pk=workspace.pk).lock_by == ""


# ---------- the page and settings ----------


def test_without_ai_the_settings_open_and_the_box_is_off(alice):
    workspace = workspace_with_sales(alice)
    page = alice.get(f"/findata/workspaces/{workspace.pk}/ask/").content.decode()
    assert "Pick your AI and paste its key to start" in page
    assert 'x-init="$el.showModal()"' in page
    assert 'hx-get="/transform/ai/?place=rules"' in page
    assert 'name="question"' in page and "disabled>" in page
    assert ask_question(alice, workspace, "Top customer?").count("Set up the AI first") == 1


def test_the_ai_setup_is_shared_with_transform(alice, monkeypatch):
    workspace = workspace_with_sales(alice)
    set_up_ai(alice, monkeypatch)
    page = alice.get(f"/findata/workspaces/{workspace.pk}/ask/").content.decode()
    assert "Pick your AI and paste its key to start" not in page
    assert KEY not in page


# ---------- answers ----------


def test_a_text_answer_with_one_row_and_how_it_was_calculated(alice, monkeypatch):
    workspace = workspace_with_sales(alice)
    set_up_ai(alice, monkeypatch)
    fake = FakeAi(monkeypatch, sql_reply(TOP_CUSTOMER), "C3 had the highest sales: 4,100.")
    chat = ask_question(alice, workspace, "Which customer had the highest sales?")
    assert "C3 had the highest sales: 4,100." in chat
    assert "How was this calculated?" in chat and "GROUP BY 1" in chat
    assert "Search this answer" in chat  # one row, two columns: a table
    explain = fake.sent[1][1][-1]["content"]
    assert "Customer ID | Total sales" in explain and "C3 | 4100" in explain


def test_a_single_value_has_no_table(alice, monkeypatch):
    workspace = workspace_with_sales(alice)
    set_up_ai(alice, monkeypatch)
    FakeAi(monkeypatch, sql_reply('SELECT count(*) AS "Rows" FROM "sales"'), "There are 6 rows.")
    chat = ask_question(alice, workspace, "How many rows?")
    assert "There are 6 rows." in chat and "Search this answer" not in chat


def test_the_table_sorts_pages_and_downloads_csv(alice, monkeypatch):
    workspace = workspace_with_sales(alice)
    set_up_ai(alice, monkeypatch)
    FakeAi(monkeypatch, sql_reply(BY_REGION), "North leads.")
    ask_question(alice, workspace, "Sales by region")
    store = registry.get(alice.session[ask.session_key(workspace.pk)])
    turn = ask.turns(store)[0]
    url = f"/findata/workspaces/{workspace.pk}/ask/rows/{turn.turn_id}/"
    sorted_table = alice.get(
        url, {"sort": "-c1"}, HTTP_HX_REQUEST="true", HTTP_HX_TARGET=f"ask-{turn.turn_id}"
    )
    text = sorted_table.content.decode()
    assert text.index("East") < text.index("North")
    csv = b"".join(alice.get(url, {"export": "csv"}).streaming_content).decode()
    assert "Region,Total sales" in csv and "South" in csv


def test_a_question_back_or_a_plain_answer_runs_no_query(alice, monkeypatch):
    workspace = workspace_with_sales(alice)
    set_up_ai(alice, monkeypatch)
    FakeAi(monkeypatch, json.dumps({"question": "Sales before or after cost?"}))
    chat = ask_question(alice, workspace, "Profit?")
    assert "Sales before or after cost?" in chat and "How was this calculated?" not in chat


# ---------- what the AI sees ----------


def test_the_ai_sees_names_descriptions_relationships_never_rows(alice, monkeypatch):
    workspace = workspace_with_sales(alice)
    space = f"w{workspace.pk}"
    alice.post(
        f"/transform/columns/note/?space={space}",
        {"table": "sales", "column": "Sales", "note": "Invoice value before tax"},
    )
    alice.post(
        f"/transform/relationships/add/?space={space}",
        {
            "parent_table": "sales",
            "parent_column": "Invoice",
            "child_table": "sales",
            "child_column": "Customer ID",
        },
    )
    set_up_ai(alice, monkeypatch)
    fake = FakeAi(monkeypatch, sql_reply(TOP_CUSTOMER), "C3.")
    ask_question(alice, workspace, "Top customer?")
    system = fake.sent[0][0]
    assert 'Table "sales" (6 rows)' in system and '"Sales" (number)' in system
    assert '"sales"."Invoice" → "sales"."Customer ID"' in system
    assert '"Sales" (number): Invoice value before tax' in system
    assert "INV-1" not in system and "Asha" not in system and "INV-1" not in str(fake.sent[0][1])


def test_at_most_50_answer_rows_go_to_the_ai(alice, monkeypatch):
    workspace = workspace_with_sales(alice)
    set_up_ai(alice, monkeypatch)
    store = ask.chat_store(_request(alice), workspace)
    numbers = "SELECT n FROM (SELECT unnest(range(120)) AS n) AS numbers"
    fake = FakeAi(monkeypatch, sql_reply(numbers), "120 numbers.")
    settings = providers.AiSettings("claude", api_key=KEY, model="m")
    turn = ask.ask(store, settings, "Numbers?", 5)
    assert turn.total == 120 and len(turn.rows) == 120
    explain = fake.sent[1][1][-1]["content"]
    assert "The first 50 are below." in explain and "\n49\n" in explain and "\n50\n" not in explain


# ---------- charts ----------


def chart_reply(sql, chart):
    return json.dumps({"sql": sql, "chart": chart})


def test_a_chart_answer_draws_with_the_rows_a_click_away(alice, monkeypatch):
    workspace = workspace_with_sales(alice)
    set_up_ai(alice, monkeypatch)
    bar = {"type": "bar", "x": "Region", "y": ["Total sales"]}
    FakeAi(monkeypatch, chart_reply(BY_REGION, bar), "East sold the most.")
    chat = ask_question(alice, workspace, "Chart of sales by region")
    turn = ask.turns(registry.get(alice.session[ask.session_key(workspace.pk)]))[0]
    assert turn.chart == {
        "type": "bar",
        "x_name": "Region",
        "series": [{"name": "Total sales", "values": [4100.0, 2600.0, 2500.0, None]}],
        "labels": ["East", "North", "South", "West"],
    }
    assert f'id="ask-chart-{turn.turn_id}"' in chat and "askChart(" in chat
    assert "See the rows" in chat and "Search this answer" in chat  # the table, folded
    assert "How was this calculated?" in chat and "East sold the most." in chat


def test_the_page_loads_chart_js_from_the_app_itself(alice):
    workspace = workspace_with_sales(alice)
    page = alice.get(f"/findata/workspaces/{workspace.pk}/ask/").content.decode()
    assert '<script src="/static/findata/vendor/chart-4.6.3.umd.min.js">' in page
    assert finders.find("findata/vendor/chart-4.6.3.umd.min.js")
    assert finders.find("findata/ask_chart.js")


@pytest.mark.parametrize(
    "chart",
    [
        {"type": "bar", "x": "Area", "y": ["Total sales"]},  # no such column
        {"type": "bar", "x": "Region", "y": ["Region"]},  # text, not numbers
        {"type": "donut", "x": "Region", "y": ["Total sales"]},  # not a chart type
        {"type": "combo", "x": "Region", "y": ["Total sales"]},  # combo needs 2 values
        {"type": "scatter", "x": "Region", "y": ["Total sales"]},  # scatter x must be numbers
        "bar",
    ],
)
def test_a_chart_that_does_not_fit_shows_the_table(alice, monkeypatch, chart):
    workspace = workspace_with_sales(alice)
    set_up_ai(alice, monkeypatch)
    FakeAi(monkeypatch, chart_reply(BY_REGION, chart), "East leads.")
    chat = ask_question(alice, workspace, "Chart of sales by region")
    assert "askChart(" not in chat and "Search this answer" in chat
    if isinstance(chart, dict):
        assert ask.CHART_MISFIT in chat.replace("&#x27;", "'")


def test_too_many_points_shows_a_table_and_a_hint():
    rows = [(number, number * 2) for number in range(501)]
    chart, note = ask.chart_for(
        {"type": "line", "x": "n", "y": ["double"]}, ["n", "double"], rows, 501
    )
    assert chart is None and "Too many points for a chart (501" in note and "by month" in note
    chart, note = ask.chart_for(
        {"type": "line", "x": "n", "y": ["double"]}, ["n", "double"], rows[:500], 500
    )
    assert chart["type"] == "line" and len(chart["labels"]) == 500 and note == ""


def test_a_big_or_negative_pie_becomes_bars_and_a_scatter_keeps_numbers():
    nine = [(f"P{number}", number + 1) for number in range(9)]
    pie = {"type": "pie", "x": "Party", "y": ["Sales"]}
    assert ask.chart_for(pie, ["Party", "Sales"], nine, 9)[0]["type"] == "hbar"
    assert ask.chart_for(pie, ["Party", "Sales"], nine[:8], 8)[0]["type"] == "pie"
    assert ask.chart_for(pie, ["Party", "Sales"], [("A", 5), ("B", -1)], 2)[0]["type"] == "hbar"
    scatter, _ = ask.chart_for(
        {"type": "scatter", "x": "Cost", "y": "Sales"},  # one y as text is fine
        ["Cost", "Sales"],
        [(Decimal("800.50"), 1200), (650, None)],
        2,
    )
    assert scatter["x_values"] == [800.5, 650.0] and scatter["series"][0]["values"] == [
        1200.0,
        None,
    ]


def test_a_follow_up_sends_the_chart_back_to_the_ai(alice, monkeypatch):
    workspace = workspace_with_sales(alice)
    set_up_ai(alice, monkeypatch)
    bar = {"type": "bar", "x": "Region", "y": ["Total sales"]}
    pie = {**bar, "type": "pie"}
    fake = FakeAi(
        monkeypatch,
        chart_reply(BY_REGION, bar),
        "East leads.",
        chart_reply(BY_REGION, pie),
        "As a pie.",
    )
    ask_question(alice, workspace, "Chart of sales by region")
    chat = ask_question(alice, workspace, "Make it a pie")
    earlier = json.loads(fake.sent[2][1][1]["content"])
    assert earlier["chart"] == bar
    assert '"type": "pie"' in chat and chat.count("askChart(") == 2


def test_a_retry_keeps_the_chart_and_a_misfit_is_not_sent_back(alice, monkeypatch):
    workspace = workspace_with_sales(alice)
    set_up_ai(alice, monkeypatch)
    bar = {"type": "bar", "x": "Region", "y": ["Total sales"]}
    bad = 'SELECT "Area", SUM("Sales") AS "Total sales" FROM "sales" GROUP BY 1'
    misfit = {"type": "combo", "x": "Region", "y": ["Total sales"]}
    fake = FakeAi(
        monkeypatch,
        chart_reply(bad, bar),
        sql_reply(BY_REGION),  # fixed, chart left out
        "East leads.",
        chart_reply(BY_REGION, misfit),
        "As a table.",
        sql_reply(BY_REGION),
        "Same again.",
    )
    assert "askChart(" in ask_question(alice, workspace, "Chart of sales by region")
    ask_question(alice, workspace, "With cost on it")
    ask_question(alice, workspace, "Again")
    history = [json.loads(m["content"]) for m in fake.sent[5][1] if m["role"] == "assistant"]
    assert history[0]["chart"] == bar and "chart" not in history[1]


def test_a_chart_with_duplicate_names_or_too_many_bars_is_a_table():
    columns = ["Region", "Total", "Total"]
    assert ask.chart_for(
        {"type": "bar", "x": "Region", "y": ["Total"]}, columns, [("East", 1, 2)], 1
    ) == (None, ask.CHART_MISFIT)
    rows = [(f"C{number}", number) for number in range(101)]
    chart, note = ask.chart_for({"type": "pie", "x": "C", "y": ["S"]}, ["C", "S"], rows, 101)
    assert chart is None and "Too many bars to read (101" in note
    chart, _ = ask.chart_for({"type": "hbar", "x": "C", "y": ["S"]}, ["C", "S"], rows[:100], 100)
    assert chart["type"] == "hbar"


# ---------- retry and problems ----------


def test_a_failed_query_is_sent_back_once_then_works(alice, monkeypatch):
    workspace = workspace_with_sales(alice)
    set_up_ai(alice, monkeypatch)
    fake = FakeAi(
        monkeypatch, sql_reply('SELECT "Nope" FROM "sales"'), sql_reply(BY_REGION), "North leads."
    )
    chat = ask_question(alice, workspace, "Sales by region")
    assert "North leads." in chat and "tried once more" in chat
    assert "That did not work" in fake.sent[1][1][-1]["content"]


def test_two_failures_show_a_plain_message_and_the_query(alice, monkeypatch):
    workspace = workspace_with_sales(alice)
    set_up_ai(alice, monkeypatch)
    FakeAi(
        monkeypatch,
        sql_reply('DELETE FROM "sales"'),
        sql_reply("SELECT * FROM read_csv('/etc/passwd')"),
    )
    chat = ask_question(alice, workspace, "Delete everything")
    assert "The AI could not write a query that works" in chat
    assert "read_csv" in chat and "The query that did not work" in chat
    assert 'value="Delete everything"' in chat or ">Delete everything</textarea>" in chat


def test_the_guard_refuses_changes_files_and_hidden_tables(alice):
    workspace = workspace_with_sales(alice)
    store = ask.chat_store(_request(alice), workspace)
    for bad in ('DELETE FROM "sales"', "SELECT * FROM read_csv('x.csv')", "SELECT * FROM t0"):
        with pytest.raises(sqlguard.SqlRefused):
            sqlguard.run(store.ask_duck, bad, store.ask_sources, {}, 5)


def test_a_provider_failure_says_so_plainly(alice, monkeypatch):
    workspace = workspace_with_sales(alice)
    set_up_ai(alice, monkeypatch)
    FakeAi(monkeypatch, providers.AiFailed("Claude says the API key is wrong."))
    chat = ask_question(alice, workspace, "Top customer?")
    assert "Claude says the API key is wrong. Check ⚙ Settings" in chat


def test_the_explanation_failing_still_shows_the_rows(alice, monkeypatch):
    workspace = workspace_with_sales(alice)
    set_up_ai(alice, monkeypatch)
    FakeAi(monkeypatch, sql_reply(BY_REGION), providers.AiFailed("No answer in time."))
    chat = ask_question(alice, workspace, "Sales by region")
    assert "The query found 4 rows." in chat and "Search this answer" in chat


# ---------- the chat ----------


def test_the_chat_keeps_10_messages_and_sends_them_back(alice, monkeypatch):
    workspace = workspace_with_sales(alice)
    set_up_ai(alice, monkeypatch)
    replies = []
    for number in range(6):
        replies += [json.dumps({"answer": f"Answer {number}"})]
    fake = FakeAi(monkeypatch, *replies)
    for number in range(6):
        chat = ask_question(alice, workspace, f"Question {number}")
    assert "Question 0" not in chat and "Question 1" in chat and "Question 5" in chat
    sent = fake.sent[-1][1]
    assert len(sent) == 11 and sent[0]["content"] == "Question 0"  # 10 kept + the new question


def test_new_chat_clears_it_and_refresh_keeps_it(alice, monkeypatch):
    workspace = workspace_with_sales(alice)
    set_up_ai(alice, monkeypatch)
    FakeAi(monkeypatch, json.dumps({"answer": "Hello there"}))
    ask_question(alice, workspace, "Hi")
    assert "Hello there" in alice.get(f"/findata/workspaces/{workspace.pk}/ask/").content.decode()
    cleared = alice.post(f"/findata/workspaces/{workspace.pk}/ask/new/", **HX).content.decode()
    assert "Hello there" not in cleared


def test_the_chat_reads_the_last_saved_tables(alice, monkeypatch):
    workspace = workspace_with_sales(alice)
    alice.get(f"/findata/workspaces/{workspace.pk}/ask/")
    upload(alice, f"w{workspace.pk}", name="customers.csv", text="Customer ID,Name\nC1,Asha\n")
    store = ask.chat_store(_request(alice), workspace)
    assert set(store.ask_sources) == {"sales", "customers"}


def test_deleting_the_workspace_drops_its_chat(alice):
    workspace = workspace_with_sales(alice)
    alice.get(f"/findata/workspaces/{workspace.pk}/ask/")
    key = ask.session_key(workspace.pk)
    assert key in alice.session
    alice.post(f"/findata/workspaces/{workspace.pk}/delete/", {"confirm": workspace.name})
    assert key not in alice.session


def test_the_key_is_never_logged(alice, monkeypatch, caplog):
    workspace = workspace_with_sales(alice)
    with caplog.at_level(logging.DEBUG):
        set_up_ai(alice, monkeypatch)
        FakeAi(monkeypatch, sql_reply(BY_REGION), "North leads.")
        chat = ask_question(alice, workspace, "Sales by region")
    assert KEY not in caplog.text and KEY not in chat


def _request(client):
    request = RequestFactory().get("/")
    request.session = client.session
    return request
