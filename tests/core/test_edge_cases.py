"""Edge cases: odd files, odd formulas and the limits, each checked on its own."""

import datetime
import re

import duckdb
import pandas as pd
import pytest

from findata.core.formula import Fields, FormulaError, compile_formula
from findata.core.frames import add_formula_column, dataset_frame
from findata.core.loading import UploadRejected, load_file
from findata.core.store import DataStore
from tests.core.conftest import core_settings, csv_bytes, excel_bytes


def kinds(dataset) -> dict:
    return {column.name: column.kind for column in dataset.columns}


def rows(workspace, dataset):
    return workspace.connection.execute(f"SELECT * FROM {dataset.table_name}").fetchall()


@pytest.fixture
def sales():
    return pd.DataFrame(
        {
            "Name": ["O'Brien", "Asha", "Ravi"],
            "Sales": [100.0, 250.5, 80.0],
            "Qty": [1, 2, 3],
        }
    )


# ---------- A. CSV / Excel files ----------


def test_semicolon_csv_is_split_into_columns(workspace):
    data = csv_bytes("Name;Qty", "Pen;2", "Ink;5", "Pad;7")
    [dataset] = load_file(workspace, "semi.csv", data)
    assert kinds(dataset) == {"Name": "text", "Qty": "integer"}
    assert rows(workspace, dataset)[0] == ("Pen", 2)


def test_comma_and_line_break_inside_quotes_stay_in_one_cell(workspace):
    data = csv_bytes("City,Note,Qty", '"Pune, MH","line one', 'line two",5', "Delhi,ok,6")
    [dataset] = load_file(workspace, "q.csv", data)
    assert rows(workspace, dataset) == [("Pune, MH", "line one\nline two", 5), ("Delhi", "ok", 6)]


def test_short_row_gets_blanks(workspace):
    [dataset] = load_file(workspace, "s.csv", csv_bytes("A,B,C", "1,2,3", "4,5"))
    assert rows(workspace, dataset) == [(1, 2, 3), (4, 5, None)]


def test_long_row_is_refused_with_its_column(workspace):
    with pytest.raises(UploadRejected, match="Column 3 has data but no name"):
        load_file(workspace, "l.csv", csv_bytes("A,B", "1,2", "3,4,5"))
    assert workspace.datasets == {}


def test_bom_and_hindi_names_are_clean(workspace):
    data = b"\xef\xbb\xbf" + csv_bytes("Account Code,Naam,शहर", "A1,Asha,पुणे")
    [dataset] = load_file(workspace, "bom.csv", data)
    assert [column.name for column in dataset.columns] == ["Account Code", "Naam", "शहर"]
    assert rows(workspace, dataset) == [("A1", "Asha", "पुणे")]


def test_signs_and_indian_commas_are_numbers(workspace):
    data = csv_bytes("Amount", "-5", "+3.5", '"1,00,000"', '"-2,500.75"')
    [dataset] = load_file(workspace, "n.csv", data)
    assert kinds(dataset) == {"Amount": "number"}
    assert [row[0] for row in rows(workspace, dataset)] == [-5, 3.5, 100000, -2500.75]


def test_impossible_dates_are_not_dates_and_leap_day_is(workspace):
    data = csv_bytes(
        "Leap,NotLeap,Feb31",
        "29-02-2024,29-02-2025,31-02-2026",
        "01-03-2024,01-03-2025,01-03-2026",
    )
    [dataset] = load_file(workspace, "d.csv", data)
    found = kinds(dataset)
    assert found["Leap"] == "date"
    assert found["NotLeap"] == "text"
    assert found["Feb31"] == "text"
    first = rows(workspace, dataset)[0]
    assert first == (datetime.date(2024, 2, 29), "29-02-2025", "31-02-2026")


def test_odd_column_names_are_quoted_safely(workspace):
    data = csv_bytes('"My ""Big"" Col",select,"drop table x;",Qty', "a,b,c,1")
    [dataset] = load_file(workspace, "odd.csv", data)
    names = [column.name for column in dataset.columns]
    assert names == ['My "Big" Col', "select", "drop table x;", "Qty"]
    frame = dataset_frame(workspace, dataset)
    assert frame.iloc[0].tolist() == ["a", "b", "c", 1]


def test_repeated_name_hidden_by_spaces_and_capitals(workspace):
    with pytest.raises(UploadRejected, match="used twice"):
        load_file(workspace, "r.csv", csv_bytes("Qty , qty ", "1,2"))


@core_settings(MAX_ROWS=3)
@pytest.mark.parametrize("file_name", ["exact.csv", "exact.xlsx"])
def test_row_limit_exactly_reached_still_loads(workspace, file_name):
    lines = [["N"], [1], [2], [3]]
    data = (
        csv_bytes(*(str(line[0]) for line in lines))
        if file_name.endswith(".csv")
        else excel_bytes({"S": lines})
    )
    [dataset] = load_file(workspace, file_name, data)
    assert dataset.row_count == 3


def test_capital_letter_extension(workspace):
    [dataset] = load_file(workspace, "DATA.CSV", csv_bytes("A", "1"))
    assert dataset.name == "DATA"


def test_yes_no_words_in_any_case(workspace):
    [dataset] = load_file(workspace, "b.csv", csv_bytes("Active", "Yes", "NO", "true", "False"))
    assert kinds(dataset) == {"Active": "boolean"}
    assert [row[0] for row in rows(workspace, dataset)] == [True, False, True, False]


