"""Phase 19: Reconcile two tables - the matching logic ported from recon_core_reco.py."""

import pandas as pd
import pytest

from findata.transform.engine.exceptions import InvalidStepParamsError
from findata.transform.engine.ops_reconcile import (
    METHOD_ROW,
    METHOD_SUM,
    apply_reconcile,
    describe_reconcile,
    key_cleaner,
    required_reconcile,
    summarise,
    validate_reconcile,
)
from findata.transform.engine.registry import CATEGORY_COMBINE, OPERATION_REGISTRY


def _params(**extra) -> dict:
    params = {
        "key_pairs": [{"left": "Invoice No", "right": "Inv Number"}],
        "amount_pairs": [{"left": "IGST", "right": "IGST"}],
        "method": METHOD_SUM,
        "tolerance": 0,
        "ignore_special": True,
        "ignore_case": True,
    }
    params.update(extra)
    return params


def _run(left: pd.DataFrame, right: pd.DataFrame, **extra) -> tuple[pd.DataFrame, list[str]]:
    return apply_reconcile({"left": left, "right": right}, _params(**extra))


def _status(result: pd.DataFrame, side: str, label: str = "IGST-IGST") -> list[str]:
    return result.loc[result["Side"] == side, f"{label} Status"].tolist()


@pytest.fixture
def books() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "Invoice No": ["Inv-12", "INV 13", "A/14"],
            "IGST": ["100", "50", "30"],
            "Party": ["X", "Y", "Z"],
        },
        dtype="string",
    )


@pytest.fixture
def portal() -> pd.DataFrame:
    return pd.DataFrame(
        {"Inv Number": ["INV12", "inv13", "B15"], "IGST": ["100", "49", "70"]}, dtype="string"
    )


class TestKeys:
    def test_special_characters_and_case_are_ignored_by_default(self):
        clean = key_cleaner(_params())
        assert {clean(value) for value in ["Inv-12", "INV 12", "inv/12", "INV12"]} == {"INV12"}

    def test_kept_characters_stay(self):
        clean = key_cleaner(_params(keep_characters="/"))
        assert clean("inv/12-a") == "INV/12A"

    def test_special_characters_can_be_kept_and_case_respected(self):
        clean = key_cleaner(_params(ignore_special=False, ignore_case=False))
        assert clean("  Inv-12 ") == "Inv-12"

    def test_replace_values_run_top_to_bottom_not_case_sensitive(self):
        clean = key_cleaner(
            _params(
                replace_values=[
                    {"find": "PVT LTD", "replace_with": ""},
                    {"find": "ltd", "replace_with": "LIMITED"},
                ]
            )
        )
        assert clean("ABC Pvt Ltd") == "ABC"
        assert clean("XYZ Ltd.") == "XYZLIMITED"

    def test_a_replacement_is_plain_text_not_a_pattern(self):
        clean = key_cleaner(
            _params(
                ignore_special=False,
                ignore_case=False,
                replace_values=[{"find": "a.b", "replace_with": r"\1"}],
            )
        )
        assert clean("a.b axb") == r"\1 axb"

    def test_inv_dash_12_matches_inv12(self):
        left = pd.DataFrame({"Invoice No": ["Inv-12"], "IGST": [100]})
        right = pd.DataFrame({"Inv Number": ["INV12"], "IGST": [100]})
        result, _ = _run(left, right)
        assert result["Match key"].tolist() == ["INV12", "INV12"]
        assert result["IGST-IGST Status"].tolist() == ["Matched", "Matched"]

    def test_several_key_columns_make_one_key(self):
        left = pd.DataFrame({"GSTIN": ["27AB"], "Invoice No": ["1"], "IGST": [5]})
        right = pd.DataFrame({"GSTIN": ["27ab"], "Inv Number": [1.0], "IGST": [5]})
        result, _ = _run(
            left,
            right,
            key_pairs=[
                {"left": "GSTIN", "right": "GSTIN"},
                {"left": "Invoice No", "right": "Inv Number"},
            ],
        )
        assert result["Match key"].tolist() == ["27AB | 1", "27AB | 1"]
        assert set(result["IGST-IGST Status"]) == {"Matched"}


