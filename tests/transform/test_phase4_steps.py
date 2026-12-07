"""Phase 4: many calculations per group / pivot, date-aware rank / sort / filter, AND / OR."""

import json

import pandas as pd
import pytest

from findata.transform.engine.exceptions import InvalidStepParamsError
from findata.transform.engine.ops_aggregate import (
    apply_groupby_aggregate,
    apply_pivot,
    apply_rank_within_group,
    describe_groupby_aggregate,
    validate_groupby_aggregate,
)
from findata.transform.engine.ops_common import column_kind
from findata.transform.engine.ops_rows import (
    apply_filter_rows,
    apply_sort_rows,
    describe_filter_rows,
)
from findata.transform.step_form import upgrade_rows
from tests.transform.conftest import store_of

INVOICES = pd.DataFrame(
    {
        "Invoice": ["A1", "A2", "A3", "A4", "A5"],
        "City": ["Delhi", "Delhi", "Mumbai", "Pune", "Mumbai"],
        "Date": ["31-12-2008", "02-01-2009", "15-01-2009", "01-12-2008", "15-01-2009"],
        "Price": ["10", "1,200", "30", "5", "40"],
        "Total": [100, 200, 300, 50, 400],
    }
)


def source(frame=INVOICES):
    return {"source": frame.copy()}


# ---------- kinds ----------


@pytest.mark.parametrize(
    ("values", "kind"),
    [
        (["1,200", "30"], "number"),
        (["31-12-2008", "2009-01-02"], "date"),
        (["Delhi", "Mumbai"], "text"),
        ([None, None], "text"),
    ],
)
def test_column_kind(values, kind):
    assert column_kind(pd.Series(values)) == kind


# ---------- group and total ----------


def test_group_with_several_calculations_on_the_same_column():
    params = {
        "group_by": ["City"],
        "calculations": [
            {"column": "Price", "calc": "min"},
            {"column": "Price", "calc": "max"},
            {"column": "Total", "calc": "sum"},
            {"column": "Invoice", "calc": "count"},
            {"column": "Date", "calc": "min"},
        ],
    }
    result, _ = apply_groupby_aggregate(source(), params)
    delhi = result.set_index("City").loc["Delhi"]
    assert delhi["min of Price"] == 10  # read as numbers, not as text ("1,200" < "10")
    assert delhi["max of Price"] == 1200
    assert delhi["sum of Total"] == 300
    assert delhi["count of Invoice"] == 2
    assert delhi["min of Date"] == pd.Timestamp("2008-12-31")  # earliest, as a date
    assert "min of Price, max of Price" in describe_groupby_aggregate({"params": params})


def test_group_refuses_a_sum_of_dates_and_of_text():
    for column in ("Date", "City"):
        with pytest.raises(InvalidStepParamsError, match="can't take the sum"):
            apply_groupby_aggregate(
                source(),
                {"group_by": ["Invoice"], "calculations": [{"column": column, "calc": "sum"}]},
            )


def test_group_refuses_the_same_calculation_twice():
    with pytest.raises(InvalidStepParamsError, match="listed twice"):
        apply_groupby_aggregate(
            source(),
            {"group_by": ["City"], "calculations": [{"column": "Total", "calc": "sum"}] * 2},
        )


def test_old_group_recipe_still_gives_the_same_answer():
    result, _ = apply_groupby_aggregate(
        source(), {"group_by": ["City"], "value_columns": ["Total"], "aggregation": "sum"}
    )
    assert list(result.columns) == ["City", "sum of Total"]
    assert result.set_index("City")["sum of Total"].to_dict() == {
        "Delhi": 300,
        "Mumbai": 700,
        "Pune": 50,
    }


# ---------- pivot ----------


def test_pivot_with_two_values_and_two_calculations():
    result, _ = apply_pivot(
        source(),
        {
            "row_columns": ["Invoice"],
            "column_column": "City",
            "calculations": [
                {"column": "Total", "calc": "sum"},
                {"column": "Price", "calc": "max"},
            ],
        },
    )
    assert list(result.columns) == [
        "Invoice",
        "Delhi · sum of Total",
        "Delhi · max of Price",
        "Mumbai · sum of Total",
        "Mumbai · max of Price",
        "Pune · sum of Total",
        "Pune · max of Price",
    ]
    row = result.set_index("Invoice").loc["A2"]
    assert row["Delhi · sum of Total"] == 200 and row["Delhi · max of Price"] == 1200


