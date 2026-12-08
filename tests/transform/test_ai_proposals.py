"""Transform with AI, phase B: request -> suggested steps -> review -> Accept. Fake AI only."""

import json
import logging
from dataclasses import replace

import pytest

from findata.transform import state
from findata.transform.ai import providers
from findata.transform.ai.catalogue import catalogue_text
from findata.transform.ai.prompt import user_message
from findata.transform.ai.proposal import parse_reply, read_proposal
from findata.transform.ai.providers import AiFailed, AiSettings, chat
from findata.transform.engine.registry import OPERATION_REGISTRY

from .conftest import store_of

KEY = "sk-secret-KEY-123456"
HX = {"HTTP_HX_REQUEST": "true"}
pytestmark = pytest.mark.django_db

MARGIN = {
    "operation": "add_calculated_column",
    "inputs": {"source": "sales"},
    "params": {"new_column": "Margin", "expression": "[Sales] - [Cost]"},
    "output": {"mode": "in_place"},
    "explain": "Sales minus cost.",
}
DOUBLE_MARGIN = {  # uses the column MARGIN makes
    "operation": "add_calculated_column",
    "inputs": {"source": "sales"},
    "params": {"new_column": "Margin2", "expression": "[Margin] * 2"},
}


def answer(*steps, explain="Here you go."):
    return json.dumps({"steps": list(steps), "explain": explain})