class TestTotalPerKey:
    def test_status_difference_and_layout(self, books, portal):
        result, _ = _run(books, portal)
        assert list(result.columns) == [
            "Side",
            "Row no.",
            "Match key",
            "L: Invoice No",
            "L: IGST",
            "L: Party",
            "R: Inv Number",
            "R: IGST",
            "IGST-IGST Status",
            "IGST-IGST Difference",
        ]
        assert result["Side"].tolist() == ["Left"] * 3 + ["Right"] * 3
        assert result["Row no."].tolist() == [1, 2, 3, 1, 2, 3]
        assert _status(result, "Left") == ["Matched", "Unmatched", "Unmatched"]
        assert _status(result, "Right") == ["Matched", "Unmatched", "Unmatched"]
        assert result["IGST-IGST Difference"].tolist() == [0, 1, 30, 0, 1, -70]
        # a Left row's R: columns are blank, and the other way round
        assert result.loc[0, "R: IGST"] is pd.NA or pd.isna(result.loc[0, "R: IGST"])
        assert pd.isna(result.loc[3, "L: Party"])

    def test_tolerance_lets_a_small_difference_match(self, books, portal):
        result, _ = _run(books, portal, tolerance=1)
        assert _status(result, "Left")[1] == "Matched"

    def test_rows_with_the_same_key_are_added_up(self):
        left = pd.DataFrame({"Invoice No": ["A", "A"], "IGST": [60, 40]})
        right = pd.DataFrame({"Inv Number": ["a"], "IGST": [100]})
        result, warnings = _run(left, right)
        assert set(result["IGST-IGST Status"]) == {"Matched"}
        assert not any("both sides" in warning for warning in warnings)

    def test_float_noise_does_not_break_an_exact_match(self):
        left = pd.DataFrame({"Invoice No": ["A", "A"], "IGST": [0.1, 0.2]})
        right = pd.DataFrame({"Inv Number": ["A"], "IGST": [0.3]})
        result, _ = _run(left, right)
        assert set(result["IGST-IGST Status"]) == {"Matched"}

    def test_each_pair_is_checked_on_its_own(self):
        left = pd.DataFrame({"Invoice No": ["A"], "IGST": [10], "CGST": [5]})
        right = pd.DataFrame({"Inv Number": ["A"], "IGST": [10], "CGST": [6]})
        result, _ = _run(
            left,
            right,
            amount_pairs=[{"left": "IGST", "right": "IGST"}, {"left": "CGST", "right": "CGST"}],
        )
        assert set(result["IGST-IGST Status"]) == {"Matched"}
        assert set(result["CGST-CGST Status"]) == {"Unmatched"}


class TestRowByRow:
    def test_rows_pair_one_to_one_top_to_bottom(self):
        left = pd.DataFrame({"Invoice No": ["A", "A", "A"], "IGST": [10, 10, 20]})
        right = pd.DataFrame({"Inv Number": ["A", "A"], "IGST": [20, 10]})
        result, warnings = _run(left, right, method=METHOD_ROW)
        assert _status(result, "Left") == ["Matched", "Unmatched", "Matched"]
        assert _status(result, "Right") == ["Matched", "Matched"]
        matched_row = result["IGST-IGST Matched row"]
        assert matched_row[result["Side"] == "Left"].tolist()[0] == 2
        assert pd.isna(matched_row[result["Side"] == "Left"].tolist()[1])
        assert matched_row[result["Side"] == "Right"].tolist() == [3, 1]
        assert result["IGST-IGST Difference"].tolist() == [0, 10, 0, 0, 0]
        assert any("more than one row on both sides" in warning for warning in warnings)

    def test_tolerance_applies_per_row(self):
        left = pd.DataFrame({"Invoice No": ["A"], "IGST": [100.4]})
        right = pd.DataFrame({"Inv Number": ["A"], "IGST": [100]})
        result, _ = _run(left, right, method=METHOD_ROW, tolerance=0.5)
        assert set(result["IGST-IGST Status"]) == {"Matched"}
        assert result["IGST-IGST Difference"].round(2).tolist() == [0.4, 0.4]


