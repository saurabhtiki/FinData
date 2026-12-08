"""Phase 18 steps 2-4: the check picker, the numbered check form (10 filter lines, Amount at
stake), and Ask AI's Notes for AI, "Send sample rows" tick and recent questions."""

import json

import pandas as pd
import pytest

from findata.models import Rule
from findata.rules import ai, checks, engine
from findata.rules.checks import CheckProblem
from findata.rules.frames import FrameTarget
from findata.transform.ai import providers
from findata.transform.state import registry

from .conftest import sql
from .test_rule_ai_setup import MODELS, set_up

pytestmark = pytest.mark.django_db

NEGATIVE = 'SELECT _row_key AS row_key FROM "Sales" WHERE "amount" < $limit'
REPLY = {"sql": NEGATIVE, "kind": "error", "name": "AI negative", "settings": {"limit": 0}}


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


def url(dataset, tail=""):
    return f"/findata/{dataset.id}/rules/{tail}"


@pytest.fixture
def fake_models(monkeypatch):
    monkeypatch.setattr(
        providers, "send_request", lambda *args, **kwargs: (200, json.dumps(MODELS).encode())
    )


class Recorder:
    """A fake AI that answers REPLY and keeps the system text it was sent."""

    def __init__(self):
        self.systems = []

    def __call__(self, settings, system, messages, timeout):
        self.systems.append(system)
        return json.dumps(REPLY)


# ---------- the picker ----------


def test_the_picker_shows_groups_with_cards_that_open_a_form(acme, loaded):
    page = acme.get(url(loaded, "new/")).content.decode()
    assert "🔍 Wrong or missing data in a row" in page and "💰 Amounts that stand out" in page
    assert "For example:" in page and 'placeholder="Search checks' in page
    assert "?tab=check&amp;check=limit" in page and "?tab=check&amp;check=duplicate" in page
    assert "Something else?" in page and "?tab=ai" in page
    assert "🔗 Something missing" in page and "📈 Over time and big players" in page
    assert page.count('class="card ') >= len(checks.CHECKS)  # one card per check, 25 in all


def test_every_check_is_in_exactly_one_group():
    placed = [check.kind for _, found in checks.grouped_checks() for check in found]
    assert sorted(placed) == sorted(checks.CHECKS)


def test_a_search_word_from_an_example_is_on_the_card(acme, loaded):
    page = acme.get(url(loaded, "new/")).content.decode()
    assert "credit limit" in page.lower() and 'data-search="' in page


# ---------- the form page ----------


def test_the_form_page_is_numbered_with_amount_at_stake_and_ten_filter_lines(acme, loaded):
    page = acme.get(url(loaded, "new/?tab=check&check=blank")).content.decode()
    assert "1 · Missing value" in page and "2 · What it finds" in page
    assert "Amount at stake" in page and "← All checks" in page and "Ask AI</a> instead" in page
    config = page.split('id="check-filter-config" type="application/json">')[1].split("<")[0]
    assert json.loads(config)["max"] == 10


def test_a_saved_check_rule_opens_on_its_form_and_pick_shows_the_picker(acme, loaded):
    form = {"column": "amount", "test": "below", "limit": "-1", "filters": []}
    rule = Rule.objects.create(
        company_key="acme", dataset=loaded, name="Low", sql=NEGATIVE, settings={"limit": 0},
        check_kind="limit", check_form=form,
    )  # fmt: skip
    page = acme.get(url(loaded, f"new/?rule={rule.id}")).content.decode()
    assert "1 · Limit" in page and 'value="-1"' in page
    picker = acme.get(url(loaded, f"new/?tab=check&pick=1&rule={rule.id}")).content.decode()
    assert "💰 Amounts that stand out" in picker and "1 · Limit" not in picker


def test_ten_filter_lines_work_and_more_are_cut(acme, loaded):
    lines = [{"column": "amount", "op": "lt", "value": str(100 + n)} for n in range(10)]
    built = checks.build("blank", {"columns": ["account_code"], "filters": lines}, loaded)
    assert "$f10" in built.sql and "$f11" not in built.sql
    post = {"source": "check", "check_kind": "blank", "columns": "voucher_no"}
    post["filter_column"] = ["amount"] * 12
    post["filter_op"] = ["lt"] * 12
    post["filter_value"] = ["100"] * 12
    page = acme.post(url(loaded, "new/preview/"), post).content.decode()
    form = json.loads(
        page.split('name="check_form" value="')[1].split('"')[0].replace("&quot;", '"')
    )
    assert len(form["filters"]) == 10


# ---------- Amount at stake ----------


def test_amount_at_stake_sets_each_findings_amount(loaded):
    form = {"columns": ["account_code"], "amount": "amount"}
    sql("UPDATE co_acme.sales SET account_code = NULL WHERE voucher_no = 'V1'")
    built = checks.build("blank", form, loaded)
    found = engine.find(loaded, built.sql, built.settings)
    assert [row["amount"] for row in found.rows.values()] == [-5.0]
    no_amount = checks.build("blank", {"columns": ["account_code"]}, loaded)
    assert [row["amount"] for row in engine.find(loaded, no_amount.sql).rows.values()] == [None]