class FakeAi:
    """Stands in for providers.send_request: answers like Claude, records what was sent."""

    def __init__(self, *answers, status=200):
        self.answers, self.status, self.sent = list(answers), status, []

    def __call__(self, method, url, headers, body, timeout):
        self.sent.append({"url": url, "headers": headers, "body": json.loads(body or b"{}")})
        text = self.answers.pop(0) if self.answers else answer(MARGIN)
        reply = {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn"}
        return self.status, json.dumps(reply).encode()

    @property
    def last_message(self) -> str:
        return self.sent[-1]["body"]["messages"][-1]["content"]


@pytest.fixture
def fake_ai(monkeypatch):
    def install(*answers, status=200):
        fake = FakeAi(*answers, status=status)
        monkeypatch.setattr(providers, "send_request", fake)
        return fake

    return install


@pytest.fixture
def ready(loaded):
    """sales + customers loaded, and the AI set up (Claude, with a model)."""
    store_of(loaded).ai_settings = AiSettings("claude", api_key=KEY, model="claude-opus-5-5")
    return loaded


def ask(client, text="margin = sales - cost", **extra):
    return client.post("/transform/ai/ask/", {"request": text, "samples": "on", **extra}, **HX)


def proposal_of(client):
    return store_of(client).ai_proposal


# ---------- reading the answer ----------


def test_parse_reply_tolerates_fences_and_chatter():
    assert parse_reply('```json\n{"steps": []}\n```') == {"steps": []}
    assert parse_reply('Sure! Here it is: {"question": "Which?"} Hope that helps.') == {
        "question": "Which?"
    }


@pytest.mark.parametrize("text", ["", "no json here", "[1, 2]", '{"steps": [}'])
def test_parse_reply_refuses_broken_answers(text):
    with pytest.raises(AiFailed, match="not in the form"):
        parse_reply(text)


def test_valid_step_is_checked_on_a_copy(loaded):
    store = store_of(loaded)
    before = list(store.result["sales"].frame.columns)
    proposal = read_proposal({"steps": [MARGIN]}, "margin", store.result)
    item = proposal.steps[0]
    assert proposal.ready and item.ok
    assert item.step["params"] == {"new_column": "Margin", "expression": "[Sales] - [Cost]"}
    assert item.step["output"] == {"mode": "in_place", "name": "sales"}
    assert list(store.result["sales"].frame.columns) == before  # the real table is untouched


def test_later_step_can_use_a_column_an_earlier_one_makes(loaded):
    proposal = read_proposal({"steps": [MARGIN, DOUBLE_MARGIN]}, "x", store_of(loaded).result)
    assert [item.ok for item in proposal.steps] == [True, True]


def test_unknown_column_is_caught_before_accept(loaded):
    wrong = {**MARGIN, "params": {"new_column": "M", "expression": "[Salez] - [Cost]"}}
    proposal = read_proposal({"steps": [wrong]}, "x", store_of(loaded).result)
    assert not proposal.ready
    assert "Salez" in proposal.steps[0].error


def test_unknown_step_type_is_marked(loaded):
    proposal = read_proposal({"steps": [{"operation": "run_python"}]}, "x", store_of(loaded).result)
    item = proposal.steps[0]
    assert item.step is None and "run_python" in item.problem and not proposal.ready


def test_missing_setting_keeps_the_step_to_edit(loaded):
    half = {**MARGIN, "params": {"new_column": "Margin"}}
    proposal = read_proposal({"steps": [half]}, "x", store_of(loaded).result)
    item = proposal.steps[0]
    assert item.step is not None and "Formula" in item.problem and not proposal.ready


def test_values_are_shaped_like_the_form_posts_them(loaded):
    drop = {
        "operation": "drop_columns",
        "inputs": {"source": ["sales"]},
        "params": {"columns": "Cost"},
    }
    sort = {
        "operation": "sort_rows",
        "inputs": {"source": "sales"},
        "params": {"order": {"column": "Sales", "direction": "desc"}},
    }
    proposal = read_proposal({"steps": [drop, sort]}, "x", store_of(loaded).result)
    assert proposal.steps[0].step["params"]["columns"] == ["Cost"]
    assert proposal.steps[0].step["inputs"] == {"source": "sales"}
    assert proposal.steps[1].step["params"]["order"] == [{"column": "Sales", "direction": "desc"}]
    assert proposal.ready


def test_new_table_gets_a_free_name(loaded):
    group = {
        "operation": "groupby_aggregate",
        "inputs": {"source": "sales"},
        "params": {"group_by": ["Region"], "calculations": [{"column": "Sales", "calc": "sum"}]},
        "output": {"mode": "new"},
    }
    proposal = read_proposal({"steps": [group]}, "x", store_of(loaded).result)
    assert proposal.steps[0].step["output"]["mode"] == "new"
    assert proposal.steps[0].step["output"]["name"] not in ("", "sales")


def test_question_with_choices(loaded):
    reply = {"question": "Which salary?", "choices": ["Basic", "Gross", 3, ""]}
    proposal = read_proposal(reply, "x", store_of(loaded).result)
    assert proposal.question == "Which salary?" and proposal.choices == ["Basic", "Gross"]
    assert not proposal.steps


def test_neither_steps_nor_question_is_refused(loaded):
    with pytest.raises(AiFailed, match="no steps"):
        read_proposal({"explain": "hmm"}, "x", store_of(loaded).result)


# ---------- what is sent ----------


def test_catalogue_lists_every_step_type():
    text = catalogue_text()
    ready = [name for name, spec in OPERATION_REGISTRY.items() if spec.ai_ready]
    assert all(f"- {operation}:" in text for operation in ready)
    assert "- reconcile:" not in text  # Phase 19: not offered to Ask AI yet


def test_samples_off_sends_no_rows(loaded):
    tables = store_of(loaded).result
    with_rows = user_message("x", tables, [], [], sample_rows=5)
    without = user_message("x", tables, [], [], sample_rows=0)
    assert "INV-1" in with_rows and "INV-1" not in without
    assert '"Sales" (number)' in without  # names and types are always sent


def test_pins_and_existing_steps_are_sent(loaded):
    store = store_of(loaded)
    message = user_message("x", store.result, [MARGIN], [("sales", "Cost")], sample_rows=0)
    assert '- table sales: "Cost"' in message and "1. " in message


# ---------- providers: chat ----------


def _reply(body):
    def send(method, url, headers, data, timeout):
        send.call = {"method": method, "url": url, "headers": headers, "body": json.loads(data)}
        return 200, json.dumps(body).encode()

    return send


def test_claude_chat(monkeypatch):
    send = _reply({"content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn"})
    monkeypatch.setattr(providers, "send_request", send)
    settings = AiSettings("claude", api_key=KEY, model="m1")
    assert chat(settings, "rules", [{"role": "user", "content": "q"}], 5) == "hi"
    assert send.call["url"].endswith("/v1/messages") and send.call["method"] == "POST"
    assert send.call["body"]["system"] == "rules" and send.call["body"]["model"] == "m1"


def test_gemini_chat_skips_thoughts(monkeypatch):
    parts = [{"text": "thinking…", "thought": True}, {"text": '{"steps": []}'}]
    send = _reply({"candidates": [{"content": {"parts": parts}, "finishReason": "STOP"}]})
    monkeypatch.setattr(providers, "send_request", send)
    settings = AiSettings("gemini", api_key=KEY, model="gemini-2.5-pro")
    assert chat(settings, "rules", [{"role": "user", "content": "q"}], 5) == '{"steps": []}'
    assert send.call["url"].endswith("/models/gemini-2.5-pro:generateContent")
    assert KEY not in send.call["url"] and send.call["headers"]["x-goog-api-key"] == KEY


def test_openai_chat_puts_rules_first(monkeypatch):
    send = _reply({"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})
    monkeypatch.setattr(providers, "send_request", send)
    settings = AiSettings("openai", base_url="http://localhost:11434/v1", model="llama3")
    assert chat(settings, "rules", [{"role": "user", "content": "q"}], 5) == "ok"
    assert send.call["url"] == "http://localhost:11434/v1/chat/completions"
    assert send.call["body"]["messages"][0] == {"role": "system", "content": "rules"}
    assert "Authorization" not in send.call["headers"]  # no key for a local server


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"content": [{"type": "text", "text": "{"}], "stop_reason": "max_tokens"}, "cut off"),
        ({"content": []}, "empty answer"),
    ],
)
def test_chat_cut_off_or_empty(monkeypatch, body, message):
    monkeypatch.setattr(providers, "send_request", _reply(body))
    with pytest.raises(AiFailed, match=message):
        chat(AiSettings("claude", api_key=KEY, model="m"), "r", [], 5)


