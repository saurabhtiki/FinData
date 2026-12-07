"""Phase 17 step 4: Ask AI writes a rule (a fake AI answers; nothing leaves the machine)."""

import json

import pytest

from findata.rules import ai
from findata.transform.ai.providers import AiFailed, AiSettings

from .conftest import sql

pytestmark = pytest.mark.django_db

SETTINGS = AiSettings("claude", api_key="k", model="m")
GOOD = {
    "sql": 'SELECT _row_key AS row_key, "amount" AS amount FROM "Sales" WHERE "amount" < $limit',
    "kind": "error",
    "name": "Amount below limit",
    "explanation": "Rows below the limit.",
    "settings": {"limit": 0, "unused": 5},
}


class FakeAi:
    """Answers with the given replies in turn and remembers what it was asked."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, settings, system, messages, timeout):
        self.calls.append((system, messages))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, str) else json.dumps(reply)


@pytest.fixture
def loaded(sales):
    sql(
        "INSERT INTO co_acme.chart_of_accounts (account_code, account_name, group_name, "
        "opening_balance) VALUES ('A1','Cash','Assets',100)"
    )
    sql(
        "INSERT INTO co_acme.sales (voucher_no, line_no, voucher_date, account_code, amount) "
        "VALUES ('V1',1,'2026-12-01','A1',-5), ('V2',1,'2026-12-02','A1',7)"
    )
    return sales


def use(monkeypatch, fake):
    monkeypatch.setattr(ai, "chat", fake)
    return fake


def test_the_ai_answer_becomes_a_checked_draft_with_its_findings(loaded, monkeypatch):
    fake = use(monkeypatch, FakeAi(GOOD))
    draft = ai.ask(SETTINGS, loaded, "negative amounts")
    assert (draft.kind, draft.name) == ("error", "Amount below limit")
    assert draft.settings == {"limit": 0}  # the unused setting is dropped
    assert list(draft.found.rows) == ["V1 | 1"]
    assert json.loads(draft.answer_json)["name"] == "Amount below limit"
    assert len(fake.calls) == 1


def test_the_ai_sees_names_and_links_but_no_rows(loaded, monkeypatch):
    fake = use(monkeypatch, FakeAi(GOOD))
    ai.ask(SETTINGS, loaded, "negative amounts")
    system = fake.calls[0][0]
    assert '"amount" (number)' in system and '"account_code.opening_balance"' in system
    assert "V1" not in system and "2026-12-01" not in system


def test_a_follow_up_carries_the_earlier_conversation(loaded, monkeypatch):
    fake = use(monkeypatch, FakeAi(GOOD))
    ai.ask(SETTINGS, loaded, "make it stricter", history=[("negative amounts", "{}")])
    roles = [message["role"] for message in fake.calls[0][1]]
    assert roles == ["user", "assistant", "user"]


def test_a_question_from_the_ai_is_passed_on_without_running_anything(loaded, monkeypatch):
    use(monkeypatch, FakeAi({"question": "Which column is the price?"}))
    draft = ai.ask(SETTINGS, loaded, "low price")
    assert draft.question == "Which column is the price?" and draft.found is None


def test_refused_sql_is_sent_back_once_with_the_reason(loaded, monkeypatch):
    bad = {**GOOD, "sql": 'SELECT _row_key AS row_key FROM "Other"'}
    fake = use(monkeypatch, FakeAi(bad, GOOD))
    draft = ai.ask(SETTINGS, loaded, "negative amounts")
    assert list(draft.found.rows) == ["V1 | 1"]
    assert "did not work" in fake.calls[1][1][-1]["content"]


def test_sql_still_refused_after_the_retry_is_reported(loaded, monkeypatch):
    bad = {**GOOD, "sql": 'SELECT _row_key AS row_key FROM "Other"'}
    use(monkeypatch, FakeAi(bad, bad))
    with pytest.raises(ai.AskProblem, match="did not work"):
        ai.ask(SETTINGS, loaded, "negative amounts")


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        ({"error": "no price column"}, "can't be done: no price column"),
        ({"sql": ""}, "did not send any SQL"),
        ({"sql": "SELECT 1 AS row_key WHERE $x > 1"}, r"\$x without giving it a value"),
        ({**GOOD, "settings": {"Bad Name": 1}}, "can't be used"),
        ({**GOOD, "settings": {"limit": True}}, "not a number"),
        ("not json at all", "answer"),
    ],
)
def test_a_bad_answer_says_what_is_wrong(loaded, monkeypatch, reply, message):
    use(monkeypatch, FakeAi(reply))
    with pytest.raises(ai.AskProblem, match=message):
        ai.ask(SETTINGS, loaded, "negative amounts")


def test_a_provider_failure_and_an_empty_request_are_plain_messages(loaded, monkeypatch):
    use(monkeypatch, FakeAi(AiFailed("Claude did not answer in time.")))
    with pytest.raises(ai.AskProblem, match="did not answer in time"):
        ai.ask(SETTINGS, loaded, "negative amounts")
    with pytest.raises(ai.AskProblem, match="Say what to look for"):
        ai.ask(SETTINGS, loaded, "   ")


def test_an_unknown_kind_defaults_to_a_flag(loaded, monkeypatch):
    use(monkeypatch, FakeAi({**GOOD, "kind": "maybe"}))
    assert ai.ask(SETTINGS, loaded, "negative amounts").kind == "flag"