def test_old_pivot_recipe_keeps_plain_column_names():
    result, _ = apply_pivot(
        source(),
        {
            "row_columns": ["Invoice"],
            "column_column": "City",
            "value_column": "Total",
            "aggregation": "sum",
        },
    )
    assert list(result.columns) == ["Invoice", "Delhi", "Mumbai", "Pune"]


def test_pivot_can_count_a_text_column():
    result, _ = apply_pivot(
        source(),
        {
            "row_columns": ["City"],
            "column_column": "Date",
            "calculations": [{"column": "Invoice", "calc": "count"}],
        },
    )
    assert result.set_index("City").loc["Mumbai", "15-01-2009"] == 2


# ---------- rank ----------


def test_rank_by_text_dates_has_no_false_warning():
    result, warnings_out = apply_rank_within_group(
        source(),
        {"order_by": "Date", "ascending": True, "method": "1, 2, 2, 4 (ties share, then skip)"},
    )
    assert warnings_out == []
    assert result["rank"].tolist() == [2, 3, 4, 1, 4]


def test_rank_refuses_text():
    with pytest.raises(InvalidStepParamsError, match="numbers and dates only"):
        apply_rank_within_group(source(), {"order_by": "City"})


# ---------- sort ----------


def test_sort_with_a_direction_per_column():
    result, _ = apply_sort_rows(
        source(),
        {
            "order": [
                {"column": "City", "direction": "asc"},
                {"column": "Date", "direction": "desc"},
            ]
        },
    )
    assert result["Invoice"].tolist() == ["A2", "A1", "A3", "A5", "A4"]


def test_sort_reads_text_dates_as_dates():
    result, _ = apply_sort_rows(source(), {"order": [{"column": "Date", "direction": "asc"}]})
    assert result["Invoice"].tolist()[:2] == ["A4", "A1"]  # 01-12-2008, 31-12-2008


def test_old_sort_recipe_still_works():
    result, _ = apply_sort_rows(source(), {"columns": ["Total"], "ascending": False})
    assert result["Total"].tolist() == [400, 300, 200, 100, 50]


# ---------- filter ----------


def test_filter_a_date_column_before_a_typed_date():
    result, _ = apply_filter_rows(
        source(),
        {"conditions": [{"column": "Date", "comparison": "is before", "value": "31-12-2008"}]},
    )
    assert result["Invoice"].tolist() == ["A4"]


def test_old_wording_less_than_works_on_dates_too():
    """The exact case that failed: 'is less than' 31-12-2008 on a date column."""
    result, _ = apply_filter_rows(
        source(), {"column": "Date", "comparison": "is less than", "value": "31-12-2008"}
    )
    assert result["Invoice"].tolist() == ["A4"]


def test_filter_dates_between_and_is_on():
    between, _ = apply_filter_rows(
        source(),
        {
            "conditions": [
                {
                    "column": "Date",
                    "comparison": "is between dates",
                    "value": "01-01-2009",
                    "value2": "2009-01-31",
                }
            ]
        },
    )
    assert between["Invoice"].tolist() == ["A2", "A3", "A5"]
    same_day, _ = apply_filter_rows(
        source(), {"conditions": [{"column": "Date", "comparison": "is on", "value": "15-01-2009"}]}
    )
    assert same_day["Invoice"].tolist() == ["A3", "A5"]


def test_filter_numbers_between():
    result, _ = apply_filter_rows(
        source(),
        {
            "conditions": [
                {"column": "Price", "comparison": "is between", "value": "10", "value2": "40"}
            ]
        },
    )
    assert result["Invoice"].tolist() == ["A1", "A3", "A5"]


