"""Phase 16: the formula box's ready examples, [blanks] and date + days."""

import re

import pandas as pd
import pytest

from findata.core.formula import BLANK_WORDS, FUNCTION_SAMPLES, FUNCTIONS, FormulaError
from findata.core.frames import add_formula_column, formula_examples


@pytest.fixture
def sales():
    return pd.DataFrame(
        {
            "Region": ["North", "South"],
            "Sales": [100.0, 250.5],
            "Rate": [2, 3],
            "Bill date": pd.to_datetime(["2026-04-01", "2026-05-15"]),
            "Paid on": pd.to_datetime(["2026-04-10", "2026-06-01"]),
        }
    )


# What fills each blank so a sample can run on the frame above.
FILL = {"Field": "[Sales]", "Date": "[Bill date]", "Start": "[Bill date]", "End": "[Paid on]"}
TEXT_FUNCTIONS = {"CONTAINS", "STARTS_WITH", "ENDS_WITH", "SWITCH"}


def test_every_function_has_a_sample_that_uses_it():
    assert set(FUNCTION_SAMPLES) == set(FUNCTIONS)
    for name, sample in FUNCTION_SAMPLES.items():
        assert sample.startswith(name + "(")
        for blank in re.findall(r"\[(\w+)\?\]", sample):
            assert blank in BLANK_WORDS


@pytest.mark.parametrize(
    "name",
    [
        n
        for n in FUNCTION_SAMPLES
        if n not in {"SUM", "AVG", "MEDIAN", "MIN", "MAX", "COUNT", "COUNT_UNIQUE"}
    ],
)
def test_each_row_sample_works_once_its_blanks_are_filled(sales, name):
    fill = {**FILL, "Field": "[Region]"} if name in TEXT_FUNCTIONS else FILL
    formula = re.sub(r"\[(\w+)\?\]", lambda match: fill[match.group(1)], FUNCTION_SAMPLES[name])
    _, examples = formula_examples(sales, formula)
    assert examples


def test_an_unfilled_blank_says_what_to_do(sales):
    with pytest.raises(FormulaError, match=r"Replace \[Field\?\] with a column"):
        add_formula_column(sales, "x", 'IF([Field?] > 10, "Yes", "No")')


def test_a_real_column_named_like_a_blank_still_works(sales):
    assert add_formula_column(sales, "x", "[Rate] * 2")["x"].tolist() == [4, 6]
    with pytest.raises(FormulaError, match="is not a column"):
        add_formula_column(sales, "x", "[Cost?] * 2")  # not a blank word: the usual message


def test_a_date_plus_days_is_a_date(sales):
    out = add_formula_column(sales, "Due", "[Bill date] + 30")
    assert [str(day)[:10] for day in out["Due"]] == ["2026-05-01", "2026-06-14"]
    out = add_formula_column(sales, "Week before", "[Bill date] - 7")
    assert str(out["Week before"][0])[:10] == "2026-03-25"
    out = add_formula_column(sales, "Late", 'IF([Paid on] > [Bill date] + 10, "Late", "On time")')
    assert out["Late"].tolist() == ["On time", "Late"]


def test_days_plus_a_date_and_whole_days_only(sales):
    out = add_formula_column(sales, "Due", "30 + [Bill date]")
    assert str(out["Due"][0])[:10] == "2026-05-01"
    out = add_formula_column(sales, "Next", "[Bill date] + 1.9")  # whole days, like Excel
    assert str(out["Next"][0])[:10] == "2026-04-02"


def test_a_date_minus_a_date_points_to_days_between(sales):
    with pytest.raises(FormulaError, match="DAYS_BETWEEN"):
        add_formula_column(sales, "x", "[Paid on] - [Bill date]")
