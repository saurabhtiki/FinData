"""Phase 17 review fixes: locked DuckDB, safe check forms, quoting, links, settings, speed."""

import json

import pandas as pd
import pytest

from findata.models import Rule
from findata.rules import checks, engine, sources
from findata.rules.frames import FrameTarget
from findata.rules.sqlguard import SqlRefused, parameters

from .conftest import sql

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


def url(dataset, tail=""):
    return f"/findata/{dataset.id}/rules/{tail}"


# ---------- 1. a rule can't read a file ----------


def test_a_rule_cannot_read_a_file_even_through_a_with_block(tmp_path):
    secret = tmp_path / "secret.csv"
    secret.write_text("password\nhunter2\n")
    path = secret.as_posix()
    target = FrameTarget("T", {"T": pd.DataFrame({"x": [1]})})
    with pytest.raises(SqlRefused, match="did not run"):
        engine.find(target, f'WITH "{path}" AS (SELECT * FROM "{path}") SELECT * FROM "{path}"')


# ---------- 2 + 8. the check form is checked before it is saved or shown ----------


def save_check(acme, dataset, form):
    post = {
        "source": "check",
        "check_kind": "limit",
        "check_form": form if isinstance(form, str) else json.dumps(form),
        "name": "Below zero",
        "kind": "error",
    }
    return acme.post(url(dataset, "new/save/"), post)


def test_a_bad_test_in_a_blank_filter_line_is_refused(acme, loaded):
    form = {"column": "amount", "test": "below", "limit": "0",
            "filters": [{"column": "", "op": "'+alert(1)+'", "value": ""}]}  # fmt: skip
    response = save_check(acme, loaded, form)
    assert "Only rows where" in response.content.decode()
    assert not Rule.objects.exists()


def test_only_checked_filter_lines_are_saved(acme, loaded):
    form = {"column": "amount", "test": "below", "limit": "0",
            "filters": [{"column": "", "op": "", "value": "x"},
                        {"column": "voucher_no", "op": "eq", "value": "V1"}]}  # fmt: skip
    assert save_check(acme, loaded, form).status_code == 204
    saved = Rule.objects.get().check_form["filters"]
    assert saved == [
        {"column": "voucher_no", "op": "eq", "value": "V1", "value2": "", "any": False}
    ]


def test_an_odd_test_already_saved_is_not_put_in_the_page(acme, loaded):
    rule = make_rule(loaded, NEGATIVE)
    rule.check_kind = "limit"
    rule.check_form = {"column": "amount", "test": "below", "limit": "0",
                       "filters": [{"column": "", "op": "'+alert(1)+'"}]}  # fmt: skip
    rule.save()
    page = acme.get(url(loaded, f"new/?rule={rule.id}")).content.decode()
    assert "alert(1)" not in page


@pytest.mark.parametrize("form", ["[]", '"text"', '{"filters": ["x"]}', '{"filters": "x"}'])
def test_a_broken_check_form_is_a_plain_message(acme, loaded, form):
    response = save_check(acme, loaded, form)
    assert response.status_code == 200 and "lost" in response.content.decode()


# ---------- 3 + 9. labels with ' or $ in the ready-made checks ----------


@pytest.mark.parametrize(
    "kind, form",
    [
        ("top_rows", {"column": "Owner's $USD", "way": "highest", "n": "1"}),
        ("top_groups", {"by": "Owner's $USD", "measure": "sum", "column": "Owner's $USD"}),
        ("duplicate", {"columns": ["Owner's $USD"]}),
        ("limit", {"column": "Owner's $USD", "test": "below", "limit": "0"}),
    ],
)
def test_labels_with_quotes_or_dollars_still_build(kind, form):
    target = FrameTarget("T", {"T": pd.DataFrame({"Owner's $USD": [-5.0, -5.0, 3.0]})})
    built = checks.build(kind, {"n": "1", **form, "filters": []}, target)
    found = engine.find(target, built.sql, built.settings)
    assert found.rows
    assert "Owner's $USD" in next(iter(found.rows.values()))["message"]


def test_a_dollar_inside_quotes_is_not_a_setting():
    text = """SELECT 'Price $USD' AS m, "Rate $X" FROM t WHERE a < $limit AND b = 'it''s $no'"""
    assert parameters(text) == ["limit"]


# ---------- 4 + 6. linked datasets ----------


def test_a_link_to_a_key_that_has_grown_to_two_columns_is_left_out(loaded, chart):
    chart.columns.filter(name="account_name").update(is_key=True)
    assert sources.link_columns(loaded) == []
    assert list(engine.find(loaded, NEGATIVE).rows) == ["V1 | 1"]


def test_a_linked_dataset_with_nothing_saved_does_not_stop_other_rules(loaded):
    sql("DROP TABLE co_acme.chart_of_accounts CASCADE")
    run = engine.run_rule(make_rule(loaded, NEGATIVE))
    assert run.ok and run.found == 1


# ---------- 5. settings that are not real numbers ----------


@pytest.mark.parametrize("value", ["nan", "inf", "1e400"])
def test_a_setting_that_is_not_a_real_number_is_refused(acme, loaded, value):
    post = {"source": "sql", "sql": NEGATIVE.replace("< 0", "< $limit"),
            "setting__limit": value, "name": "Odd", "kind": "error"}  # fmt: skip
    page = acme.post(url(loaded, "new/save/"), post).content.decode()
    assert "real number" in page and not Rule.objects.exists()


# ---------- 7. one read of the data for all the rules of a dataset ----------


def test_the_rules_of_a_dataset_share_one_read_of_its_rows(loaded, monkeypatch):
    reads = []
    real_load = sources.load
    monkeypatch.setattr(
        sources, "load", lambda dataset, sqls=(): reads.append(1) or real_load(dataset, sqls)
    )
    rules = [make_rule(loaded, NEGATIVE, name=f"Rule {number}") for number in range(3)]
    runs = engine.run_rules(rules)
    assert len(reads) == 1 and [run.found for run in runs] == [1, 1, 1]


def test_when_the_rows_cant_be_read_every_rule_says_why(loaded):
    rules = [make_rule(loaded, NEGATIVE, name=f"Rule {number}") for number in range(2)]
    sql("DROP TABLE co_acme.sales")
    runs = engine.run_rules(rules)
    assert [run.ok for run in runs] == [False, False]
    assert all("no saved rows" in run.message for run in runs)


def test_a_transform_rule_loads_only_the_tables_it_reads(settings):
    settings.FINDATA = {"RULE_MAX_ROWS": 2, "GET_COMPANY": "demo.hooks.current_company"}
    big = pd.DataFrame({"y": [1, 2, 3]})
    target = FrameTarget("T", {"T": pd.DataFrame({"x": [-1, 2]}), "Big": big})
    assert list(engine.find(target, 'SELECT _row_key AS row_key FROM "T" WHERE x < 0').rows) == [
        "1"
    ]
    with pytest.raises(Exception, match="too many"):
        engine.find(target, 'SELECT _row_key AS row_key FROM "Big"')
