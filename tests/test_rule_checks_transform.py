"""Phase 18 step 7: every ready-made check on a Transform table (an in-memory frame).

Column names here are as people type them in a spreadsheet: spaces, a quote and a "$".

    Bill no | Party's name   | Bill date  | Amt $USD | Tax | GSTIN
    B1      | Sharma Traders | 2026-11-02 | 1000     | 180 | 27AAPFU0939F1ZV
    B2      | Sharma Tradres | 2026-12-05 | 500      | 90  | bad
    B4      | Mehta          | 2026-12-06 | -1000    | 0   | (blank)
    B5      | Mehta          | 2026-12-07 | 333      | 60  | 27AAPFU0939F1ZV
"""

import pandas as pd
import pytest

from findata.rules import checks, engine
from findata.rules.frames import FrameTarget

SALES = pd.DataFrame(
    {
        "Bill no": ["B1", "B2", "B4", "B5"],
        "Party's name": ["Sharma Traders", "Sharma Tradres", "Mehta", "Mehta"],
        "Bill date": pd.to_datetime(["2026-11-02", "2026-12-05", "2026-12-06", "2026-12-07"]),
        "Amt $USD": [1000, 500, -1000, 333],
        "Tax": [180, 90, 0, 60],
        "GSTIN": ["27AAPFU0939F1ZV", "bad", None, "27AAPFU0939F1ZV"],
    }
)
PAID = pd.DataFrame({"Bill": ["b1", "B5"], "Paid $": [900, 300]})  # "b1" matches B1
AMT, DATE, PARTY = "Amt $USD", "Bill date", "Party's name"

# kind → (form, row keys found). Row keys are row numbers ("1" = B1) or the check's own key.
# fmt: off
FORMS = {
    "limit": ({"column": AMT, "test": "below", "limit": "0"}, ["3"]),
    "blank": ({"columns": ["GSTIN"]}, ["3"]),
    "duplicate": ({"columns": [PARTY]}, ["3", "4"]),
    "outlier": ({"column": AMT, "sensitivity": "high"}, []),  # 4 rows: too few to judge
    "top_rows": ({"column": AMT, "way": "highest", "n": "1"}, ["1"]),
    "top_groups": ({"by": PARTY, "measure": "count", "n": "1"}, ["Mehta"]),
    "custom": ({"filters": [{"column": "Tax", "op": "eq", "value": "0"}]}, ["3"]),
    "calculation": ({"check_column": "Tax", "expected": f"[{AMT}] * 18 / 100", "allowed": "1"},
                    ["3"]),  # row 4: 59.94 vs 60 is within 1
    "format": ({"format_column": "GSTIN", "format": "gstin"}, ["2"]),
    "keyword": ({"columns": [PARTY], "words": "mehta"}, ["3", "4"]),
    "date": ({"date": DATE, "test": "weekend", "weekend": "sat_sun"}, ["2", "3"]),
    "two_columns": ({"column_a": AMT, "column_b": "Tax", "test": "same"}, []),
    "round": ({"value": AMT, "multiple": "1000"}, ["1", "3"]),
    "compare": ({"value": AMT, "mode": "other", "other": "Paid", "match": [["Bill no", "Bill"]],
                 "other_value": "Paid $", "direction": "above"}, ["1", "4"]),
    "ratio": ({"top": "Tax", "bottom": AMT, "as_pct": True, "test": "below", "low": "17"},
              ["3"]),
    "similar": ({"name": PARTY, "similarity": "85"}, ["Sharma Traders ↔ Sharma Tradres"]),
    "shared": ({"shared": "GSTIN", "owner": PARTY}, ["27AAPFU0939F1ZV"]),
    "opposite": ({"match": [PARTY], "value": AMT, "how": "sign", "within_amount": "0"}, []),
    "gap": ({"number": "Bill no", "prefix": "B"}, ["B3"]),
    "missing_match": ({"other": "Paid", "match": [["Bill no", "Bill"]], "loose": True},
                      ["2", "3"]),
    "trend": ({"date": DATE, "period": "month", "measure": "count", "compare": "previous",
               "direction": "above", "pct": "50"}, ["Dec 2026"]),
    "ageing": ({"date": DATE, "days": "30", "as_on": "2026-12-07"}, ["1"]),
    "new_value": ({"value": PARTY, "date": DATE, "days": "30", "since": "2026-12-01"},
                  ["2", "3", "4"]),  # Mehta is new on 6 Dec: both its rows
    "quiet": ({"value": "GSTIN", "date": DATE, "months": "1"}, ["4"]),
    "top": ({"by": PARTY, "measure": "sum", "measure_a": AMT, "mode": "top", "n": "1"},
            ["Sharma Traders"]),
}
# fmt: on


def target():
    return FrameTarget("Sales", {"Sales": SALES.copy(), "Paid": PAID.copy()})


def test_every_check_has_a_transform_case():
    assert sorted(FORMS) == sorted(checks.CHECKS)


@pytest.mark.parametrize("kind", sorted(FORMS))
def test_every_check_runs_on_a_transform_table(kind):
    form, expected = FORMS[kind]
    built = checks.build(kind, form, target())
    found = engine.find(target(), built.sql, built.settings)
    assert sorted(found.rows) == sorted(expected)
    for row in found.rows.values():
        assert row["message"]


def test_the_quote_and_dollar_in_names_stay_text():
    built = checks.build("round", {"value": AMT, "multiple": "1000"}, target())
    assert set(built.settings) == {"multiple"}  # "$USD" is part of a name, not a setting
    found = engine.find(target(), built.sql, built.settings).rows
    assert found["1"]["message"] == "Amt $USD 1,000 is a multiple of 1,000"


def test_dates_typed_as_text_are_not_offered_as_dates():
    frame = SALES.assign(**{DATE: ["02-11-2026", "05-12-2026", "06-12-2026", "07-12-2026"]})
    text_dates = FrameTarget("Sales", {"Sales": frame})
    assert checks.pickers(text_dates)[DATE].kind == "text"
    with pytest.raises(checks.CheckProblem, match="needs a date column"):
        checks.build("ageing", {"date": DATE, "days": "30"}, text_dates)
