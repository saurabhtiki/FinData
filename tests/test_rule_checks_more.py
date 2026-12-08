"""Phase 18 steps 5 and 6: the other 19 ready-made checks, other data, and their forms.

Sales rows (voucher | line | date | account | amount), 1 Dec 2026 is a Tuesday:
    V1 | 1 | 2026-12-01 | A1 |  500
    V1 | 2 | 2026-12-01 | A2 | -500
    V2 | 1 | 2026-12-02 | A3 | -75.25
    V3 | 1 | 2026-12-03 |    |   10
    V4 | 1 | 2026-12-04 | A1 |  500
"""

import json

import pandas as pd
import pytest

from findata.models import Rule
from findata.rules import checks, engine
from findata.rules.checks import CheckProblem
from findata.rules.frames import FrameTarget

from .conftest import col, define, sql
from .test_rule_checks import loaded  # noqa: F401  (the fixture)

pytestmark = pytest.mark.django_db

DISPATCHES = {
    "name": "Dispatches",
    "kind": "transaction",
    "description": "",
    "columns": [col("Voucher no", is_key=True), col("Qty", "integer")],
}


def add_sale(voucher, day, account, amount, line=1):
    sql(
        "INSERT INTO co_acme.sales (voucher_no, line_no, voucher_date, account_code, amount) "
        "VALUES (%s, %s, %s, %s, %s)",
        [voucher, line, day, account, amount],
    )


def add_account(code, name, group, balance=0):
    sql(
        "INSERT INTO co_acme.chart_of_accounts (account_code, account_name, group_name, "
        "opening_balance) VALUES (%s, %s, %s, %s)",
        [code, name, group, balance],
    )


def run(dataset, kind, form):
    """{row_key: finding} of the check on the saved rows, and what build made."""
    built = checks.build(kind, form, dataset)
    return engine.find(dataset, built.sql, built.settings).rows, built


def keys(dataset, kind, form):
    return sorted(run(dataset, kind, form)[0])


@pytest.fixture
def dispatches(loaded):  # noqa: F811
    dataset = define("acme", DISPATCHES)
    sql(f"INSERT INTO co_acme.{dataset.table_name} (voucher_no, qty) VALUES ('V1', 1), ('V2', 2)")
    return dataset


# ---------- 🔍 one row at a time ----------


def test_custom_filter_finds_rows_passing_its_own_tests(loaded):  # noqa: F811
    form = {"filters": [{"column": "amount", "op": "gt", "value": "100"}]}
    found, built = run(loaded, "custom", form)
    assert sorted(found) == ["V1 | 1", "V4 | 1"]
    assert found["V1 | 1"]["message"] == "Matches: Amount is more than 100"
    assert "only for rows where" not in built.explanation  # the lines are the test itself
    with pytest.raises(CheckProblem, match="Add a test"):
        checks.build("custom", {"filters": []}, loaded)


def test_wrong_calculation_uses_labels_and_finds_the_difference(loaded):  # noqa: F811
    form = {"check_column": "amount", "expected": "[Line no] * 500", "allowed": "1"}
    found, built = run(loaded, "calculation", form)
    assert sorted(found) == ["V1 | 2", "V2 | 1", "V3 | 1"]
    assert found["V1 | 2"]["amount"] == 1500  # the difference, as no amount is picked
    assert found["V1 | 2"]["message"] == "Amount is -500 but [Line no] * 500 = 1,000 (off by 1,500)"
    assert built.suggests == "error"
    form["allowed"] = "600"
    assert keys(loaded, "calculation", form) == ["V1 | 2"]


@pytest.mark.parametrize(
    ("form", "message"),
    [
        ({"check_column": "amount", "expected": "[Nope] + 1"}, "is not a column"),
        ({"check_column": "voucher_no", "expected": "[Amount] + 1"}, "is text, but this formula"),
        ({"check_column": "amount", "expected": "SUM([Amount])"}, "one row"),
        ({"check_column": "amount", "expected": ""}, "Type a formula"),
    ],
)
def test_wrong_calculation_refuses_a_bad_formula(loaded, form, message):  # noqa: F811
    with pytest.raises(CheckProblem, match=message):
        checks.build("calculation", form, loaded)


