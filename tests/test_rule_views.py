"""Phase 17 step 5: the Errors & flags screens."""

import json

import pytest

from findata.models import Finding, Rule
from findata.rules import ai, engine
from findata.transform.ai.providers import AiSettings

from .conftest import sql

pytestmark = pytest.mark.django_db

NEGATIVE = (
    'SELECT _row_key AS row_key, \'Below zero\' AS message FROM "Sales" WHERE "amount" < $limit'
)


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


@pytest.fixture
def rule(loaded):
    made = Rule.objects.create(
        company_key="acme",
        dataset=loaded,
        kind=Rule.ERROR,
        name="Negative",
        sql=NEGATIVE,
        settings={"limit": 0},
    )
    engine.run_rule(made)
    return made


def url(dataset, tail=""):
    return f"/findata/{dataset.id}/rules/{tail}"


def check_post(**extra):
    return {
        "source": "check",
        "check_kind": "limit",
        "column": "amount",
        "test": "below",
        "limit": "0",
        "rule_id": "",
        **extra,
    }


def test_the_rules_page_lists_errors_and_flags_with_open_counts(acme, rule):
    page = acme.get(url(rule.dataset)).content.decode()
    assert "Errors" in page and "Flags" in page and "Negative" in page
    assert "1 open" in page
    data_page = acme.get(f"/findata/{rule.dataset.id}/").content.decode()
    assert "Errors &amp; flags" in data_page and 'title="1 open error"' in data_page


def test_new_rule_page_offers_checks_and_the_check_form(acme, loaded):
    page = acme.get(url(loaded, "new/")).content.decode()
    assert "Pick a check" in page and "Top N groups" in page
    form = acme.get(url(loaded, "new/check/?kind=limit")).content.decode()
    assert 'name="column"' in form and "Account code › Opening balance" in form


def test_preview_of_a_check_shows_the_rows_and_a_save_form(acme, loaded):
    page = acme.post(url(loaded, "new/preview/"), check_post()).content.decode()
    assert "V1 | 1" in page and "row found" in page
    assert 'data-name="Amount below 0"' in page  # fills an empty Rule name box
    assert 'value="error" class="join-item btn btn-sm checked:btn-error" aria-label="Error"' in page


def test_a_check_form_problem_is_shown_plainly(acme, loaded):
    page = acme.post(url(loaded, "new/preview/"), check_post(limit="abc")).content.decode()
    assert "must be a number" in page


def test_saving_a_check_rule_rebuilds_its_sql_and_runs_it(acme, loaded):
    form = {"column": "amount", "test": "below", "limit": "0", "filters": []}
    response = acme.post(
        url(loaded, "new/save/"),
        {
            "source": "check",
            "check_kind": "limit",
            "check_form": json.dumps(form),
            "sql": "SELECT 'tampered' AS row_key",
            "name": "Below zero",
            "kind": "error",
            "auto_run": "off",
        },
    )
    assert response.status_code == 204
    saved = Rule.objects.get(name="Below zero")
    assert response["HX-Redirect"] == url(loaded, f"{saved.id}/")
    assert "tampered" not in saved.sql and saved.check_kind == "limit"
    assert saved.auto_run is False
    assert list(saved.findings.values_list("row_key", flat=True)) == ["V1 | 1"]


def test_saving_sql_with_settings_and_a_duplicate_name(acme, loaded, rule):
    post = {
        "source": "sql",
        "sql": NEGATIVE,
        "setting__limit": "10",
        "name": "Negative",
        "kind": "flag",
    }
    assert "already a rule called" in acme.post(url(loaded, "new/save/"), post).content.decode()
    post["name"] = "Under ten"
    assert acme.post(url(loaded, "new/save/"), post).status_code == 204
    saved = Rule.objects.get(name="Under ten")
    assert saved.settings == {"limit": 10} and saved.kind == "flag" and saved.auto_run
    assert saved.findings.count() == 2


def test_sql_that_does_not_run_is_not_saved(acme, loaded):
    post = {"source": "sql", "sql": "DROP TABLE x", "name": "Bad", "kind": "error"}
    page = acme.post(url(loaded, "new/save/"), post).content.decode()
    assert "Not saved" in page and not Rule.objects.filter(name="Bad").exists()