def test_amount_at_stake_replaces_the_checks_own_amount():
    target = FrameTarget("T", {"T": pd.DataFrame({"Qty": [-1, 2], "Value": [500, 9]})})
    form = {"column": "Qty", "test": "below", "limit": "0"}
    own = checks.build("limit", form, target)
    assert [row["amount"] for row in engine.find(target, own.sql, own.settings).rows.values()] == [
        -1.0
    ]
    staked = checks.build("limit", {**form, "amount": "Value"}, target)
    found = engine.find(target, staked.sql, staked.settings)
    assert [row["amount"] for row in found.rows.values()] == [500.0]


def test_amount_at_stake_must_be_a_number_column(loaded):
    with pytest.raises(CheckProblem, match="needs a number column"):
        checks.build("blank", {"columns": ["voucher_no"], "amount": "voucher_no"}, loaded)


def test_top_groups_has_no_amount_at_stake_box():
    assert checks.AMOUNT not in checks.form_fields(checks.CHECKS["top_groups"])
    assert checks.AMOUNT in checks.form_fields(checks.CHECKS["duplicate"])


# ---------- Ask AI: notes, sample rows, recent questions ----------


def test_notes_are_saved_with_the_dataset_and_sent_to_the_ai(
    acme, loaded, fake_models, monkeypatch
):
    set_up(acme)
    fake = Recorder()
    monkeypatch.setattr(ai, "chat", fake)
    post = {"request": "negative amounts", "notes": "Party = the customer"}
    acme.post(url(loaded, "new/ask/"), post)
    loaded.refresh_from_db()
    assert loaded.ai_notes == "Party = the customer"
    assert "The user's notes" in fake.systems[0] and "Party = the customer" in fake.systems[0]
    page = acme.get(url(loaded, "new/?tab=ai")).content.decode()
    assert "Party = the customer</textarea>" in page
    acme.post(url(loaded, "new/ask/"), {"request": "again"})  # an older page: no notes box
    loaded.refresh_from_db()
    assert loaded.ai_notes == "Party = the customer"


def test_sample_rows_are_sent_only_when_ticked(acme, loaded, fake_models, monkeypatch):
    set_up(acme)
    fake = Recorder()
    monkeypatch.setattr(ai, "chat", fake)
    acme.post(url(loaded, "new/ask/"), {"request": "negative amounts", "notes": ""})
    assert '"voucher_no": "V1"' not in fake.systems[0] and "First 2 rows" not in fake.systems[0]
    acme.post(url(loaded, "new/ask/"), {"request": "negative amounts", "samples": "on"})
    assert "First 2 rows of “Sales”" in fake.systems[1] and '"voucher_no": "V1"' in fake.systems[1]
    assert "_row_key" not in fake.systems[1].split("First 2 rows")[1]


def test_recent_questions_show_on_the_ask_tab_per_dataset(acme, loaded, fake_models, monkeypatch):
    set_up(acme)
    monkeypatch.setattr(ai, "chat", Recorder())
    for text in ("first question", "second question", "first question"):
        acme.post(url(loaded, "new/ask/"), {"request": text})
    store, _ = registry.for_request(acme)
    assert store.rule_questions[f"dataset:{loaded.id}"] == ["first question", "second question"]
    page = acme.get(url(loaded, "new/?tab=ai")).content.decode()
    assert "Recent:" in page and 'data-text="second question"' in page
    assert "Send 5 sample rows to the AI" in page


def test_the_ask_tab_offers_an_at_list_of_columns(acme, loaded, fake_models):
    set_up(acme)
    page = acme.get(url(loaded, "new/?tab=ai")).content.decode()
    assert page.count('x-data="mentionBox()"') == 2  # the question box and Notes for AI
    data = page.split('id="mention-data" type="application/json">')[1].split("</script>")[0]
    groups = json.loads(data)
    assert [group["name"] for group in groups] == ["Sales", "Chart of Accounts"]
    assert "(type @ for a column)" in page
    assert "mention-data" not in acme.get(url(loaded, "new/")).content.decode()  # Pick a check


def test_a_transform_tables_notes_stay_in_memory(loaded_tables, fake_models, monkeypatch):
    set_up(loaded_tables)
    fake = Recorder()
    reply = {"sql": 'SELECT _row_key AS row_key FROM "sales"', "kind": "flag", "name": "All"}
    monkeypatch.setattr(ai, "chat", lambda *args: fake(*args) and json.dumps(reply))
    post = {"request": "every row", "notes": "Sales is in rupees", "samples": "on"}
    loaded_tables.post("/transform/rules/new/ask/?table=sales", post)
    store, _ = registry.for_request(loaded_tables)
    assert store.rule_notes == {"sales": "Sales is in rupees"}
    assert "First " in fake.systems[0] and "Sales is in rupees" in fake.systems[0]
    page = loaded_tables.get("/transform/rules/new/?table=sales&tab=ai").content.decode()
    assert "Sales is in rupees</textarea>" in page and "kept until you log out" in page


@pytest.fixture
def loaded_tables(client):
    from tests.transform.conftest import CUSTOMERS, SALES, csv_file

    client.post(
        "/transform/upload/",
        {"files": [csv_file("sales.csv", SALES), csv_file("customers.csv", CUSTOMERS)]},
    )
    return client