def test_wrong_calculation_on_dates_and_text(loaded):  # noqa: F811
    assert keys(loaded, "calculation", {"check_column": "voucher_date",
                                        "expected": "[Voucher date]"}) == []  # fmt: skip
    form = {"check_column": "voucher_no", "expected": '"V1"', "blanks": False}
    assert keys(loaded, "calculation", form) == ["V2 | 1", "V3 | 1", "V4 | 1"]


def test_wrong_format_with_a_ready_format_or_a_pattern(loaded):  # noqa: F811
    assert len(keys(loaded, "format", {"format_column": "voucher_no", "format": "pan"})) == 5
    form = {"format_column": "voucher_no", "format": "custom", "pattern": "^V[12]$"}
    found, _ = run(loaded, "format", form)
    assert sorted(found) == ["V3 | 1", "V4 | 1"]
    assert found["V3 | 1"]["message"] == "Voucher no does not match the pattern ^V[12]$: V3"
    with pytest.raises(CheckProblem, match="not a valid pattern"):
        checks.build("format", {**form, "pattern": "("}, loaded)
    blank_too = {"format_column": "account_code", "format": "custom", "pattern": "^A.$"}
    assert keys(loaded, "format", blank_too) == []
    assert keys(loaded, "format", {**blank_too, "blank_ok": False}) == ["V3 | 1"]


def test_keyword_whole_words_parts_and_linked_columns(loaded):  # noqa: F811
    form = {"columns": ["account_code.account_name"], "words": "cash, nothing"}
    found, _ = run(loaded, "keyword", form)
    assert sorted(found) == ["V1 | 1", "V4 | 1"]
    assert found["V1 | 1"]["message"] == "Found: cash in Account code › Account name"
    assert keys(loaded, "keyword", {"columns": ["voucher_no"], "words": "v"}) == []
    assert len(keys(loaded, "keyword", {"columns": ["voucher_no"], "words": "v",
                                        "part": True})) == 5  # fmt: skip
    with pytest.raises(CheckProblem, match="needs text columns"):
        checks.build("keyword", {"columns": ["amount"], "words": "x"}, loaded)
    with pytest.raises(CheckProblem, match="at least one word"):
        checks.build("keyword", {"columns": ["voucher_no"], "words": " , "}, loaded)


def test_date_check_weekends_period_ends_ranges_and_times(loaded):  # noqa: F811
    add_sale("SAT", "2026-12-05", "A1", 1)
    add_sale("SUN", "2026-12-06", "A1", 1)
    add_sale("END", "2026-12-30", "A1", 1)
    form = {"date": "voucher_date", "test": "weekend", "weekend": "sat_sun"}
    found, _ = run(loaded, "date", form)
    assert sorted(found) == ["SAT | 1", "SUN | 1"]
    assert found["SUN | 1"]["message"] == "Voucher date is a Sunday, Sun 06 Dec 2026"
    assert keys(loaded, "date", {**form, "weekend": "sun"}) == ["SUN | 1"]
    period = {"date": "voucher_date", "test": "period_end", "period": "month", "days": "2"}
    assert keys(loaded, "date", period) == ["END | 1"]
    outside = {"date": "voucher_date", "test": "outside", "start": "2026-12-02",
               "end": "2026-12-05"}  # fmt: skip
    assert keys(loaded, "date", outside) == ["END | 1", "SUN | 1", "V1 | 1", "V1 | 2"]
    with pytest.raises(CheckProblem, match="must not be before"):
        checks.build("date", {**outside, "end": "2026-01-01"}, loaded)
    with pytest.raises(CheckProblem, match="holds dates only"):
        checks.build("date", {"date": "voucher_date", "test": "time", "time_from": "9",
                              "time_to": "18"}, loaded)  # fmt: skip
    with pytest.raises(CheckProblem, match="different column"):
        checks.build("date", {"date": "voucher_date", "test": "before",
                              "other_date": "voucher_date"}, loaded)  # fmt: skip


def test_date_check_working_hours_on_a_table_with_times():
    frame = pd.DataFrame(
        {"When": pd.to_datetime(["2026-03-02 10:00", "2026-03-02 22:30", "2026-03-03 03:00"])}
    )
    target = FrameTarget("Log", {"Log": frame})
    form = {"date": "When", "test": "time", "time_from": "9:00", "time_to": "21:00"}
    assert keys(target, "date", form) == ["2", "3"]
    night = {**form, "time_from": "21:00", "time_to": "06:00"}  # crosses midnight
    assert keys(target, "date", night) == ["1"]