def test_chat_error_shows_provider_words_without_key(monkeypatch, caplog):
    body = {"error": {"message": f"Your credit balance is too low ({KEY})."}}
    monkeypatch.setattr(providers, "send_request", lambda *args: (400, json.dumps(body).encode()))
    with caplog.at_level(logging.DEBUG), pytest.raises(AiFailed) as raised:
        chat(AiSettings("claude", api_key=KEY, model="m"), "r", [], 5)
    assert "credit balance is too low" in str(raised.value)
    assert KEY not in str(raised.value) and KEY not in caplog.text


def test_chat_needs_a_model():
    with pytest.raises(AiFailed, match="Pick a model"):
        chat(AiSettings("claude", api_key=KEY), "r", [], 5)


# ---------- pages: ask, review, accept ----------


def test_ask_shows_steps_and_changes_nothing(ready, fake_ai):
    fake_ai(answer(MARGIN))
    store = store_of(ready)
    page = ask(ready).content.decode()
    assert "Sales minus cost." in page and "Accept 1 step" in page
    assert store.steps == [] and "Margin" not in store.result["sales"].frame.columns


def test_accept_adds_exactly_the_suggested_steps(ready, fake_ai):
    fake_ai(answer(MARGIN, DOUBLE_MARGIN))
    ask(ready)
    proposal = proposal_of(ready)
    suggested = [item.step for item in proposal.steps]
    response = ready.post("/transform/ai/accept/", {"proposal_id": proposal.proposal_id}, **HX)
    store = store_of(ready)
    assert response.status_code == 204 and "HX-Redirect" in response
    assert store.steps == suggested and store.ai_proposal is None
    assert {"Margin", "Margin2"} <= set(store.result["sales"].frame.columns)


