"""Phase 17 step 6: rules re-run by themselves after an upload, undo or date removal."""

import pytest

from findata.models import Finding, Rule, RuleRun, Upload
from findata.rules import engine

from .conftest import define, sql
from .test_periodic import FEB, MARCH, RECEIVABLES
from .test_periodic import confirm as confirm_dated
from .test_periodic import send as send_dated
from .test_upload import confirm, send

pytestmark = pytest.mark.django_db

NEGATIVE_BALANCE = (
    "SELECT _row_key AS row_key, 'Balance is ' || \"opening_balance\" AS message "
    'FROM "Chart of Accounts" WHERE "opening_balance" < 0'
)
CHART_CSV = (
    "Account Code,Account Name,Group,Opening Balance\nA1,Cash,Assets,-100\nA2,Bank,Assets,50\n"
)
FIXED_CSV = "Account Code,Account Name,Group,Opening Balance\nA1,Cash,Assets,100\n"


@pytest.fixture(autouse=True)
def upload_folder(settings, tmp_path):
    settings.FINDATA = {**settings.FINDATA, "UPLOAD_DIR": str(tmp_path)}


def make_rule(dataset, sql_text, name="Negative balance", **extra):
    return Rule.objects.create(
        company_key="acme", dataset=dataset, kind=Rule.ERROR, name=name, sql=sql_text, **extra
    )


def open_keys(rule):
    return sorted(rule.findings.filter(status=Finding.OPEN).values_list("row_key", flat=True))


def test_a_confirmed_upload_re_runs_auto_rules_and_says_what_they_found(acme, chart):
    rule = make_rule(chart, NEGATIVE_BALANCE)
    manual = make_rule(chart, NEGATIVE_BALANCE, name="Only by hand", auto_run=False)
    off = make_rule(chart, NEGATIVE_BALANCE, name="Switched off", active=False)
    upload, _ = send(acme, chart, CHART_CSV)
    page = confirm(acme, upload)
    assert open_keys(rule) == ["A1"]
    run = rule.runs.get()
    assert (run.trigger, run.upload_id, run.opened) == (RuleRun.AFTER_LOAD, upload.id, 1)
    assert not manual.runs.exists() and not off.runs.exists()
    assert "Rules re-checked: 1 new error." in page.content.decode()


def test_a_fix_clears_the_finding_and_undo_opens_it_again(acme, chart):
    rule = make_rule(chart, NEGATIVE_BALANCE)
    confirm(acme, send(acme, chart, CHART_CSV)[0])
    fix, _ = send(acme, chart, FIXED_CSV)
    page = confirm(acme, fix)
    assert open_keys(rule) == [] and "nothing new, 1 fixed" in page.content.decode()
    page = acme.post(f"/findata/uploads/{fix.id}/undo/", follow=True)
    assert open_keys(rule) == ["A1"]
    assert "Rules re-checked: 1 new error." in page.content.decode()  # only the undo's own run


def test_a_change_to_a_linked_dataset_re_runs_rules_that_read_it(acme, chart, sales):
    sql(
        "INSERT INTO co_acme.chart_of_accounts (account_code, account_name) VALUES ('A1','Cash');"
        "INSERT INTO co_acme.sales (voucher_no, line_no, voucher_date, account_code, amount) "
        "VALUES ('V1',1,'2026-12-01','A1',500)"
    )
    linked = make_rule(
        sales,
        'SELECT _row_key AS row_key FROM "Sales" WHERE "account_code.opening_balance" < 0',
        name="Sale on a negative account",
    )
    confirm(acme, send(acme, chart, CHART_CSV)[0])
    assert open_keys(linked) == ["V1 | 1"]


def test_removing_a_date_re_runs_the_rules(acme):
    report = define("acme", RECEIVABLES)
    rule = make_rule(
        report,
        'SELECT _row_key AS row_key FROM "Receivables" WHERE "amount" > 250',
        name="Big balance",
    )
    confirm_dated(acme, send_dated(acme, report, FEB, as_of="2026-02-28")[0])
    confirm_dated(acme, send_dated(acme, report, MARCH, as_of="2026-03-31")[0])
    assert open_keys(rule) == ["2026-03-31 | P3"]
    page = acme.post(f"/findata/{report.id}/dates/2026-03-31/remove/", follow=True)
    removal = Upload.objects.latest("id")
    assert open_keys(rule) == [] and rule.runs.filter(upload=removal).exists()
    assert "1 fixed" in page.content.decode()


def test_a_rule_that_breaks_does_not_undo_the_saved_upload(acme, chart, monkeypatch):
    make_rule(chart, NEGATIVE_BALANCE)
    good = make_rule(chart, NEGATIVE_BALANCE, name="Second")
    real_run = engine.run_rule

    def flaky(rule, *args, **kwargs):
        if rule.name == "Negative balance":
            raise RuntimeError("disk full")
        return real_run(rule, *args, **kwargs)

    monkeypatch.setattr(engine, "run_rule", flaky)
    upload, _ = send(acme, chart, CHART_CSV)
    confirm(acme, upload)
    upload.refresh_from_db()
    assert upload.status == Upload.DONE
    assert open_keys(good) == ["A1"]


def test_a_failed_rule_is_counted_in_the_message(acme, chart):
    make_rule(chart, 'SELECT 1 AS row_key FROM "Nowhere"', name="Broken")
    page = confirm(acme, send(acme, chart, CHART_CSV)[0])
    assert "nothing new, 1 rule could not run." in page.content.decode()