def test_same_value_in_two_columns(loaded):  # noqa: F811
    add_sale("SAME", "2026-12-05", "A1", 1)  # amount 1 = line 1
    form = {"column_a": "amount", "column_b": "line_no", "test": "same"}
    found, built = run(loaded, "two_columns", form)
    assert list(found) == ["SAME | 1"] and built.name == "Amount = Line no"
    assert "SAME | 1" not in keys(loaded, "two_columns", {**form, "test": "different"})
    with pytest.raises(CheckProblem, match="different column"):
        checks.build("two_columns", {**form, "column_b": "amount"}, loaded)


# ---------- 💰 amounts that stand out ----------


def test_round_amount(loaded):  # noqa: F811
    found, _ = run(loaded, "round", {"value": "amount", "multiple": "500"})
    assert sorted(found) == ["V1 | 1", "V1 | 2", "V4 | 1"]
    assert found["V1 | 2"]["message"] == "Amount -500 is a multiple of 500"
    assert keys(loaded, "round", {"value": "amount", "multiple": "500", "at_least": "600"}) == []
    with pytest.raises(CheckProblem, match="more than 0"):
        checks.build("round", {"value": "amount", "multiple": "0"}, loaded)


def test_compare_with_its_own_history(loaded):  # noqa: F811
    add_sale("LOW", "2026-12-05", "A1", 100)
    form = {"value": "amount", "mode": "history", "stat": "avg", "per": "account_code",
            "date": "voucher_date", "months": "3", "direction": "below", "pct": "50"}  # fmt: skip
    found, _ = run(loaded, "compare", form)
    assert list(found) == ["LOW | 1"]
    assert found["LOW | 1"]["message"] == "Amount 100 vs average 500 (-80%)"
    assert found["LOW | 1"]["amount"] == 400
    assert keys(loaded, "compare", {**form, "stat": "last"}) == ["LOW | 1"]


def test_compare_with_a_value_in_other_data(loaded):  # noqa: F811
    form = {"value": "amount", "mode": "other", "other": "Chart of Accounts",
            "match": [["account_code", "account_code"]], "other_value": "opening_balance",
            "direction": "above"}  # fmt: skip
    assert keys(loaded, "compare", form) == ["V1 | 1", "V4 | 1"]
    assert keys(loaded, "compare", {**form, "direction": "below"}) == ["V1 | 2", "V2 | 1"]
    with pytest.raises(CheckProblem, match="pick at least one pair"):
        checks.build("compare", {**form, "match": []}, loaded)
    with pytest.raises(CheckProblem, match="not one of the other data"):
        checks.build("compare", {**form, "other": "Nope"}, loaded)


def test_ratio_per_row_and_per_group(loaded):  # noqa: F811
    form = {"top": "amount", "bottom": "line_no", "as_pct": False, "test": "below", "low": "0"}
    assert keys(loaded, "ratio", form) == ["V1 | 2", "V2 | 1"]
    per = {**form, "per": "account_code", "test": "above", "high": "100"}
    found, _ = run(loaded, "ratio", per)
    assert list(found) == ["A1"]  # (500 + 500) ÷ (1 + 1)
    assert found["A1"]["message"] == "A1: Amount ÷ Line no = 500 (above 100)"
    with pytest.raises(CheckProblem, match="must not be more than"):
        checks.build("ratio", {**form, "test": "outside", "low": "5", "high": "1"}, loaded)


# ---------- 👯 repeats and look-alikes ----------


def test_similar_names(chart):
    for code, name in (("B1", "Sharma Traders"), ("B2", "Sharma Tradres Ltd"), ("B3", "Rent")):
        add_account(code, name, "Vendors")
    form = {"name": "account_name", "similarity": "85", "ignore": "ltd"}
    found, _ = run(chart, "similar", form)
    assert list(found) == ["Sharma Traders ↔ Sharma Tradres Ltd"]
    assert found["Sharma Traders ↔ Sharma Tradres Ltd"]["message"].endswith("% alike")
    assert keys(chart, "similar", {**form, "ignore": ""}) == []  # "ltd" makes them too far
    with pytest.raises(CheckProblem, match="from 50 to 100"):
        checks.build("similar", {**form, "similarity": "20"}, chart)


