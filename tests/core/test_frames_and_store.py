import datetime

import pandas as pd
import pytest

from findata.core.formula import FormulaError
from findata.core.frames import add_formula_column, dataset_frame, formula_examples
from findata.core.loading import load_file
from findata.core.store import DataStore, StoreRegistry
from tests.core.conftest import csv_bytes


@pytest.fixture
def sales():
    return pd.DataFrame(
        {
            "Region": ["North", "South", "North"],
            "Sales": [100.0, 250.5, 80.0],
            "Cost": [60, 200, 90],
            "Date": pd.to_datetime(["2026-04-01", "2026-05-15", "2027-01-10"]),
        }
    )


def test_dataset_becomes_a_dataframe(workspace):
    [dataset] = load_file(workspace, "s.csv", csv_bytes("Item,Qty", "Pen,2", "Ink,5"))
    frame = dataset_frame(workspace, dataset)
    assert list(frame.columns) == ["Item", "Qty"]
    assert frame["Qty"].tolist() == [2, 5]


def test_formula_adds_a_real_column(sales):
    out = add_formula_column(sales, "Profit", "[Sales] - [Cost]")
    assert out["Profit"].tolist() == [40.0, 50.5, -10.0]
    assert "Profit" not in sales.columns  # the original is not changed


def test_formula_with_if_text_and_dates(sales):
    out = add_formula_column(sales, "Size", 'IF([Sales] > 90, "Big", "Small")')
    assert out["Size"].tolist() == ["Big", "Big", "Small"]
    out = add_formula_column(sales, "Year", "YEAR([Date])")
    assert out["Year"].tolist() == [2026, 2026, 2027]


def test_divide_by_zero_gives_blank():
    frame = pd.DataFrame({"A": [10, 5], "B": [2, 0]})
    out = add_formula_column(frame, "R", "[A] / [B]")
    assert out["R"].iloc[0] == 5
    assert pd.isna(out["R"].iloc[1])


@pytest.mark.parametrize(
    ("formula", "message"),
    [
        ("[Salse] * 2", "Did you mean “\\[Sales\\]”"),
        ("SUM([Sales])", "row by row"),
        ("[Sales] +", "."),
    ],
)
def test_bad_formulas_are_refused(sales, formula, message):
    with pytest.raises(FormulaError, match=message):
        add_formula_column(sales, "X", formula)


def test_examples_for_the_live_check(sales):
    kind, examples = formula_examples(sales, "[Sales] * 2")
    assert kind == "a number"
    assert examples[:1] and set(examples) <= {"200", "501", "160"}


def test_registry_keeps_one_store_per_session():
    registry = StoreRegistry(DataStore, "test_key")

    class Request:
        def __init__(self):
            self.session = {}

    request = Request()
    store, expired = registry.for_request(request, create=True)
    assert store is not None and not expired
    again, _ = registry.for_request(request)
    assert again is store
    assert registry.clear(request)
    gone, _ = registry.for_request(request)
    assert gone is None


def test_remove_dataset_drops_its_table(workspace):
    [dataset] = load_file(workspace, "s.csv", csv_bytes("A", "1"))
    assert workspace.remove_dataset(dataset.dataset_id) == ["s"]
    assert workspace.datasets == {}


def test_dates_survive_the_round_trip(workspace):
    [dataset] = load_file(workspace, "d.csv", csv_bytes("Day", "03-04-2026"))
    frame = dataset_frame(workspace, dataset)
    assert frame["Day"].iloc[0].date() == datetime.date(2026, 4, 3)