def test_filter_or_across_two_columns():
    params = {
        "conditions": [
            {"column": "City", "comparison": "is", "value": "pune"},
            {"column": "Total", "comparison": "is greater than", "value": "350"},
        ],
        "match": "any one test (OR)",
    }
    result, _ = apply_filter_rows(source(), params)
    assert result["Invoice"].tolist() == ["A4", "A5"]
    assert " or " in describe_filter_rows({"params": params})


def test_filter_and_is_the_default():
    result, _ = apply_filter_rows(
        source(),
        {
            "conditions": [
                {"column": "City", "comparison": "is", "value": "Mumbai"},
                {"column": "Total", "comparison": "is greater than", "value": "350"},
            ]
        },
    )
    assert result["Invoice"].tolist() == ["A5"]


def test_filter_a_bad_date_says_how_to_type_it():
    with pytest.raises(InvalidStepParamsError, match="dd-mm-yyyy"):
        apply_filter_rows(
            source(),
            {"conditions": [{"column": "Date", "comparison": "is before", "value": "soon"}]},
        )


# ---------- old steps open in the edit form as rows ----------


def test_upgrade_rows_for_old_steps():
    assert upgrade_rows("groupby_aggregate", {"value_columns": ["A", "B"], "aggregation": "max"})[
        "calculations"
    ] == [{"column": "A", "calc": "max"}, {"column": "B", "calc": "max"}]
    assert upgrade_rows("sort_rows", {"columns": ["A"], "ascending": False})["order"] == [
        {"column": "A", "direction": "desc"}
    ]
    assert (
        upgrade_rows("filter_rows", {"column": "A", "comparison": "is", "value": "x"})[
            "conditions"
        ][0]["value"]
        == "x"
    )


# ---------- through the pages ----------


@pytest.mark.django_db
def test_pages_group_with_rows_then_filter_with_or(loaded):
    response = loaded.post(
        "/transform/step/save/",
        {
            "operation": "groupby_aggregate",
            "in_source": "sales",
            "p_group_by": ["Region"],
            "p_calculations__column": ["Sales", "Sales", "Date", ""],
            "p_calculations__calc": ["min", "max", "max", ""],
            "output_mode": "new",
            "output_name": "by region",
        },
    )
    assert response.status_code == 204, response.content.decode()
    frame = store_of(loaded).result["by region"].frame
    assert list(frame.columns) == ["Region", "min of Sales", "max of Sales", "max of Date"]

    response = loaded.post(
        "/transform/step/save/",
        {
            "operation": "filter_rows",
            "in_source": "sales",
            "p_conditions__column": ["Region", "Date"],
            "p_conditions__comparison": ["is", "is on or after"],
            "p_conditions__value": ["East", "01-06-2026"],
            "p_conditions__value2": ["", ""],
            "p_match": "any one test (OR)",
            "output_mode": "in_place",
        },
    )
    assert response.status_code == 204, response.content.decode()
    assert store_of(loaded).result["sales"].frame["Invoice"].tolist() == ["INV-4", "INV-5"]


@pytest.mark.django_db
def test_form_lists_column_kinds_and_rank_hides_text(loaded):
    page = loaded.get(
        "/transform/step/form/?operation=groupby_aggregate&table=sales"
    ).content.decode()
    setup = json.loads(
        page.split('id="rows-p_calculations" type="application/json">')[1].split("</script>")[0]
    )
    assert setup["kinds"]["Sales"] == "number" and setup["kinds"]["Date"] == "date"
    assert setup["kinds"]["Region"] == "text"
    assert [option[0] for option in setup["options"]["text"]] == [
        "count",
        "count_distinct",
        "first",
        "last",
    ]

    rank = loaded.get(
        "/transform/step/form/?operation=rank_within_group&table=sales"
    ).content.decode()
    assert '<option value="Sales"' in rank and '<option value="Region"' not in rank


# ---------- review fixes ----------


def test_pivot_of_an_empty_table_is_empty_not_an_error():
    empty = INVOICES.iloc[0:0]
    result, _ = apply_pivot(
        source(empty),
        {
            "row_columns": ["Invoice"],
            "column_column": "City",
            "calculations": [{"column": "Total", "calc": "sum"}],
        },
    )
    assert result.empty and list(result.columns) == ["Invoice"]