def test_shared_value_here_and_in_other_data(chart, dispatches):
    add_account("B1", "Cash", "Assets")
    add_account("B2", "Bank", "ASSETS ")  # case and spaces are ignored
    found, built = run(chart, "shared", {"shared": "group_name", "owner": "account_name"})
    assert list(found) == ["ASSETS"] or list(found) == ["Assets"]
    assert "used by 2 Account name values: Bank, Cash" in next(iter(found.values()))["message"]
    assert built.suggests == "error"
    form = {"shared": "account_code", "owner": "account_name", "other": "Dispatches",
            "other_shared": "voucher_no", "other_owner": "qty"}  # fmt: skip
    assert keys(chart, "shared", form) == []  # no account code is a voucher no


def test_opposite_entries(loaded):  # noqa: F811
    form = {"match": ["voucher_no"], "value": "amount", "how": "sign", "within_amount": "0",
            "date": "voucher_date", "days": "0"}  # fmt: skip
    found, _ = run(loaded, "opposite", form)
    assert sorted(found) == ["V1 | 1", "V1 | 2"]
    assert found["V1 | 1"]["message"] == "Opposite of row V1 | 2 (same day)"
    assert found["V1 | 1"]["amount"] == 500


# ---------- 🔗 something missing ----------


def test_sequence_gap_lists_each_missing_number(loaded):  # noqa: F811
    add_sale("V7", "2026-12-05", "A1", 1)
    found, _ = run(loaded, "gap", {"number": "voucher_no", "prefix": "V"})
    assert sorted(found) == ["V5", "V6"]
    assert found["V5"]["message"] == "Missing between V4 and V7"
    assert keys(loaded, "gap", {"number": "voucher_no", "prefix": "X"}) == []


def test_missing_match_reads_another_dataset_both_ways(loaded, dispatches):  # noqa: F811
    sql(f"INSERT INTO co_acme.{dispatches.table_name} (voucher_no, qty) VALUES ('v 9', 1)")
    form = {"other": "Dispatches", "match": [["voucher_no", "voucher_no"]], "loose": True}
    found, built = run(loaded, "missing_match", form)
    assert sorted(found) == ["V3 | 1", "V4 | 1"]
    assert found["V3 | 1"]["message"] == "No match in Dispatches for Voucher no V3"
    assert '"Dispatches"' in built.sql
    both = keys(loaded, "missing_match", {**form, "both_ways": True})
    assert both == ["Dispatches: v 9", "V3 | 1", "V4 | 1"]


def test_missing_match_on_transform_tables_uses_another_table():
    tables = {
        "Sales": pd.DataFrame({"Bill": ["B1", "B2", "B3"], "Amount": [5, 6, 7]}),
        "Paid": pd.DataFrame({"Bill no": ["b1", "B3"]}),
    }
    target = FrameTarget("Sales", tables)
    assert checks.others(target) == ["Paid"]
    assert list(checks.other_pickers(target, "Paid")) == ["Bill no"]
    form = {"other": "Paid", "match": [["Bill", "Bill no"]], "loose": True, "amount": "Amount"}
    found, _ = run(target, "missing_match", form)
    assert list(found) == ["2"] and found["2"]["amount"] == 6


def test_a_rule_reading_other_data_runs_again_when_that_data_changes(loaded, dispatches):  # noqa: F811
    built = checks.build(
        "missing_match", {"other": "Dispatches", "match": [["voucher_no", "voucher_no"]]}, loaded
    )
    rule = Rule.objects.create(
        company_key="acme", dataset=loaded, name="No dispatch", kind=Rule.ERROR,
        sql=built.sql, settings=built.settings, check_kind="missing_match",
    )  # fmt: skip
    assert rule in engine.rules_to_run_after_change(dispatches)
    [result] = engine.run_rules([rule])
    assert result.ok and result.found == 2


# ---------- 📈 over time and big players ----------