class TestBlanksAndWarnings:
    def test_blank_keys_are_kept_unmatched_and_never_match_each_other(self):
        left = pd.DataFrame({"Invoice No": [None, "  ", "A"], "IGST": [5, 7, 1]})
        right = pd.DataFrame({"Inv Number": [None, "A"], "IGST": [5, 1]})
        for method in (METHOD_SUM, METHOD_ROW):
            result, warnings = _run(left, right, method=method)
            assert result["Match key"].tolist() == ["(blank)", "(blank)", "A", "(blank)", "A"]
            assert result["IGST-IGST Status"].tolist() == [
                "Unmatched",
                "Unmatched",
                "Matched",
                "Unmatched",
                "Matched",
            ]
            assert any("2 Left row(s) and 1 Right row(s) have no key" in w for w in warnings)

    def test_a_key_made_only_of_special_characters_is_blank(self):
        left = pd.DataFrame({"Invoice No": ["--"], "IGST": [5]})
        right = pd.DataFrame({"Inv Number": ["//"], "IGST": [5]})
        result, _ = _run(left, right)
        assert set(result["IGST-IGST Status"]) == {"Unmatched"}

    def test_text_in_an_amount_column_counts_as_zero_with_a_warning(self):
        left = pd.DataFrame({"Invoice No": ["A", "B"], "IGST": ["N/A", "1,000"]})
        right = pd.DataFrame({"Inv Number": ["A", "B"], "IGST": ["0", "1000"]})
        result, warnings = _run(left, right)
        assert set(result["IGST-IGST Status"]) == {"Matched"}
        assert any(
            "Left column 'IGST' has 1 value(s) that aren't numbers" in w and '"N/A"' in w
            for w in warnings
        )

    def test_empty_tables_give_an_empty_answer(self):
        left = pd.DataFrame(
            {"Invoice No": pd.Series([], dtype="string"), "IGST": pd.Series([], dtype="string")}
        )
        right = pd.DataFrame(
            {"Inv Number": pd.Series([], dtype="string"), "IGST": pd.Series([], dtype="string")}
        )
        result, _ = _run(left, right)
        assert result.empty and "IGST-IGST Status" in result.columns


class TestSummary:
    def test_totals_follow_the_original_tool_right_unmatched_is_negative(self, books, portal):
        result, _ = _run(books, portal)
        (summary,) = summarise(result, _params())
        assert summary.label == "IGST-IGST" and summary.method == "Sum Value"
        assert (summary.total_left, summary.total_right, summary.difference) == (180, 219, -39)
        assert (summary.reconciled_left, summary.reconciled_right) == (100, 100)
        assert (summary.unreconciled_left, summary.unreconciled_right) == (80, -119)
        assert (summary.matched_left_rows, summary.left_rows) == (1, 3)

    def test_row_method_is_named_row_value(self, books, portal):
        result, _ = _run(books, portal, method=METHOD_ROW)
        assert summarise(result, _params(method=METHOD_ROW))[0].method == "Row Value"

    def test_a_table_missing_the_step_columns_says_so(self, books, portal):
        result, _ = _run(books, portal)
        with pytest.raises(InvalidStepParamsError, match="no longer has column"):
            summarise(result.drop(columns=["IGST-IGST Status"]), _params())


