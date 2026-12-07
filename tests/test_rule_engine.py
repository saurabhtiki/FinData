"""Phase 17 step 2: running a rule and keeping its findings."""

import pytest

from findata.models import Finding, Rule, RuleRun
from findata.rules import engine, sources
from findata.rules.sqlguard import SqlRefused

from .conftest import sql

pytestmark = pytest.mark.django_db


@pytest.fixture
def loaded(sales):
    """Chart of accounts (3 accounts) and 4 sales lines; V3 points at account 'X9' = none."""
    sql(
        "INSERT INTO co_acme.chart_of_accounts (account_code, account_name, group_name, "
        "opening_balance) VALUES ('A1','Cash','Assets',100.50), ('A2','Sales','Income',0), "
        "('A3','Rent','Expense',-20)"
    )
    sql(
        "INSERT INTO co_acme.sales (voucher_no, line_no, voucher_date, account_code, amount) "
        "VALUES ('V1',1,'2026-12-01','A1',500), ('V1',2,'2026-12-01','A2',-500), "
        "('V2',1,'2026-12-02','A3',-75.25), ('V3',1,'2026-12-03',NULL,10)"
    )
    return sales


def make_rule(dataset, sql_text, kind=Rule.ERROR, name="Negative amount", **extra):
    return Rule.objects.create(
        company_key="acme", dataset=dataset, kind=kind, name=name, sql=sql_text, **extra
    )


NEGATIVE = (
    'SELECT _row_key AS row_key, \'Amount is \' || "amount" AS message, "amount" AS amount '
    'FROM "Sales" WHERE "amount" < 0'
)


def test_a_rule_finds_the_broken_rows_with_their_keys_and_a_copy_of_the_row(loaded):
    run = engine.run_rule(make_rule(loaded, NEGATIVE))
    assert (run.ok, run.found, run.opened, run.cleared) == (True, 2, 2, 0)
    finding = Finding.objects.get(row_key="V1 | 2")
    assert finding.message == "Amount is -500.00"
    assert finding.amount == -500.0
    assert finding.status == Finding.OPEN
    assert finding.row_data["voucher_no"] == "V1"
    assert finding.row_data["voucher_date"] == "01-12-2026"


def test_the_rule_remembers_how_its_last_run_went(loaded):
    rule = make_rule(loaded, NEGATIVE)
    engine.run_rule(rule)
    rule.refresh_from_db()
    assert rule.last_status == Rule.FOUND and rule.last_run_at is not None
    ok = make_rule(loaded, NEGATIVE.replace("< 0", "< -9999"), name="Nothing")
    engine.run_rule(ok)
    ok.refresh_from_db()
    assert ok.last_status == Rule.OK


def test_a_fixed_row_is_cleared_and_a_row_that_breaks_again_opens_again(loaded):
    rule = make_rule(loaded, NEGATIVE)
    engine.run_rule(rule)
    sql("UPDATE co_acme.sales SET amount = 5 WHERE voucher_no = 'V2'")
    run = engine.run_rule(rule)
    assert (run.found, run.opened, run.cleared) == (1, 0, 1)
    assert Finding.objects.get(row_key="V2 | 1").status == Finding.CLEARED
    sql("UPDATE co_acme.sales SET amount = -1 WHERE voucher_no = 'V2'")
    run = engine.run_rule(rule)
    assert (run.opened, run.cleared) == (1, 0)
    assert Finding.objects.get(row_key="V2 | 1").status == Finding.OPEN


def test_a_waived_finding_stays_waived(loaded):
    rule = make_rule(loaded, NEGATIVE)
    engine.run_rule(rule)
    Finding.objects.filter(row_key="V1 | 2").update(status=Finding.WAIVED, waive_reason="Refund")
    sql("UPDATE co_acme.sales SET amount = 5 WHERE voucher_no = 'V1' AND line_no = 2")
    engine.run_rule(rule)
    assert Finding.objects.get(row_key="V1 | 2").status == Finding.WAIVED
    assert Finding.objects.get(row_key="V1 | 2").waive_reason == "Refund"


def test_a_rule_can_use_a_linked_datasets_columns_without_a_join(loaded):
    text = (
        'SELECT _row_key AS row_key, "account_code.account_name" AS message FROM "Sales" '
        "WHERE \"account_code.group_name\" = 'Expense'"
    )
    engine.run_rule(make_rule(loaded, text, kind=Rule.FLAG, name="Expense lines"))
    finding = Finding.objects.get()
    assert finding.row_key == "V2 | 1" and finding.message == "Rent"
    assert finding.rule.kind == Rule.FLAG