def test_accept_refused_while_a_step_is_wrong(ready, fake_ai):
    wrong = {**MARGIN, "params": {"new_column": "M", "expression": "[Nope] + 1"}}
    fake_ai(answer(MARGIN, wrong), answer(MARGIN, wrong))  # wrong after the retry too
    page = ask(ready).content.decode()
    assert "Fix or remove the steps marked in red" in page
    proposal = proposal_of(ready)
    response = ready.post("/transform/ai/accept/", {"proposal_id": proposal.proposal_id}, **HX)
    assert "Fix or remove" in response.content.decode() and store_of(ready).steps == []


def test_accept_is_all_or_nothing(ready, fake_ai, monkeypatch):
    fake_ai(answer(MARGIN, DOUBLE_MARGIN))
    ask(ready)
    store = store_of(ready)
    real_run = state.apply_steps_with_report

    def second_fails(uploads, steps):  # the real run fails at suggested step 2
        result, outcomes = real_run(uploads, steps)
        return result, [outcomes[0], replace(outcomes[1], status="failed", message="Too big.")]

    monkeypatch.setattr(state, "apply_steps_with_report", second_fails)
    response = ready.post(
        "/transform/ai/accept/", {"proposal_id": store.ai_proposal.proposal_id}, **HX
    )
    assert "Suggested step 2: Too big." in response.content.decode()
    assert store.steps == [] and "Margin" not in store.result["sales"].frame.columns
    assert store.ai_proposal is not None  # kept, to fix and try again


def test_accept_after_existing_steps_runs_once(ready, fake_ai, monkeypatch):
    fake_ai(answer(MARGIN, DOUBLE_MARGIN))
    store = store_of(ready)
    ready.post(
        "/transform/step/save/",
        {"operation": "drop_columns", "in_source": "customers", "p_columns": "City"},
        **HX,
    )
    assert len(store.steps) == 1
    ask(ready)
    runs = []
    real_run = state.apply_steps_with_report
    monkeypatch.setattr(
        state, "apply_steps_with_report", lambda u, s: runs.append(len(s)) or real_run(u, s)
    )
    ready.post("/transform/ai/accept/", {"proposal_id": store.ai_proposal.proposal_id}, **HX)
    assert len(store.steps) == 3 and runs == [3]


def test_dry_run_is_reused_until_something_changes(ready, fake_ai, monkeypatch):
    fake_ai(answer(MARGIN))
    ask(ready)
    store = store_of(ready)
    runs = []
    real_check = state.check_steps
    monkeypatch.setattr(state, "check_steps", lambda *a: runs.append(1) or real_check(*a))
    for _ in range(3):
        ready.get("/transform/ai/", **HX)
    assert runs == []  # the dry run made when asking is reused
    pid = store.ai_proposal.proposal_id
    ready.post("/transform/ai/step/setting/", {"proposal_id": pid, "index": 0, "param": "x"}, **HX)
    ready.post(
        "/transform/step/save/",
        {"operation": "drop_columns", "in_source": "customers", "p_columns": "City"},
        **HX,
    )
    ready.get("/transform/ai/", **HX)
    assert runs == [1]  # the tables changed: checked again once


def test_remove_then_accept(ready, fake_ai):
    wrong = {**MARGIN, "params": {"new_column": "M", "expression": "[Nope] + 1"}}
    fake_ai(answer(MARGIN, wrong), answer(MARGIN, wrong))
    ask(ready)
    pid = proposal_of(ready).proposal_id
    page = ready.post("/transform/ai/step/remove/", {"proposal_id": pid, "index": 1}, **HX)
    assert "Accept 1 step" in page.content.decode() and proposal_of(ready).ready