def test_date_tests_use_whole_days_when_times_are_present():
    frame = pd.DataFrame(
        {"When": pd.to_datetime(["2008-12-31 10:00", "2008-12-30 00:00", "2009-01-01 00:00"])}
    )
    on_or_before, _ = apply_filter_rows(
        source(frame),
        {
            "conditions": [
                {"column": "When", "comparison": "is on or before", "value": "31-12-2008"}
            ]
        },
    )
    assert len(on_or_before) == 2
    after, _ = apply_filter_rows(
        source(frame),
        {"conditions": [{"column": "When", "comparison": "is after", "value": "31-12-2008"}]},
    )
    assert len(after) == 1


def test_not_equal_to_a_number_leaves_out_blanks():
    frame = pd.DataFrame({"Amount": [1.0, None, 5.0]})
    result, _ = apply_filter_rows(
        source(frame),
        {"conditions": [{"column": "Amount", "comparison": "is not equal to", "value": "5"}]},
    )
    assert result["Amount"].tolist() == [1.0]


def test_a_typed_number_still_compares_a_date_like_column_as_numbers():
    """Old if/else and filter steps typed numbers like 20240101 against such columns."""
    frame = pd.DataFrame({"Code": ["2024-01-05", "2023-12-31"]})
    result, _ = apply_filter_rows(
        source(frame), {"column": "Code", "comparison": "is greater than", "value": "20240101"}
    )
    assert result.empty  # read as numbers: neither value is a number, as before


def test_rank_reads_a_mostly_numeric_column_as_numbers_with_a_warning():
    frame = pd.DataFrame({"Score": [str(number) for number in range(600)] + ["n/a"]})
    result, warnings_out = apply_rank_within_group(source(frame), {"order_by": "Score"})
    assert result["rank"].iloc[599] == 1 and pd.isna(result["rank"].iloc[600])
    assert "couldn't be read as a number" in warnings_out[0]


# ---------- group-by order and the "grouped and calculated" message ----------


@pytest.mark.django_db
def test_group_by_keeps_the_order_the_columns_were_ticked(loaded):
    """Region is ticked first although Customer ID comes first in the table."""
    response = loaded.post(
        "/transform/step/save/",
        {
            "operation": "groupby_aggregate",
            "in_source": "sales",
            "p_group_by": ["Region", "Customer ID"],
            "p_calculations__column": ["Sales"],
            "p_calculations__calc": ["sum"],
            "output_mode": "new",
            "output_name": "by region",
        },
    )
    assert response.status_code == 204, response.content.decode()
    frame = store_of(loaded).result["by region"].frame
    assert list(frame.columns)[:2] == ["Region", "Customer ID"]
    assert frame["Region"].tolist() == sorted(frame["Region"].tolist())

    page = loaded.get(
        "/transform/step/form/?operation=groupby_aggregate&table=sales"
    ).content.decode()
    assert 'id="picked-p_group_by"' in page


@pytest.mark.django_db
def test_edit_form_shows_group_by_in_saved_order(loaded):
    loaded.post(
        "/transform/step/save/",
        {
            "operation": "groupby_aggregate",
            "in_source": "sales",
            "p_group_by": ["Region", "Customer ID"],
            "p_calculations__column": ["Sales"],
            "p_calculations__calc": ["sum"],
            "output_mode": "new",
            "output_name": "by region",
        },
    )
    page = loaded.get("/transform/step/form/?operation=groupby_aggregate&edit=1").content.decode()
    saved = json.loads(
        page.split('id="picked-p_group_by" type="application/json">')[1].split("</script>")[0]
    )
    assert saved == ["Region", "Customer ID"]


def test_grouped_and_calculated_message_says_what_to_do_instead():
    params = {"group_by": ["City"], "calculations": [{"column": "City", "calc": "count"}]}
    with pytest.raises(InvalidStepParamsError, match="Also add a row count") as caught:
        validate_groupby_aggregate({}, params)
    assert "remove it from Group by" in str(caught.value)
