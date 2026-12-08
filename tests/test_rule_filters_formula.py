"""The check form as in My Insights: tests by column kind, "Any one of these", the Should
equal box's live check, and the Rule name box at the top.

Sales rows (voucher | line | date | account | amount):
    V1 | 1 | 2026-12-01 | A1 |  500
    V1 | 2 | 2026-12-01 | A2 | -500
    V2 | 1 | 2026-12-02 | A3 | -75.25
    V3 | 1 | 2026-12-03 |    |   10
    V4 | 1 | 2026-12-04 | A1 |  500
"""

import json

import pytest

from findata.models import Rule
from findata.rules import checks, engine
from findata.rules.checks import CheckProblem

from .test_rule_checks import loaded  # noqa: F401  (the fixture)

pytestmark = pytest.mark.django_db


def line(column, op, value="", value2="", any=False):
    return {"column": column, "op": op, "value": value, "value2": value2, "any": any}


def found(dataset, *lines):
    built = checks.build("custom", {"filters": list(lines)}, dataset)
    json.dumps(built.settings)  # saved as JSON with the rule
    return sorted(engine.find(dataset, built.sql, built.settings).rows), built


def url(dataset, tail=""):
    return f"/findata/{dataset.id}/rules/{tail}"


def test_text_tests_ignore_capitals_and_take_a_list(loaded):  # noqa: F811
    assert found(loaded, line("account_code", "in", "a1, A3"))[0] == ["V1 | 1", "V2 | 1", "V4 | 1"]
    # "is not one of" keeps the blank account too
    assert found(loaded, line("account_code", "not_in", "A1"))[0] == ["V1 | 2", "V2 | 1", "V3 | 1"]
    assert found(loaded, line("account_code", "starts", "a"))[0] == [
        "V1 | 1", "V1 | 2", "V2 | 1", "V4 | 1"
    ]  # fmt: skip
    assert found(loaded, line("account_code", "eq", "a2"))[0] == ["V1 | 2"]


def test_between_numbers_and_dates_with_one_side_open(loaded):  # noqa: F811
    keys, built = found(loaded, line("amount", "between", "-100", "100"))
    assert (
        keys == ["V2 | 1", "V3 | 1"] and "amount is from -100 to 100" in built.explanation.lower()
    )
    assert found(loaded, line("amount", "between", "", "0"))[0] == ["V1 | 2", "V2 | 1"]
    dates = line("voucher_date", "between", "2026-12-02", "2026-12-03")
    assert found(loaded, dates)[0] == ["V2 | 1", "V3 | 1"]
    assert found(loaded, line("voucher_date", "lt", "2026-12-02"))[0] == ["V1 | 1", "V1 | 2"]


def test_any_one_of_these_is_or_and_a_lone_line_there_must_pass(loaded):  # noqa: F811
    keys, built = found(
        loaded,
        line("amount", "lt", "100"),
        line("amount", "lt", "-100", any=True),
        line("account_code", "blank", any=True),
    )
    assert keys == ["V1 | 2", "V3 | 1"]
    assert " or " in built.explanation and " OR " in built.sql
    alone = found(loaded, line("amount", "lt", "0", any=True))[0]
    assert alone == ["V1 | 2", "V2 | 1"]


def test_a_test_the_column_does_not_have_is_refused(loaded):  # noqa: F811
    with pytest.raises(CheckProblem, match="Pick a test for “Amount”"):
        found(loaded, line("amount", "starts", "5"))
    with pytest.raises(CheckProblem, match="separated by commas"):
        found(loaded, line("account_code", "in", " , "))
    with pytest.raises(CheckProblem, match="“from” or a “to”"):
        found(loaded, line("amount", "between"))


def test_a_filter_saved_before_still_works(loaded):  # noqa: F811
    old = {"column": "amount", "op": "contains", "value": "500"}  # no value2 / any yet
    assert found(loaded, old)[0] == ["V1 | 1", "V1 | 2", "V4 | 1"]


def test_the_form_sends_both_boxes_and_the_to_value(acme, loaded):  # noqa: F811
    post = {
        "source": "check",
        "check_kind": "custom",
        "filter_column": ["amount", "account_code", "amount"],
        "filter_op": ["between", "blank", "lt"],
        "filter_value": ["-1000", "", "-100"],
        "filter_value2": ["100", "", ""],
        "filter_group": ["all", "any", "any"],
    }
    page = acme.post(url(loaded, "new/preview/"), post).content.decode()
    assert "2</strong> rows found" in page  # V1 | 2 (below -100) and V3 | 1 (no account)


def test_the_filter_box_offers_tests_by_column_kind(acme, loaded):  # noqa: F811
    page = acme.get(url(loaded, "new/"), {"check": "limit"}).content.decode()
    script = page.split('id="check-filter-config"')[1]
    config = json.loads(script.split(">", 1)[1].split("</script>")[0])
    assert ["between", "is between"] in config["ops"]["number"]
    assert ["in", "is one of"] in config["ops"]["text"] and ["lt", "is before"] in config["ops"][
        "date"
    ]
    assert {"name": "amount", "label": "Amount", "kind": "number"} in config["columns"]
    assert (
        "checkFilters(&#x27;check-filter-config&#x27;)" in page
        or "checkFilters('check-filter-config')" in page
    )
    assert "Any one of these" in page


def test_the_should_equal_box_checks_the_formula_as_you_type(acme, loaded):  # noqa: F811
    check = url(loaded, "new/formula/")
    good = acme.post(check, {"expected": "[Amount] * 2", "check_column": "amount"}).content.decode()
    assert "✓" in good and "a number" in good
    broken = acme.post(check, {"expected": "[Amount] +", "check_column": ""}).content.decode()
    assert "✗" in broken
    other = acme.post(check, {"expected": "[Amount] * 2", "check_column": "account_code"})
    assert "is text, but this formula gives a number" in other.content.decode()
    assert acme.post(check, {"expected": ""}).content.decode().strip() == ""


def test_the_rule_name_box_is_at_the_top_and_names_the_rule(acme, loaded):  # noqa: F811
    page = acme.get(url(loaded, "new/"), {"check": "limit"}).content.decode()
    assert 'id="rule-name"' in page and page.index('id="rule-name"') < page.index("1 · Limit")
    assert 'hx-include="#rule-carry, #rule-name"' in page
    assert 'id="rule-name"' in acme.get(url(loaded, "new/"), {"tab": "ai"}).content.decode()
    assert 'id="rule-name"' not in acme.get(url(loaded, "new/")).content.decode()  # the picker
    post = {"source": "check", "check_kind": "limit", "column": "amount", "test": "below",
            "limit": "0", "name": "My own name"}  # fmt: skip
    preview = acme.post(url(loaded, "new/preview/"), post).content.decode()
    # the suggestion goes to the page, which keeps a typed name ("My own name") in the box
    assert 'data-name="Amount below 0"' in preview and 'hx-include="#rule-name"' in preview
    rule = Rule.objects.create(company_key="acme", dataset=loaded, name="Old name", sql="SELECT 1")
    again = acme.get(url(loaded, "new/"), {"rule": rule.id, "tab": "ai"}).content.decode()
    assert 'id="rule-name" name="name" value="Old name"' in again