def test_change_column_from_the_dropdown(ready, fake_ai):
    bad = {
        "operation": "rename_column",
        "inputs": {"source": "sales"},
        "params": {"column": "Revenue", "new_name": "Amount"},
    }
    fake_ai(answer(bad), answer(bad))
    page = ask(ready).content.decode()
    assert "Revenue (not found)" in page and not proposal_of(ready).ready
    pid = proposal_of(ready).proposal_id
    data = {"proposal_id": pid, "index": 0, "param": "column", "value": "Sales"}
    ready.post("/transform/ai/step/setting/", data, **HX)
    item = proposal_of(ready).steps[0]
    assert item.step["params"]["column"] == "Sales" and item.ok


def test_only_column_settings_change_from_the_dropdown(ready, fake_ai):
    fake_ai(answer(MARGIN))
    ask(ready)
    pid = proposal_of(ready).proposal_id
    data = {"proposal_id": pid, "index": 0, "param": "expression", "value": "1"}
    page = ready.post("/transform/ai/step/setting/", data, **HX).content.decode()
    assert "Use Edit" in page
    assert proposal_of(ready).steps[0].step["params"]["expression"] == "[Sales] - [Cost]"


def test_edit_a_suggested_step_in_the_step_form(ready, fake_ai):
    fake_ai(answer(MARGIN))
    ask(ready)
    pid = proposal_of(ready).proposal_id
    form = ready.get("/transform/ai/step/form/", {"proposal_id": pid, "index": 0}, **HX)
    html = form.content.decode()
    assert "Edit suggested step 1" in html and 'id="ai-step-form"' in html
    assert "[Sales] - [Cost]" in html
    edited = {
        "proposal_id": pid,
        "index": 0,
        "in_source": "sales",
        "p_new_column": "Margin",
        "p_expression": "[Sales] - [Cost] - 10",
        "output_mode": "in_place",
    }
    page = ready.post("/transform/ai/step/save/", edited, **HX).content.decode()
    assert "Accept 1 step" in page
    assert proposal_of(ready).steps[0].step["params"]["expression"] == "[Sales] - [Cost] - 10"
    assert store_of(ready).steps == []  # still only a suggestion


def test_edit_with_a_mistake_shows_the_form_again(ready, fake_ai):
    fake_ai(answer(MARGIN))
    ask(ready)
    pid = proposal_of(ready).proposal_id
    data = {"proposal_id": pid, "index": 0, "in_source": "sales", "p_new_column": "M"}
    page = ready.post("/transform/ai/step/save/", data, **HX).content.decode()
    assert "Edit suggested step 1" in page and "alert-error" in page


def test_formula_check_uses_the_tables_before_the_suggested_step(ready, fake_ai):
    fake_ai(answer(MARGIN, DOUBLE_MARGIN))
    ask(ready)
    pid = proposal_of(ready).proposal_id
    data = {"proposal_id": pid, "ai_index": 1, "in_source": "sales", "p_expression": "[Margin] * 2"}
    page = ready.post("/transform/formula/check/", data, **HX).content.decode()
    assert "Looks good" in page  # Margin exists only after suggested step 1


def test_old_suggestion_is_refused(ready, fake_ai):
    fake_ai(answer(MARGIN), answer(DOUBLE_MARGIN))
    ask(ready)
    old = proposal_of(ready).proposal_id
    ask(ready, "again")
    page = ready.post("/transform/ai/accept/", {"proposal_id": old}, **HX).content.decode()
    assert "replaced or accepted" in page and store_of(ready).steps == []


def test_question_is_shown_with_choices(ready, fake_ai):
    fake_ai(json.dumps({"question": "Which salary column?", "choices": ["Basic", "Gross"]}))
    page = ask(ready, "total salary").content.decode()
    assert "Which salary column?" in page and "Answer with one click" in page
    assert "send(&#x27;Gross&#x27;)" in page or "send('Gross')" in page
    assert "total salary" in page  # in the chat


