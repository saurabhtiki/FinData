"""Transform with AI, phase C: chat history, one-click answers, one automatic retry,
follow-ups on the suggestion. Fake AI only."""

import json

import pytest

from . import test_ai_proposals as base
from .conftest import store_of
from .test_ai_proposals import HX, MARGIN, answer, ask, proposal_of

pytestmark = pytest.mark.django_db
fake_ai, ready = base.fake_ai, base.ready  # the same fixtures as phase B

WRONG = {**MARGIN, "params": {"new_column": "M", "expression": "[Nope] + 1"}}
PROFIT = {**MARGIN, "params": {"new_column": "Profit", "expression": "[Sales] - [Cost]"}}
QUESTION = json.dumps({"question": "Which cost column?", "choices": ["Cost", "Unit cost"]})


def messages_sent(fake, number=-1) -> list[dict]:
    return fake.sent[number]["body"]["messages"]


# ---------- chat ----------


def test_chat_is_kept_and_sent_back(ready, fake_ai):
    fake = fake_ai(answer(MARGIN), answer(PROFIT))
    ask(ready, "margin = sales - cost")
    page = ask(ready, "call it Profit").content.decode()
    sent = messages_sent(fake)
    assert [message["role"] for message in sent] == ["user", "assistant", "user"]
    assert sent[0]["content"] == "margin = sales - cost"  # only the words, not the tables
    assert json.loads(sent[1]["content"])["steps"][0]["params"]["new_column"] == "Margin"
    assert "# Tables now" in sent[2]["content"] and "call it Profit" in sent[2]["content"]
    assert "chat-bubble" in page and "margin = sales - cost" in page and "Here you go." in page
    assert len(store_of(ready).ai_chat) == 4


def test_follow_up_sends_the_suggestion_and_replaces_it(ready, fake_ai):
    fake = fake_ai(answer(MARGIN), answer(PROFIT))
    ask(ready)
    old_id = proposal_of(ready).proposal_id
    page = ask(ready, "call it Profit").content.decode()
    assert "# Current suggestion" in fake.last_message and '"Margin"' in fake.last_message
    proposal = proposal_of(ready)
    assert proposal.proposal_id != old_id
    assert proposal.steps[0].step["params"]["new_column"] == "Profit"
    assert "Change something?" in page and "Accept 1 step" in page


def test_follow_up_sends_the_users_edits(ready, fake_ai):
    fake = fake_ai(answer(MARGIN), answer(MARGIN))
    ask(ready)
    pid = proposal_of(ready).proposal_id
    edited = {
        "proposal_id": pid,
        "index": 0,
        "in_source": "sales",
        "p_new_column": "Margin",
        "p_expression": "[Sales] - [Cost] - 10",
        "output_mode": "in_place",
    }
    ready.post("/transform/ai/step/save/", edited, **HX)
    ask(ready, "round it")
    assert "[Sales] - [Cost] - 10" in fake.last_message


def test_accepted_steps_go_as_existing_steps(ready, fake_ai):
    fake = fake_ai(answer(MARGIN), answer(PROFIT))
    ask(ready)
    ready.post("/transform/ai/accept/", {"proposal_id": proposal_of(ready).proposal_id}, **HX)
    page = ready.get("/transform/ai/", **HX).content.decode()
    assert "chat-bubble" in page and "What do you want?" not in page  # the chat stays
    ask(ready, "and profit too")
    existing = fake.last_message.split("# Existing steps")[1]
    assert "(none)" not in existing.split("#")[0] and "Current suggestion" not in fake.last_message


def test_a_failed_request_keeps_the_chat_and_the_suggestion(ready, fake_ai):
    fake_ai(answer(MARGIN))
    ask(ready, "margin")
    pid = proposal_of(ready).proposal_id
    fake_ai(answer(MARGIN), status=500)
    page = ask(ready, "make it better").content.decode()
    assert "alert-error" in page and "make it better" in page and "Accept 1 step" in page
    assert proposal_of(ready).proposal_id == pid and len(store_of(ready).ai_chat) == 2


def test_pins_and_samples_go_along_with_a_follow_up(ready, fake_ai):
    fake = fake_ai(answer(MARGIN), answer(MARGIN))
    pin = json.dumps(["sales", "Cost"])
    ready.post("/transform/ai/ask/", {"request": "margin", "pin": pin}, **HX)  # samples off
    page = ready.get("/transform/ai/", **HX).content.decode()
    assert 'type="hidden" name="pin"' in page and 'type="hidden" name="samples"' not in page
    ready.post("/transform/ai/ask/", {"request": "again", "pin": pin}, **HX)
    assert '- table sales: "Cost"' in fake.last_message and "INV-1" not in fake.last_message


# ---------- questions ----------