class TestChecks:
    COLUMNS = {"left": ["Invoice No", "IGST"], "right": ["Inv Number", "IGST"]}

    def test_a_good_form_passes(self):
        validate_reconcile(self.COLUMNS, _params())

    @pytest.mark.parametrize(
        ("change", "message"),
        [
            ({"key_pairs": []}, "pair of key columns"),
            ({"amount_pairs": []}, "pair of columns to reconcile"),
            ({"key_pairs": [{"left": "Invoice No", "right": ""}]}, "pick a column on both sides"),
            (
                {"amount_pairs": [{"left": "GST", "right": "IGST"}]},
                "Left table has no column 'GST'",
            ),
            (
                {"key_pairs": [{"left": "Invoice No", "right": "Inv"}]},
                "Right table has no column 'Inv'",
            ),
            ({"tolerance": -1}, "can't be negative"),
            ({"method": "magic"}, "Pick a method"),
        ],
    )
    def test_a_bad_form_names_the_box_to_fix(self, change, message):
        with pytest.raises(InvalidStepParamsError, match=message):
            validate_reconcile(self.COLUMNS, _params(**change))

    def test_a_replay_with_a_renamed_column_says_which(self, books, portal):
        with pytest.raises(InvalidStepParamsError, match="Right table has no column 'Inv Number'"):
            _run(books, portal.rename(columns={"Inv Number": "Doc No"}))

    def test_describe_and_required_columns(self):
        step = {"inputs": {"left": "books", "right": "2b"}, "params": _params()}
        assert describe_reconcile(step) == (
            "Reconciled books with 2b on Invoice No ↔ Inv Number: IGST-IGST (total per key)"
        )
        assert required_reconcile(_params()) == {
            "left": ["Invoice No", "IGST"],
            "right": ["Inv Number", "IGST"],
        }

    def test_registered_in_combine_and_kept_out_of_ask_ai(self):
        spec = OPERATION_REGISTRY["reconcile"]
        assert spec.category == CATEGORY_COMBINE and not spec.ai_ready


# ---------- review fixes ----------


def test_a_key_on_one_side_only_never_matches_even_at_zero():
    left = pd.DataFrame({"Invoice No": ["INV9", "INV1"], "IGST": [0.0, 0.5]})
    right = pd.DataFrame({"Inv Number": ["INV2"], "IGST": [0.0]})
    result, _ = _run(left, right, tolerance=1)
    assert _status(result, "Left") == ["Unmatched", "Unmatched"]
    assert _status(result, "Right") == ["Unmatched"]


def test_float_noise_on_big_totals_still_matches():
    left = pd.DataFrame({"Invoice No": ["K"], "IGST": [100000000.1]})
    right = pd.DataFrame({"Inv Number": ["K", "K"], "IGST": [99999999.9, 0.2]})
    result, _ = _run(left, right)
    assert _status(result, "Left") == ["Matched"]
    # Row by row: one row each, the Right one carrying float noise from an earlier sum
    noisy = pd.DataFrame({"Inv Number": ["K"], "IGST": [99999999.9 + 0.2]})
    result, _ = _run(left, noisy, method=METHOD_ROW)
    assert _status(result, "Left") == ["Matched"]


def test_whole_numbers_in_a_text_column_lose_the_dot_zero():
    left = pd.DataFrame(
        {"Invoice No": pd.Series(["INV-7", 12.0], dtype=object), "IGST": [1.0, 5.0]}
    )
    right = pd.DataFrame({"Inv Number": ["INV7", "120", "12"], "IGST": [1.0, 5.0, 5.0]})
    result, _ = _run(left, right)
    assert result.loc[result["Side"] == "Left", "Match key"].tolist() == ["INV7", "12"]
    assert _status(result, "Right") == ["Matched", "Unmatched", "Matched"]


@pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
def test_a_tolerance_that_is_not_an_ordinary_number_is_refused(value):
    with pytest.raises(InvalidStepParamsError, match="ordinary number"):
        validate_reconcile({}, _params(tolerance=value))


def test_a_kept_bar_in_keys_cannot_join_two_keys_into_one():
    params = {
        "key_pairs": [{"left": "A", "right": "A"}, {"left": "B", "right": "B"}],
        "amount_pairs": [{"left": "V", "right": "V"}],
        "ignore_special": False,
    }
    left = pd.DataFrame({"A": ["x | y"], "B": ["z"], "V": [1.0]})
    right = pd.DataFrame({"A": ["x"], "B": ["y | z"], "V": [1.0]})
    result, _ = apply_reconcile({"left": left, "right": right}, params)
    assert result["V-V Status"].tolist() == ["Unmatched", "Unmatched"]
    assert result["Match key"].tolist() == ["X | Y | Z", "X | Y | Z"]  # shown the same, kept apart