def test_bad_answer_keeps_the_request(ready, fake_ai):
    fake_ai("I can't help with that.", "Still no.")
    page = ask(ready, "make it nice").content.decode()
    assert "not in the form" in page and "make it nice" in page


def test_samples_box_and_pins_reach_the_ai(ready, fake_ai):
    fake = fake_ai(answer(MARGIN), answer(MARGIN))
    ask(ready, pin=json.dumps(["sales", "Cost"]))
    assert "INV-1" in fake.last_message and '- table sales: "Cost"' in fake.last_message
    ready.post("/transform/ai/ask/", {"request": "x"}, **HX)  # samples box unticked
    assert "INV-1" not in fake.last_message


def test_unknown_pins_are_ignored(ready, fake_ai):
    fake = fake_ai(answer(MARGIN))
    ask(ready, pin=[json.dumps(["sales", "Nope"]), "not json"])
    assert "Pinned" not in fake.last_message


def test_key_not_in_pages_or_logs_when_asking(ready, fake_ai, caplog):
    fake = fake_ai("garbage", answer(MARGIN))
    with caplog.at_level(logging.DEBUG):
        pages = [ask(ready), ask(ready), ready.get("/transform/ai/", **HX)]
    assert all(KEY not in page.content.decode() for page in pages)
    assert KEY not in caplog.text
    assert KEY not in json.dumps(fake.sent[-1]["body"])  # only in the header


def test_empty_or_long_request(ready, fake_ai):
    fake = fake_ai()
    assert "Type what you want" in ask(ready, "  ").content.decode()
    assert "under 2,000 characters" in ask(ready, "x" * 2001).content.decode()
    assert fake.sent == []


def test_ask_without_ai_setup(loaded, fake_ai):
    fake_ai()
    assert "Set up the AI first" in ask(loaded).content.decode()


def test_dialog_reopens_on_the_suggestion_and_discard_brings_back_the_text(ready, fake_ai):
    fake_ai(answer(MARGIN))
    ask(ready, "margin please")
    assert "Accept 1 step" in ready.get("/transform/ai/", **HX).content.decode()
    page = ready.post("/transform/ai/discard/", **HX).content.decode()
    assert "margin please" in page and proposal_of(ready) is None


def test_start_over_drops_the_suggestion(ready, fake_ai):
    fake_ai(answer(MARGIN))
    ask(ready)
    ready.post("/transform/start-over/")
    assert store_of(ready) is None or store_of(ready).ai_proposal is None


def test_accepted_ai_steps_save_as_a_recipe(ready, fake_ai):
    fake_ai(answer(MARGIN))
    ask(ready)
    ready.post("/transform/ai/accept/", {"proposal_id": proposal_of(ready).proposal_id}, **HX)
    recipe = ready.post("/transform/recipe/save/", {"name": "AI"})
    body = b"".join(recipe.streaming_content) if recipe.streaming else recipe.content
    assert b"add_calculated_column" in body


def test_removing_every_step_keeps_the_request(ready, fake_ai):
    fake_ai(answer(MARGIN))
    ask(ready, "margin please")
    pid = proposal_of(ready).proposal_id
    page = ready.post("/transform/ai/step/remove/", {"proposal_id": pid, "index": 0}, **HX)
    html = page.content.decode()
    assert "No steps left" in html and "margin please" in html and "Accept 0 steps" in html


def test_formula_check_on_a_gone_suggestion_says_so(ready, fake_ai):
    fake_ai(answer(MARGIN))
    ask(ready)
    pid = proposal_of(ready).proposal_id
    data = {"proposal_id": pid, "ai_index": -1, "in_source": "sales", "p_expression": "[Sales]"}
    page = ready.post("/transform/formula/check/", data, **HX).content.decode()
    assert "no longer in the list" in page
    ready.post("/transform/ai/discard/", **HX)
    data["ai_index"] = 0
    page = ready.post("/transform/formula/check/", data, **HX).content.decode()
    assert "replaced or accepted" in page