def test_trend_against_the_month_before_and_runs(loaded):  # noqa: F811
    add_sale("NOV", "2026-11-15", "A1", 2000)
    form = {"date": "voucher_date", "period": "month", "measure": "sum", "measure_a": "amount",
            "compare": "previous", "direction": "below", "pct": "50"}  # fmt: skip
    found, _ = run(loaded, "trend", form)
    assert list(found) == ["Dec 2026"]
    assert found["Dec 2026"]["message"] == "Dec 2026: 434.75 vs before 2,000 (-78.30%)"
    per = {**form, "by": "account_code", "pct": "40"}  # A1: 1,000 vs 2,000
    assert keys(loaded, "trend", per) == ["A1 · Dec 2026"]
    runs = {**form, "compare": "runs", "runs": "2", "way": "falling"}
    assert keys(loaded, "trend", runs) == []
    with pytest.raises(CheckProblem, match="from 2 to 12"):
        checks.build("trend", {**runs, "runs": "1"}, loaded)


def test_trend_against_a_budget_in_other_data(loaded):  # noqa: F811
    form = {"date": "voucher_date", "period": "month", "measure": "count", "compare": "budget",
            "other": "Chart of Accounts", "budget_date": "nope", "budget_value": "x"}  # fmt: skip
    with pytest.raises(CheckProblem, match="Its date column"):
        checks.build("trend", form, loaded)


def test_ageing_from_a_date_or_the_latest_one(loaded):  # noqa: F811
    form = {"date": "voucher_date", "days": "28", "as_on": "2026-12-31"}
    found, _ = run(loaded, "ageing", form)
    assert sorted(found) == ["V1 | 1", "V1 | 2", "V2 | 1"]
    assert found["V2 | 1"]["message"] == (
        "Voucher date 02 Dec 2026 is 29 days old (as on 31 Dec 2026)"
    )
    assert keys(loaded, "ageing", {"date": "voucher_date", "days": "2"}) == ["V1 | 1", "V1 | 2"]


def test_new_value_and_quiet_then_active(loaded):  # noqa: F811
    form = {"value": "account_code", "date": "voucher_date", "days": "30", "since": "2026-12-02"}
    found, _ = run(loaded, "new_value", form)
    assert list(found) == ["V2 | 1"]
    assert found["V2 | 1"]["message"] == "A3: new, first seen 02 Dec 2026, this row on day 1"
    with pytest.raises(CheckProblem, match="Amount at stake"):
        checks.build("new_value", {**form, "at_least": "10"}, loaded)
    assert keys(loaded, "new_value", {**form, "at_least": "10", "amount": "amount"}) == []
    add_sale("BACK", "2027-08-01", "A1", 50)
    quiet = {"value": "account_code", "date": "voucher_date", "months": "6", "amount": "amount"}
    found, _ = run(loaded, "quiet", quiet)
    assert list(found) == ["BACK | 1"]
    assert found["BACK | 1"]["message"] == (
        "A1: nothing for 7 whole months (last on 04 Dec 2026), then 01 Aug 2027, 50"
    )


def test_top_n_and_share(loaded):  # noqa: F811
    form = {"by": "account_code", "measure": "sum", "measure_a": "amount", "mode": "share",
            "share": "50"}  # fmt: skip
    found, _ = run(loaded, "top", form)
    assert list(found) == ["A1"] and found["A1"]["amount"] == 1000
    top = {**form, "mode": "top", "n": "2"}
    assert keys(loaded, "top", top) == ["(blank)", "A1"]
    assert keys(loaded, "top", {**top, "together": "500"}) == []


# ---------- quoting, settings and every check ----------


def test_odd_labels_are_quoted_in_messages(loaded):  # noqa: F811
    sql("UPDATE findata_datasetcolumn SET label = 'Amt $USD ''x''' WHERE name = 'amount'")
    found, built = run(loaded, "round", {"value": "amount", "multiple": "500"})
    assert found["V1 | 1"]["message"] == "Amt $USD 'x' 500 is a multiple of 500"
    assert set(built.settings) == {"multiple"}


def test_a_date_filter_keeps_json_friendly_settings(loaded):  # noqa: F811
    form = {"column": "amount", "test": "below", "limit": "0",
            "filters": [{"column": "voucher_date", "op": "ge", "value": "2026-12-02"}]}  # fmt: skip
    found, built = run(loaded, "limit", form)
    assert list(found) == ["V2 | 1"]
    json.dumps(built.settings)  # a rule's settings are saved as JSON


