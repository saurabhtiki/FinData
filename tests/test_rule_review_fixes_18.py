"""Phase 18 review fixes: WITH blocks named like a dataset, one failed read for all rules, UTC keys
already saved, is_group as 1, yes/no in the live check, logged refusals, the suggested name, and
the "data was cleared" notice kept for Transform."""

import logging
from importlib import import_module

import pytest
from django.apps import apps

from findata.core.store import DataStore, StoreRegistry
from findata.models import Finding, Rule
from findata.rules import checks, engine, sources
from findata.rules.check_rows import check_formula
from findata.rules.checks import CheckProblem, Picker
from findata.rules.sqlguard import tables_read

from .conftest import col, define, sql

pytestmark = pytest.mark.django_db

NEGATIVE = 'SELECT _row_key AS row_key FROM "Sales" WHERE "amount" < 0'


@pytest.fixture
def loaded(sales):
    sql("INSERT INTO co_acme.chart_of_accounts (account_code, account_name) VALUES ('A1','Cash')")
    sql(
        "INSERT INTO co_acme.sales (voucher_no, line_no, voucher_date, account_code, amount) "
        "VALUES ('V1',1,'2026-12-01','A1',-5), ('V2',1,'2026-12-02','A1',7)"
    )
    return sales


def make_rule(dataset, text, name="Negative"):
    return Rule.objects.create(
        company_key="acme", dataset=dataset, kind=Rule.ERROR, name=name, sql=text
    )


def test_a_with_block_named_like_a_dataset_still_reads_that_dataset():
    shadow = 'WITH payments AS (SELECT * FROM "Payments") SELECT * FROM payments'
    assert tables_read(shadow) == {"payments"}
    assert tables_read("WITH base AS (SELECT * FROM Sales) SELECT * FROM base") == {"sales"}


def test_when_the_dataset_itself_cant_be_read_it_is_read_only_once(loaded, monkeypatch):
    reads = []
    real_load = sources.load
    monkeypatch.setattr(
        sources, "load", lambda dataset, sqls=(): reads.append(1) or real_load(dataset, sqls)
    )
    rules = [make_rule(loaded, NEGATIVE, name=f"Rule {number}") for number in range(3)]
    sql("DROP TABLE co_acme.sales")
    runs = engine.run_rules(rules)
    assert len(reads) == 1  # not once more per rule
    assert all(not run.ok and "no saved rows" in run.message for run in runs)


def test_keys_saved_in_local_time_move_to_utc_and_are_found_again(db):
    keys_to_utc = import_module("findata.migrations.0017_utc_row_keys").keys_to_utc
    stamps = define(
        "acme",
        {
            "name": "Stamps",
            "kind": "master",
            "description": "",
            "columns": [col("At", "datetime", is_key=True), col("Amount", "decimal")],
        },
    )
    sql("INSERT INTO co_acme.stamps (at, amount) VALUES ('2026-01-01 00:00:00+00', -1)")
    rule = make_rule(stamps, 'SELECT _row_key AS row_key FROM "Stamps" WHERE "amount" < 0')
    Finding.objects.create(rule=rule, row_key="2026-01-01 05:30:00+05:30")  # the old format
    Finding.objects.create(rule=rule, row_key="3")  # a group key: left as it is
    keys_to_utc(apps, None)
    assert set(Finding.objects.values_list("row_key", flat=True)) == {"2026-01-01 00:00:00+00", "3"}
    run = engine.run_rule(rule)
    assert run.opened == 0  # the same row, not a new finding


def test_is_group_as_1_or_true_is_a_group_not_a_row(loaded):
    found = engine.find(loaded, "SELECT 'V1 | 1' AS row_key, 1 AS is_group")
    assert found.rows["V1 | 1"]["row_data"] == {}
    assert engine._is_yes("true") and engine._is_yes(1) and not engine._is_yes(0)
    assert not engine._is_yes(None) and not engine._is_yes("no")


def test_the_live_check_refuses_a_yes_no_column_as_preview_does():
    paid = Picker(name="paid", label="Paid", kind=checks.OTHER)
    amount = Picker(name="amount", label="Amount", kind=checks.NUMBER)
    with pytest.raises(CheckProblem, match="is yes/no"):
        check_formula("[Amount] > 0", {"amount": amount, "paid": paid}, paid)


def test_a_between_with_no_from_or_to_is_logged_before_it_is_refused(caplog):
    amount = Picker(name="amount", label="Amount", kind=checks.NUMBER)
    form = {"filters": [{"column": "amount", "op": "between", "value": "", "value2": ""}]}
    with caplog.at_level(logging.INFO), pytest.raises(CheckProblem):
        checks.read_filters(form, {"amount": amount})
    assert "between with no from or to" in caplog.text


def test_preview_always_sends_the_suggested_name(acme, loaded):
    post = {"source": "check", "check_kind": "limit", "column": "amount", "test": "below",
            "limit": "0", "name": "Amount below 0"}  # fmt: skip
    page = acme.post(f"/findata/{loaded.id}/rules/new/preview/", post).content.decode()
    assert 'data-name="Amount below 0"' in page and "box.dataset.auto" in page
    post.update(check_kind="duplicate", columns="voucher_no")
    page = acme.post(f"/findata/{loaded.id}/rules/new/preview/", post).content.decode()
    assert 'data-name="Amount below 0"' not in page  # the next check's suggestion, not the old


def test_the_cleared_notice_waits_when_the_page_cant_show_it():
    registry = StoreRegistry(DataStore, "test_key")

    class Request:
        session = {"test_key": "gone"}

    request = Request()
    _, expired = registry.for_request(request, keep_notice=True)
    assert expired and "test_key" in request.session  # still there for Transform
    _, expired = registry.for_request(request)
    assert expired and "test_key" not in request.session