def test_windows_line_breaks_count_once(ready, fake_ai):
    fake_ai(answer(MARGIN))
    text = "x" * 1000 + "\r\n" + "y" * 998  # 2,000 characters in the box
    assert "under 2,000" not in ask(ready, text).content.decode()


def test_switched_off_blocks_every_ai_page(ready, fake_ai, settings):
    fake_ai(answer(MARGIN))
    ask(ready)
    pid = proposal_of(ready).proposal_id
    settings.TRANSFORM_DATA = {"AI_PROVIDERS": ()}
    for url in ("accept", "discard", "step/remove", "step/setting", "step/save", "step/form"):
        page = ready.post(f"/transform/ai/{url}/", {"proposal_id": pid, "index": 0}, **HX)
        assert "switched off" in page.content.decode(), url
    assert store_of(ready).steps == []


def test_step_form_only_answers_get_and_post(ready):
    assert ready.put("/transform/ai/step/form/").status_code == 405


def test_accept_message_names_the_new_step_numbers(ready, fake_ai):
    fake_ai(answer(MARGIN, DOUBLE_MARGIN))
    ask(ready)
    pid = proposal_of(ready).proposal_id
    ready.post("/transform/ai/accept/", {"proposal_id": pid}, **HX)
    page = ready.get("/transform/").content.decode()
    assert "Added steps 1–2 from the AI" in page


def test_accept_with_no_steps_left_says_so(ready, fake_ai):
    fake_ai(answer(MARGIN))
    ask(ready)
    pid = proposal_of(ready).proposal_id
    ready.post("/transform/ai/step/remove/", {"proposal_id": pid, "index": 0}, **HX)
    page = ready.post("/transform/ai/accept/", {"proposal_id": pid}, **HX).content.decode()
    assert "No steps left to add" in page


def test_dropdown_refuses_a_column_that_is_not_there(ready, fake_ai):
    bad = {
        "operation": "rename_column",
        "inputs": {"source": "sales"},
        "params": {"column": "Sales", "new_name": "Amount"},
    }
    fake_ai(answer(bad))
    ask(ready)
    pid = proposal_of(ready).proposal_id
    data = {"proposal_id": pid, "index": 0, "param": "column", "value": "Made up"}
    page = ready.post("/transform/ai/step/setting/", data, **HX).content.decode()
    assert "has no column “Made up”" in page
    assert proposal_of(ready).steps[0].step["params"]["column"] == "Sales"


def test_suggestion_made_on_old_tables_is_checked_again(ready, fake_ai, monkeypatch):
    fake_ai(answer(MARGIN))
    store = store_of(ready)
    real_chat = state.chat

    def other_tab_adds_a_step(*args):  # while the AI thinks, another tab changes the tables
        ready.post(
            "/transform/step/save/",
            {"operation": "drop_columns", "in_source": "customers", "p_columns": "City"},
            **HX,
        )
        return real_chat(*args)

    monkeypatch.setattr(state, "chat", other_tab_adds_a_step)
    store.ask_ai("margin", [], 0, 5)
    assert store.ai_proposal.before == [] and store.ai_proposal.checked_on is None  # let go
    _, before = store.ai_tables(store.ai_proposal.proposal_id)  # checked on the tables of now
    assert "City" not in before[0]["customers"].frame.columns


def test_dry_run_tables_count_towards_memory(ready, fake_ai):
    store = store_of(ready)
    store.refresh_memory()
    without = store.memory_used_bytes
    fake_ai(answer(MARGIN, DOUBLE_MARGIN))
    ask(ready)
    assert store.memory_used_bytes > without  # sales with Margin, before suggested step 2