def test_changing_a_rule_keeps_its_id_and_bumps_the_version(acme, rule):
    post = {
        "source": "sql",
        "sql": NEGATIVE,
        "setting__limit": "100",
        "name": "Negative",
        "kind": "error",
        "rule_id": str(rule.id),
    }
    assert acme.post(url(rule.dataset, "new/save/"), post).status_code == 204
    rule.refresh_from_db()
    assert (rule.version, rule.settings) == (2, {"limit": 100})
    page = acme.get(url(rule.dataset, f"new/?rule={rule.id}")).content.decode()
    assert "Change “Negative”" in page and 'name="setting__limit" value="100"' in page


def test_ask_ai_without_a_connection_says_how_to_connect(acme, loaded):
    page = acme.get(url(loaded, "new/?tab=ai")).content.decode()
    assert "/transform/ai/?place=rules" in page and "Open Transform" not in page
    answer = acme.post(url(loaded, "new/ask/"), {"request": "x"}).content.decode()
    assert "Set up the AI first" in answer


def test_ask_ai_shows_the_ai_rule_with_its_history(acme, loaded, monkeypatch):
    import findata.rules_views as views

    monkeypatch.setattr(views, "_ai_settings", lambda request: AiSettings("claude", "", "k", "m"))
    reply = {"sql": NEGATIVE, "kind": "error", "name": "AI negative", "settings": {"limit": 0}}
    monkeypatch.setattr(ai, "chat", lambda *args: json.dumps(reply))
    page = acme.post(url(loaded, "new/ask/"), {"request": "negative amounts"}).content.decode()
    assert "V1 | 1" in page and 'data-name="AI negative"' in page
    assert 'id="ai-history"' in page and "negative amounts" in page


def test_the_rule_page_lists_findings_by_status(acme, rule):
    page = acme.get(url(rule.dataset, f"{rule.id}/")).content.decode()
    assert "V1 | 1" in page and "Below zero" in page and "Waive" not in page
    assert ">Rule<" in page.split("<thead")[1] and ">Negative</td>" in page  # the Rule column
    cleared = acme.get(url(rule.dataset, f"{rule.id}/?status=cleared")).content.decode()
    assert "V1 | 1" not in cleared


def test_the_found_rows_columns_are_columns_of_the_findings_table(acme, rule):
    finding = rule.findings.get()
    finding.row_data = {"voucher_no": "V1", "amount": "-75.25"}
    finding.save()
    page = acme.get(url(rule.dataset, f"{rule.id}/")).content.decode()
    header = page.split("<thead")[1].split("</thead>")[0]
    labels = [column.label for column in rule.dataset.columns.all()]
    assert all(label in header for label in labels)
    body = page.split("<tbody")[1].split("</tbody>")[0]
    assert "-75.25" in body and "<details" not in body and "own columns (" in page
    found = acme.get(url(rule.dataset, f"{rule.id}/?q=-75.25")).content.decode()
    assert "V1 | 1" in found  # the row's values can be searched too


def test_run_switch_and_delete(acme, rule):
    sql("UPDATE co_acme.sales SET amount = 1")
    acme.post(url(rule.dataset, f"{rule.id}/run/"))
    assert rule.findings.get().status == Finding.CLEARED
    acme.post(url(rule.dataset, f"{rule.id}/switch/"), {"switch": "auto_run"})
    rule.refresh_from_db()
    assert rule.auto_run is False
    acme.post(url(rule.dataset, "run/"))
    acme.post(url(rule.dataset, f"{rule.id}/delete/"))
    assert not Rule.objects.filter(pk=rule.pk).exists()


def test_people_without_rights_can_look_but_not_change(acme, rule, settings):
    settings.FINDATA = {
        **settings.FINDATA,
        "CAN_EDIT_DEFINITIONS": lambda request: False,
        "CAN_UPLOAD": lambda request: False,
    }
    assert acme.get(url(rule.dataset)).status_code == 200
    page = acme.get(url(rule.dataset, f"{rule.id}/")).content.decode()
    assert ">Run now</button>" not in page
    assert acme.get(url(rule.dataset, "new/")).status_code == 403
    assert acme.post(url(rule.dataset, f"{rule.id}/run/")).status_code == 403
    assert acme.post(url(rule.dataset, f"{rule.id}/delete/")).status_code == 403


def test_another_companys_rule_is_not_found(acme, rule):
    Rule.objects.filter(pk=rule.pk).update(company_key="other")
    assert acme.get(url(rule.dataset, f"{rule.id}/")).status_code == 404