def test_excel_text_code_keeps_leading_zero(workspace):
    data = excel_bytes({"S": [["Bin"], ["007"], ["120"]]})
    [dataset] = load_file(workspace, "z.xlsx", data)
    assert rows(workspace, dataset)[0][0] == "007"


# ---------- money and Excel values (from the FinData list) ----------


def test_money_text_is_passed_on_as_typed(workspace):
    data = csv_bytes("Amount", '"(1,500.00)"', '"₹1,500"', "100.555", "-250")
    [dataset] = load_file(workspace, "m.csv", data, keep_text=True)
    values = [row[0] for row in rows(workspace, dataset)]
    assert values == ["(1,500.00)", "₹1,500", "100.555", "-250"]
    [guessed] = load_file(workspace, "m.csv", data)
    assert kinds(guessed) == {"Amount": "text"}  # not a wrong number


def test_excel_decimals_have_no_float_noise(workspace):
    data = excel_bytes({"S": [["Amount"], [1500.1], [0.3], [1500.0]]})
    [dataset] = load_file(workspace, "f.xlsx", data, keep_text=True)
    assert [row[0] for row in rows(workspace, dataset)] == ["1500.1", "0.3", "1500"]


def test_excel_date_cells(workspace):
    data = excel_bytes(
        {"S": [["Day"], [datetime.datetime(2026, 4, 1, 0, 0)], [datetime.date(2026, 4, 2)]]}
    )
    [dataset] = load_file(workspace, "d.xlsx", data)
    assert kinds(dataset) == {"Day": "date"}
    assert rows(workspace, dataset)[0][0] == datetime.date(2026, 4, 1)
    [as_text] = load_file(workspace, "d.xlsx", data, keep_text=True)
    assert rows(workspace, as_text)[0][0] == "2026-04-01"


def test_excel_empty_rows_in_middle_and_end_are_skipped(workspace):
    blank = ["  ", ""]
    data = excel_bytes(
        {"S": [["Code", "Name"], ["01", "Cash"], blank, ["02", "Bank"], *[blank] * 5]}
    )
    [dataset] = load_file(workspace, "e.xlsx", data, keep_text=True)
    assert rows(workspace, dataset) == [("01", "Cash", 2), ("02", "Bank", 4)]


# ---------- B. JSON ----------


def test_empty_json_list_is_refused(workspace):
    with pytest.raises(UploadRejected, match="no rows"):
        load_file(workspace, "e.json", b"[]")
    assert workspace.datasets == {}


def test_json_records_with_different_keys(workspace):
    [dataset] = load_file(workspace, "k.json", b'[{"a": 1}, {"b": 2}]')
    assert [column.name for column in dataset.columns] == ["a", "b"]
    assert rows(workspace, dataset) == [(1, None), (None, 2)]


def test_json_nulls_and_true_false(workspace):
    data = b'[{"x": null, "ok": true}, {"x": "a", "ok": false}]'
    [dataset] = load_file(workspace, "n.json", data)
    assert kinds(dataset)["ok"] == "boolean"
    assert rows(workspace, dataset) == [(None, True), ("a", False)]


# ---------- C. Formulas ----------


def test_quotes_in_text_are_only_text(sales):
    formula = 'IF([Name] = "O\'Brien", "x\'); DROP TABLE src; --", "no")'
    out = add_formula_column(sales, "R", formula)
    assert out["R"].tolist() == ["x'); DROP TABLE src; --", "no", "no"]


def test_field_name_with_closing_bracket():
    frame = pd.DataFrame({"Price]USD": [2, 3]})
    out = add_formula_column(frame, "Double", "[Price]]USD] * 2")
    assert out["Double"].tolist() == [4, 6]


def test_fields_that_use_each_other_are_refused():
    fields = Fields({"Qty": "integer"}, {"A": "[B] + 1", "B": "[A] + 1"})
    with pytest.raises(FormulaError, match="uses itself"):
        compile_formula("[A]", fields)


def test_very_deep_brackets_give_a_message():
    fields = Fields({"Qty": "integer"}, {})
    with pytest.raises(FormulaError):
        compile_formula("(" * 100 + "1" + ")" * 100, fields)


def test_lowercase_words_and_fields_work(sales):
    out = add_formula_column(sales, "Size", 'if([sales] > 90, "Big", "Small")')
    assert out["Size"].tolist() == ["Big", "Big", "Small"]


@pytest.mark.parametrize(
    ("formula", "message"),
    [
        ("   ", "Type a formula"),
        ("ROUND([Sales], 10)", "0 to 9"),
        ('IF([Qty] > 1, 1, "a")', "mix a number and text"),
        ("SUMM([Sales])", "Did you mean SUM"),
    ],
)
def test_formula_mistakes_named(sales, formula, message):
    with pytest.raises(FormulaError, match=re.escape(message)):
        add_formula_column(sales, "X", formula)


def test_sum_inside_sum_is_refused():
    fields = Fields({"Sales": "number"}, {})
    with pytest.raises(FormulaError, match="inside another"):
        compile_formula("SUM(SUM([Sales]))", fields)


# ---------- D. Privacy between users ----------


def test_one_users_data_is_not_seen_by_another():
    first, second = DataStore(), DataStore()
    try:
        [dataset] = load_file(first, "sales.csv", csv_bytes("A", "1"))
        with pytest.raises(duckdb.CatalogException):
            second.connection.execute(f"SELECT * FROM {dataset.table_name}")
        assert second.datasets == {}
    finally:
        first.close()
        second.close()