def test_a_rule_can_also_join_a_linked_dataset_by_its_name(loaded):
    text = (
        'SELECT s._row_key AS row_key FROM "Sales" s JOIN "Chart of Accounts" c '
        'ON s."account_code" = c."account_code" WHERE c."opening_balance" < 0'
    )
    engine.run_rule(make_rule(loaded, text))
    assert list(Finding.objects.values_list("row_key", flat=True)) == ["V2 | 1"]


def test_link_columns_are_listed_for_pickers(loaded):
    names = {item["name"]: item["label"] for item in sources.link_columns(loaded)}
    assert names["account_code.opening_balance"] == "Account code › Opening balance"


def test_settings_are_bound_as_parameters(loaded):
    text = 'SELECT _row_key AS row_key FROM "Sales" WHERE "amount" < $limit'
    rule = make_rule(loaded, text, settings={"limit": -100})
    assert engine.run_rule(rule).found == 1
    rule.settings = {"limit": 0}
    assert engine.run_rule(rule).found == 2


@pytest.mark.parametrize(
    "bad_sql, message",
    [
        ('DELETE FROM "Sales"', "Only a SELECT"),
        ("SELECT 1; SELECT 2", "one SELECT"),
        ("SELECT * FROM read_csv('x.csv')", "not allowed"),
        ('SELECT * FROM "Other"', "not this dataset"),
        ("SELECT * FROM co_acme.sales", "not this dataset"),
        ("SELECT getenv('PATH') AS row_key", "not allowed"),
        ('SELECT "amount" FROM "Sales"', "row_key"),
        ('SELECT "nope" AS row_key FROM "Sales"', "did not run"),
    ],
)
def test_unsafe_or_wrong_sql_is_refused_with_a_plain_message(loaded, bad_sql, message):
    run = engine.run_rule(make_rule(loaded, bad_sql))
    assert run.ok is False and message in run.message
    rule = run.rule
    rule.refresh_from_db()
    assert rule.last_status == Rule.FAILED and message in rule.last_message
    assert not Finding.objects.exists()


def test_find_raises_for_the_preview(loaded):
    with pytest.raises(SqlRefused):
        engine.find(loaded, 'DROP TABLE "Sales"')


def test_empty_keys_are_skipped_and_said(loaded):
    text = "SELECT '' AS row_key FROM \"Sales\""
    run = engine.run_rule(make_rule(loaded, text))
    assert run.found == 0 and "empty key" in run.message


def test_too_many_findings_are_cut_and_nothing_is_cleared(loaded, settings):
    settings.FINDATA = {"RULE_MAX_FINDINGS": 1, "GET_COMPANY": "demo.hooks.current_company"}
    rule = make_rule(loaded, NEGATIVE)
    Finding.objects.create(rule=rule, row_key="OLD")
    run = engine.run_rule(rule)
    assert run.found == 1 and "only the first" in run.message
    assert Finding.objects.get(row_key="OLD").status == Finding.OPEN


def test_a_dataset_with_no_saved_rows_table_is_a_plain_failure(db, chart):
    sql("DROP SCHEMA co_acme CASCADE")
    run = engine.run_rule(make_rule(chart, 'SELECT _row_key AS row_key FROM "Chart of Accounts"'))
    assert run.ok is False and "no saved rows" in run.message


def test_a_periodic_reports_key_starts_with_the_as_of_date(db):
    from .conftest import col, define

    report = define(
        "acme",
        {
            "name": "Receivables",
            "kind": "snapshot",
            "description": "",
            "columns": [col("Customer", is_key=True), col("Due", "decimal")],
        },
    )
    sql(
        "INSERT INTO co_acme.receivables (_as_of_date, customer, due) "
        "VALUES ('2026-12-01','Ravi',900)"
    )
    engine.run_rule(make_rule(report, 'SELECT _row_key AS row_key FROM "Receivables"'))
    assert Finding.objects.get().row_key == "2026-12-01 | Ravi"


def test_rules_to_run_after_a_change_include_rules_of_datasets_linked_to_it(loaded, chart):
    mine = make_rule(loaded, NEGATIVE, name="on sales")
    on_chart = make_rule(chart, "SELECT 1 AS row_key", name="on chart")
    make_rule(loaded, NEGATIVE, name="manual only", auto_run=False)
    make_rule(loaded, NEGATIVE, name="switched off", active=False)
    assert set(engine.rules_to_run_after_change(loaded)) == {mine}
    assert set(engine.rules_to_run_after_change(chart)) == {mine, on_chart}


def test_every_run_is_recorded(loaded):
    rule = make_rule(loaded, NEGATIVE)
    engine.run_rule(rule)
    engine.run_rule(rule, trigger=RuleRun.AFTER_LOAD)
    assert list(rule.runs.order_by("id").values_list("trigger", flat=True)) == [
        RuleRun.MANUAL,
        RuleRun.AFTER_LOAD,
    ]