def test_other_data_that_cant_load_stops_only_its_rule(loaded, dispatches, monkeypatch):  # noqa: F811
    from findata.rules import sources

    other = checks.build("missing_match", {"other": "Dispatches",
                                           "match": [["voucher_no", "voucher_no"]]}, loaded)  # fmt: skip
    simple = checks.build("limit", {"column": "amount", "test": "below", "limit": "0"}, loaded)
    rules = [
        Rule.objects.create(
            company_key="acme", dataset=loaded, name=name, sql=built.sql, settings=built.settings
        )
        for name, built in (("Needs dispatches", other), ("Negative", simple))
    ]
    real = sources._load_table

    def too_big(duck, dataset, required=True):
        if dataset.name == "Dispatches":
            raise sources.RuleError("“Dispatches” has more than 1 rows, too many to check at once.")
        return real(duck, dataset, required)

    monkeypatch.setattr(sources, "_load_table", too_big)
    runs = {run.rule.name: run for run in engine.run_rules(rules)}
    assert not runs["Needs dispatches"].ok and "Dispatches" in runs["Needs dispatches"].message
    assert runs["Negative"].ok and runs["Negative"].found == 2


def test_unquoted_reads_rerun_but_mentions_do_not(loaded, dispatches):  # noqa: F811
    reads = Rule.objects.create(
        company_key="acme", dataset=loaded, name="Reads", settings={},
        sql="SELECT _row_key AS row_key FROM \"Sales\" WHERE voucher_no NOT IN "
            "(SELECT voucher_no FROM dispatches)",
    )  # fmt: skip
    mentions = Rule.objects.create(
        company_key="acme", dataset=loaded, name="Mentions", settings={},
        sql="SELECT _row_key AS row_key, 'see Dispatches' AS message FROM \"Sales\"",
    )  # fmt: skip
    again = engine.rules_to_run_after_change(dispatches)
    assert reads in again and mentions not in again


def test_a_date_time_key_reads_the_same_in_any_time_zone(settings):
    from findata.rules.sources import load

    log = define("acme", {"name": "Log", "kind": "transaction", "description": "",
                          "columns": [col("At", "datetime", is_key=True), col("Who")]})  # fmt: skip
    sql(f"INSERT INTO co_acme.{log.table_name} (at, who) VALUES ('2026-03-02 21:30+05:30', 'A')")
    keys = []
    for zone in ("Asia/Kolkata", "UTC"):
        settings.TIME_ZONE = zone
        data = load(log)
        try:
            keys.append(data.connection.execute(f"SELECT _row_key FROM ({data.plain_select})")
                        .fetchone()[0])  # fmt: skip
        finally:
            data.connection.close()
    assert keys == ["2026-03-02 16:00:00+00", "2026-03-02 16:00:00+00"]
    found = engine.find(log, 'SELECT _row_key AS row_key FROM "Log"')  # its row copy too
    assert found.rows["2026-03-02 16:00:00+00"]["row_data"]["at"] == "02-03-2026 16:00"


def test_a_finding_that_is_not_a_row_gets_no_row_copy():
    target = FrameTarget("T", {"T": pd.DataFrame({"No": ["1", "2", "4"], "Amount": [5, 6, 7]})})
    found, _ = run(target, "gap", {"number": "No"})
    assert list(found) == ["3"] and found["3"]["row_data"] == {}  # not row 3 (No 4)


def test_ratio_reads_only_the_limit_boxes_shown():
    target = FrameTarget("T", {"T": pd.DataFrame({"A": [5, 50], "B": [1, 1]})})
    form = {"top": "A", "bottom": "B", "as_pct": False, "test": "above", "high": "10", "low": "x"}
    assert keys(target, "ratio", form) == ["2"]


def test_a_big_number_after_many_small_ones_still_loads(dispatches):
    """DuckDB guessed a whole-number column's type from a sample of its rows: a big number it
    did not sample crashed every preview ("out of range for type INT")."""
    rows = [f"('D{number}', {number})" for number in range(6000)]
    rows.insert(4127, "('BIG', 3011871303)")  # where it was in the data that crashed
    sql(f"INSERT INTO co_acme.{dispatches.table_name} (voucher_no, qty) VALUES {', '.join(rows)}")
    found = engine.find(
        dispatches, 'SELECT _row_key AS row_key FROM "Dispatches" WHERE "qty" > 9999'
    )
    assert list(found.rows) == ["BIG"]


