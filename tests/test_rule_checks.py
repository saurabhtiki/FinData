"""Phase 17 step 3: "Pick a check" forms write the rule SQL."""

import pytest

from findata.rules import checks, engine
from findata.rules.checks import CheckProblem

from .conftest import sql

pytestmark = pytest.mark.django_db


@pytest.fixture
def loaded(sales):
    sql(
        "INSERT INTO co_acme.chart_of_accounts (account_code, account_name, group_name, "
        "opening_balance) VALUES ('A1','Cash','Assets',100.50), ('A2','Sales','Income',0), "
        "('A3','Rent','Expense',-20)"
    )
    sql(
        "INSERT INTO co_acme.sales (voucher_no, line_no, voucher_date, account_code, amount) "
        "VALUES ('V1',1,'2026-12-01','A1',500), ('V1',2,'2026-12-01','A2',-500), "
        "('V2',1,'2026-12-02','A3',-75.25), ('V3',1,'2026-12-03',NULL,10), "
        "('V4',1,'2026-12-04','A1',500)"
    )
    return sales


def keys_found(dataset, kind, form):
    built = checks.build(kind, form, dataset)
    found = engine.find(dataset, built.sql, built.settings)
    return sorted(found.rows), built


def test_limit_below_finds_negative_amounts_and_suggests_an_error(loaded):
    keys, built = keys_found(loaded, "limit", {"column": "amount", "test": "below", "limit": "0"})
    assert keys == ["V1 | 2", "V2 | 1"]
    assert built.suggests == "error"
    assert built.name == "Amount below 0"


def test_limit_outside_a_range_and_a_limit_with_commas(loaded):
    form = {"column": "amount", "test": "outside", "limit": "-100", "limit_high": "1,000"}
    keys, _ = keys_found(loaded, "limit", form)
    assert keys == ["V1 | 2"]
    form["limit_high"] = "5"
    with pytest.raises(CheckProblem, match="Highest allowed"):
        checks.build("limit", {**form, "limit": "10"}, loaded)


def test_a_linked_column_can_be_the_tested_column(loaded):
    form = {"column": "account_code.opening_balance", "test": "below", "limit": "0"}
    keys, _ = keys_found(loaded, "limit", form)
    assert keys == ["V2 | 1"]


def test_only_rows_where_narrows_the_check(loaded):
    form = {
        "column": "amount",
        "test": "below",
        "limit": "0",
        "filters": [{"column": "voucher_no", "op": "eq", "value": "V2"}],
    }
    keys, built = keys_found(loaded, "limit", form)
    assert keys == ["V2 | 1"]
    assert "only for rows where Voucher no is V2" in built.explanation


def test_filters_on_numbers_dates_blanks_and_text_contains(loaded):
    def count(*lines):
        keys, _ = keys_found(
            loaded,
            "limit",
            {"column": "amount", "test": "above", "limit": "-999", "filters": lines},
        )
        return len(keys)

    assert count({"column": "amount", "op": "gt", "value": "100"}) == 2
    assert count({"column": "voucher_date", "op": "ge", "value": "2026-12-03"}) == 2
    assert count({"column": "account_code", "op": "blank"}) == 1
    assert count({"column": "account_code", "op": "not_blank"}) == 4
    assert count({"column": "voucher_no", "op": "contains", "value": "v1"}) == 2
    assert count({"column": "", "op": "eq", "value": "x"}) == 5  # an empty line is ignored


def test_blank_check_names_what_is_missing(loaded):
    keys, built = keys_found(loaded, "blank", {"columns": ["account_code", "amount"]})
    assert keys == ["V3 | 1"]
    found = engine.find(loaded, built.sql, built.settings)
    assert found.rows["V3 | 1"]["message"] == "Blank: Account code"


def test_duplicate_check_finds_rows_that_repeat(loaded):
    keys, _ = keys_found(loaded, "duplicate", {"columns": ["account_code", "amount"]})
    assert keys == ["V1 | 1", "V4 | 1"]
    keys, _ = keys_found(loaded, "duplicate", {"columns": ["account_code"]})
    assert keys == ["V1 | 1", "V4 | 1"]  # the blank account is never a match


def test_outlier_check_flags_a_value_far_from_the_usual(loaded):
    for number in range(6):
        sql(
            "INSERT INTO co_acme.sales (voucher_no, line_no, voucher_date, account_code, amount) "
            "VALUES (%s, 1, '2026-12-05', 'A1', %s)",
            [f"W{number}", 100 + number],
        )
    sql(
        "INSERT INTO co_acme.sales (voucher_no, line_no, voucher_date, account_code, amount) "
        "VALUES ('BIG', 1, '2026-12-05', 'A1', 90000)"
    )
    keys, built = keys_found(
        loaded, "outlier", {"column": "amount", "direction": "above", "per": ["account_code"]}
    )
    assert "BIG | 1" in keys
    assert "W3 | 1" not in keys  # a usual value is left alone
    assert built.suggests == "flag"
    keys, _ = keys_found(loaded, "outlier", {"column": "amount", "direction": "below"})
    assert "BIG | 1" not in keys


def test_top_rows_takes_the_lowest_or_highest_n(loaded):
    keys, _ = keys_found(loaded, "top_rows", {"column": "amount", "way": "lowest", "n": "2"})
    assert keys == ["V1 | 2", "V2 | 1"]
    keys, built = keys_found(loaded, "top_rows", {"column": "amount", "way": "highest", "n": "1"})
    assert keys == ["V1 | 1"]
    found = engine.find(loaded, built.sql, built.settings)
    assert found.rows["V1 | 1"]["message"] == "No. 1 highest Amount: 500.00"


def test_top_groups_adds_up_per_group(loaded):
    form = {"by": "account_code", "measure": "sum", "column": "amount", "n": "1"}
    keys, built = keys_found(loaded, "top_groups", form)
    assert keys == ["A1"]  # 500 + 500
    assert built.name == "Top 1 Account code"
    keys, _ = keys_found(loaded, "top_groups", {"by": "account_code", "measure": "count", "n": "5"})
    assert keys == ["A1", "A2", "A3"]  # the blank group is left out


@pytest.mark.parametrize(
    ("kind", "form", "message"),
    [
        ("nothing", {}, "Pick one of the checks"),
        ("limit", {"column": "voucher_no", "limit": "1"}, "needs a number column"),
        ("limit", {"column": "amount", "limit": "abc"}, "must be a number"),
        ("limit", {"column": "nope", "limit": "1"}, "Pick a column"),
        ("limit", {"column": "amount", "limit": ""}, "Type a number"),
        ("blank", {"columns": []}, "at least one column"),
        ("blank", {"columns": ["nope"]}, "not a column"),
        ("top_rows", {"column": "amount", "n": "0"}, "1 or more"),
        (
            "limit",
            {"column": "amount", "limit": "1", "filters": [{"column": "amount", "op": "gt"}]},
            "Type a value",
        ),
        (
            "limit",
            {
                "column": "amount",
                "limit": "1",
                "filters": [{"column": "voucher_date", "op": "eq", "value": "soon"}],
            },
            "needs a date",
        ),
    ],
)
def test_a_form_that_cannot_make_a_check_says_why(loaded, kind, form, message):
    with pytest.raises(CheckProblem, match=message):
        checks.build(kind, form, loaded)


def test_every_check_has_a_builder_and_unique_field_names():
    assert set(checks.CHECKS) == set(checks.BUILDERS)
    for check in checks.CHECKS.values():
        names = [item.name for item in check.fields]
        assert len(names) == len(set(names))