def test_question_choices_send_the_answer(ready, fake_ai):
    fake = fake_ai(QUESTION, answer(MARGIN))
    page = ask(ready, "margin").content.decode()
    assert "Which cost column?" in page and "Answer with one click" in page
    assert proposal_of(ready) is None
    ask(ready, "Unit cost")  # what a click on the button sends
    sent = messages_sent(fake)
    assert json.loads(sent[1]["content"])["question"] == "Which cost column?"
    assert "# Request\nUnit cost" in sent[2]["content"]
    assert proposal_of(ready).ready


def test_a_question_keeps_the_suggestion(ready, fake_ai):
    fake_ai(answer(MARGIN), QUESTION)
    ask(ready)
    pid = proposal_of(ready).proposal_id
    page = ask(ready, "use the other cost").content.decode()
    assert proposal_of(ready).proposal_id == pid
    assert (
        "Which cost column?" in page and "Accept 1 step" in page and "Answer with one click" in page
    )


def test_choices_disappear_after_the_next_answer(ready, fake_ai):
    fake_ai(QUESTION, answer(MARGIN))
    ask(ready)
    page = ask(ready, "Cost").content.decode()
    assert "Answer with one click" not in page


# ---------- one automatic retry ----------


def test_unreadable_answer_is_retried_once(ready, fake_ai):
    fake = fake_ai("Sure, I'd add a margin column.", answer(MARGIN))
    page = ask(ready).content.decode()
    assert len(fake.sent) == 2
    retry = messages_sent(fake)
    assert retry[-2] == {"role": "assistant", "content": "Sure, I'd add a margin column."}
    assert "Not valid JSON" in retry[-1]["content"]
    assert proposal_of(ready).ready and proposal_of(ready).retried
    assert "it fixed it" in page
    assert len(store_of(ready).ai_chat) == 2  # the wrong first answer is not kept


def test_step_that_cant_run_is_sent_back_once(ready, fake_ai):
    fake = fake_ai(answer(WRONG), answer(MARGIN))
    ask(ready)
    fix = messages_sent(fake)[-1]["content"]
    assert "Step 1:" in fix and "Nope" in fix
    assert proposal_of(ready).ready


def test_retry_happens_at_most_once(ready, fake_ai):
    fake = fake_ai("nonsense", "more nonsense", answer(MARGIN))
    page = ask(ready, "margin please").content.decode()
    assert len(fake.sent) == 2
    assert "not in the form" in page and "margin please" in page
    assert store_of(ready).ai_chat == [] and proposal_of(ready) is None


def test_still_wrong_after_the_retry_shows_red(ready, fake_ai):
    fake = fake_ai(answer(WRONG), answer(WRONG))
    page = ask(ready).content.decode()
    assert len(fake.sent) == 2
    assert "tried once more" in page and not proposal_of(ready).ready


def test_good_answer_and_question_are_not_retried(ready, fake_ai):
    fake = fake_ai(answer(MARGIN), QUESTION)
    ask(ready)
    ask(ready, "hmm")
    assert len(fake.sent) == 2


def test_no_steps_is_retried(ready, fake_ai):
    fake = fake_ai(json.dumps({"explain": "Done."}), answer(MARGIN))
    ask(ready)
    assert "suggested no steps" in messages_sent(fake)[-1]["content"]
    assert proposal_of(ready).ready


# ---------- history limit and clearing ----------


def test_history_is_trimmed(ready, fake_ai, settings):
    settings.TRANSFORM_DATA = {"AI_CHAT_MESSAGES": 4}
    fake = fake_ai(*[answer(MARGIN)] * 4)
    for number in range(4):
        ask(ready, f"request {number}")
    chat = store_of(ready).ai_chat
    assert [turn.shown for turn in chat if turn.role == "user"] == ["request 2", "request 3"]
    assert len(messages_sent(fake)) == 5  # 4 kept + the new one


def test_odd_limit_still_starts_with_the_user(ready, fake_ai):
    fake_ai(answer(MARGIN), answer(MARGIN))
    store = store_of(ready)
    store.ask_ai("one", [], 0, 5, keep_messages=3)
    store.ask_ai("two", [], 0, 5, keep_messages=3)
    assert [turn.role for turn in store.ai_chat] == ["user", "assistant"]


def test_new_chat_clears_chat_and_suggestion(ready, fake_ai):
    fake = fake_ai(answer(MARGIN), answer(MARGIN))
    ask(ready)
    page = ready.post("/transform/ai/chat/new/", **HX).content.decode()
    store = store_of(ready)
    assert store.ai_chat == [] and store.ai_proposal is None and store.ai_settings is not None
    assert "What do you want?" in page and "chat-bubble" not in page
    ask(ready, "again")
    assert len(messages_sent(fake)) == 1


def test_start_over_clears_the_chat(ready, fake_ai):
    fake_ai(answer(MARGIN))
    ask(ready)
    store = store_of(ready)
    ready.post("/transform/start-over/")
    assert store.ai_chat == []


def test_new_chat_obeys_the_off_switch(ready, settings):
    settings.TRANSFORM_DATA = {"AI_PROVIDERS": ()}
    page = ready.post("/transform/ai/chat/new/", **HX).content.decode()
    assert "switched off" in page