def test_the_at_list_offers_the_dataset_then_what_it_links_to(loaded):  # noqa: F811
    from findata.rules.ai import mention_groups

    groups = mention_groups(loaded)
    assert [group["name"] for group in groups] == ["Sales", "Chart of Accounts"]
    amount = next(item for item in groups[0]["fields"] if item["name"] == "amount")
    assert amount["kind"] == "number" and "number" in amount["help"]
    tables = {"Bills": pd.DataFrame({"No": ["1"]}), "T": pd.DataFrame({"Amt": [5], "On": ["x"]})}
    groups = mention_groups(FrameTarget("T", tables))  # the checked table first
    assert [group["name"] for group in groups] == ["T", "Bills"]
    assert [(item["name"], item["kind"]) for item in groups[0]["fields"]] == [
        ("Amt", "number"),
        ("On", "text"),
    ]


def test_every_check_explains_itself_on_a_simple_form(loaded):  # noqa: F811
    for check in checks.CHECKS.values():
        assert check.title and check.summary and check.examples
        assert len(check.title) <= 40


# ---------- the form ----------


def url(dataset, tail=""):
    return f"/findata/{dataset.id}/rules/{tail}"


def test_the_form_offers_other_data_then_its_columns(acme, loaded, dispatches):  # noqa: F811
    page = acme.get(url(loaded, "new/check/"), {"kind": "missing_match"}).content.decode()
    assert '<option value="Dispatches"' in page and "Pick the other data first" in page
    assert 'hx-vals=\'{"reload": "1"}\'' in page
    again = acme.get(
        url(loaded, "new/check/"),
        {"check_kind": "missing_match", "reload": "1", "other": "Dispatches",
         "filter_column": "amount", "filter_op": "gt", "filter_value": "5"},
    ).content.decode()  # fmt: skip
    assert 'name="match_main"' in again and 'name="match_other"' in again
    assert '<option value="Dispatches" selected' in again
    assert (
        '"rows": [{"column": "amount", "op": "gt", "value": "5", "value2": "", "any": false}]'
        in again
    )  # kept


def test_preview_and_save_a_check_that_reads_other_data(acme, loaded, dispatches):  # noqa: F811
    post = {"source": "check", "check_kind": "missing_match", "other": "Dispatches",
            "match_main": ["voucher_no", ""], "match_other": ["voucher_no", ""], "loose": "on"}  # fmt: skip
    page = acme.post(url(loaded, "new/preview/"), post).content.decode()
    assert "2</strong> rows found" in page
    form = {"other": "Dispatches", "match": [["voucher_no", "voucher_no"]], "loose": True,
            "both_ways": False, "amount": "", "filters": []}  # fmt: skip
    response = acme.post(
        url(loaded, "new/save/"),
        {"source": "check", "check_kind": "missing_match", "check_form": json.dumps(form),
         "name": "No dispatch", "kind": "error"},
    )  # fmt: skip
    assert response.status_code == 204
    rule = Rule.objects.get(name="No dispatch")
    assert rule.findings.count() == 2


def test_wrong_calculation_form_has_starters_and_shows_boxes_by_column_kind(acme, loaded):  # noqa: F811
    page = acme.get(url(loaded, "new/"), {"check": "calculation"}).content.decode()
    assert 'data-text="[A?] + [B?]"' in page and ">Rate by type<" in page  # My Insights' starters
    # the formula box: column chips, signs, functions, the IF / SWITCH builders and a live check
    assert 'x-data="formulaBox()"' in page and 'data-name="Line no"' in page
    assert 'data-sign="&lt;&gt;"' in page and 'aria-label="Functions"' in page
    assert "IF / Else if" in page and "SWITCH" in page
    assert f'hx-post="{url(loaded, "new/formula/")}"' in page
    assert "includes(kinds[state[&#x27;check_column&#x27;]])" in page or (
        "includes(kinds[state['check_column']])" in page
    )
    assert "x-model=\"state['check_column']\"" in page


def test_custom_filter_form_starts_with_a_test_line(acme, loaded):  # noqa: F811
    page = acme.get(url(loaded, "new/"), {"check": "custom"}).content.decode()
    assert "Find rows where…" in page and "at least one test" in page
    assert "if (!rows.length) add(false)" in page
