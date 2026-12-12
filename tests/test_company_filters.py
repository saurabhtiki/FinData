"""Phase 30 step 1: "＋ Filter rows" on Transform's 🏢 Company data. The filters run as a
WHERE in PostgreSQL, the row limit counts only the filtered rows, and a recipe keeps them."""

import html
import json

import pytest
from django.conf import settings
from django.db import connection
from django.test import RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext

from findata import ask
from findata.core.loading import UploadRejected
from findata.transform import company_data
from findata.transform.inputs import InputFailed, read_inputs
from tests.transform.conftest import store_of

from .conftest import col, define, sql
from .test_company_data import company_data_on, double_step, tables  # noqa: F401

pytestmark = pytest.mark.django_db


@pytest.fixture
def acme_sales(db):
    dataset = define(
        "acme",
        {
            "name": "Sales",
            "kind": "transaction",
            "description": "",
            "columns": [
                col("Bill", is_key=True),
                col("Region"),
                col("Amount", "decimal"),
                col("Sold on", "date"),
                col("Paid", "boolean"),
                col("Logged at", "datetime"),
            ],
        },
    )
    sql(
        "INSERT INTO co_acme.sales (bill, region, amount, sold_on, paid, logged_at) VALUES "
        "('S1','North',100,'2026-04-01',true,'2026-04-01 10:00+05:30'),"
        "('S2','West',200,'2026-05-15',false,'2026-05-15 12:30+05:30'),"
        "('S3','South',300,'2027-01-10',null,null),"
        "('S4',null,50,null,true,null),"
        "('S5','',75,'2026-12-01',false,null)"
    )
    return dataset


def line(number, column, op, *values, low="", high=""):
    """The boxes of one filter line under Sales."""
    prefix = f"filter:Sales:{number}:"
    data = {f"{prefix}column": column, f"{prefix}op": op}
    if op == "range":
        data.update({f"{prefix}from": low, f"{prefix}to": high})
    elif values:
        data[f"{prefix}value"] = list(values)
    return data


def load_filtered(client, *lines, name="Sales", **extra):
    data = {"datasets": [name], **extra}
    for item in lines:
        data.update(item)
    return client.post("/transform/source/company/load/", data)


def bills(client, table="Sales") -> list[str]:
    return sorted(tables(client)[table]["Bill"])


# ---------- each condition ----------


@pytest.mark.parametrize(
    ("filter_line", "expected"),
    [
        (line(0, "Region", "in", "North", "West"), ["S1", "S2"]),
        (line(0, "Region", "in", "North\nWest"), ["S1", "S2"]),  # one per line works too
        (line(0, "Region", "not_in", "South"), ["S1", "S2", "S4", "S5"]),  # blanks stay
        (line(0, "Region", "in", "North", "(empty)"), ["S1", "S4", "S5"]),
        (line(0, "Region", "not_in", "(empty)"), ["S1", "S2", "S3"]),
        (line(0, "Amount", "in", "100", "300.00"), ["S1", "S3"]),
        (line(0, "Amount", "range", low="100", high="200"), ["S1", "S2"]),
        (line(0, "Amount", "range", low="75"), ["S1", "S2", "S3", "S5"]),
        (line(0, "Sold on", "range", low="01-04-2026", high="31-12-2026"), ["S1", "S2", "S5"]),
        (line(0, "Sold on", "range", high="2026-04-01"), ["S1"]),
        (line(0, "Logged at", "range", low="15-05-2026", high="15-05-2026"), ["S2"]),
        (line(0, "Region", "contains", "ORT"), ["S1"]),  # capitals ignored
        (line(0, "Region", "contains", "%"), []),  # % is a letter here, not "anything"
        (line(0, "Region", "empty"), ["S4", "S5"]),
        (line(0, "Region", "not_empty"), ["S1", "S2", "S3"]),
        (line(0, "Paid", "in", "Yes"), ["S1", "S4"]),
        (line(0, "Bill", "in", "x' OR 1=1 --"), []),  # just a value, never SQL
    ],
)
def test_each_condition_keeps_the_right_rows(acme, acme_sales, filter_line, expected):
    response = load_filtered(acme, filter_line)
    assert response.status_code == 204, response.content
    assert bills(acme) == expected


def test_all_lines_must_match(acme, acme_sales):
    load_filtered(
        acme,
        line(0, "Region", "in", "North", "West", "South"),
        line(1, "Amount", "range", low="150"),
    )
    assert bills(acme) == ["S2", "S3"]


def test_a_line_with_no_column_is_left_out(acme, acme_sales):
    load_filtered(acme, {"filter:Sales:0:column": "", "filter:Sales:0:op": ""})
    assert len(bills(acme)) == 5
    assert "filters" not in store_of(acme).uploads["Sales"].input_source


def test_the_filter_runs_in_postgres(acme, acme_sales):
    with CaptureQueriesContext(connection) as queries:
        load_filtered(acme, line(0, "Region", "in", "North"))
    reads = [q["sql"] for q in queries if 'FROM "co_acme"."sales"' in q["sql"]]
    assert len(reads) == 2  # the count, then the rows: both filtered by PostgreSQL
    assert all('WHERE ("region" = ANY(' in text for text in reads)


# ---------- refused with a plain message ----------


@pytest.mark.parametrize(
    ("lines", "refusal"),
    [
        ([line(0, "Amount", "in", "abc")], "Amount: “abc” isn't a number"),
        ([line(0, "Sold on", "range", low="32-13-2026")], "Sold on: “32-13-2026” "),
        ([line(0, "Amount", "contains", "1")], "can't be filtered with “contains”"),
        ([line(0, "Gone", "in", "x")], "the filter on Gone can't run, that column is gone"),
        ([line(0, "Region", "in")], "type a value for Region is one of"),
        ([line(0, "Amount", "range")], "type a From or a To for Amount"),
        ([line(0, "Region", "between", "x")], "pick a condition for the filter on Region"),
        ([line(n, "Region", "not_empty") for n in range(6)], "at most 5 filters"),
    ],
)
def test_bad_filters_are_refused(acme, acme_sales, lines, refusal):
    response = load_filtered(acme, *lines)
    assert refusal in html.unescape(response.content.decode())
    assert tables(acme) == {}


# ---------- the row limit counts the filtered rows ----------


def test_a_dataset_too_big_loads_once_filtered(acme, acme_sales):
    limited = {**settings.TRANSFORM_DATA, "DB_MAX_ROWS": 2}
    with override_settings(TRANSFORM_DATA=limited):
        whole = load_filtered(acme)
        assert "Use ＋ Filter rows" in whole.content.decode()
        still = load_filtered(acme, line(0, "Region", "not_in", "South"))
        assert "has 4 rows with these filters, more than the 2" in still.content.decode()
        assert "Add a filter" in still.content.decode()
        assert tables(acme) == {}
        load_filtered(acme, line(0, "Region", "in", "North", "West"))
    assert bills(acme) == ["S1", "S2"]


def test_filters_work_with_dates_to_bring(acme):
    define(
        "acme",
        {
            "name": "Stock",
            "kind": "snapshot",
            "description": "",
            "columns": [col("Item", is_key=True), col("Store"), col("Qty", "integer")],
        },
    )
    sql(
        "INSERT INTO co_acme.stock (_as_of_date, item, store, qty) VALUES "
        "('2026-10-31','A','Pune',1), ('2026-10-31','B','Delhi',2),"
        "('2026-11-30','A','Pune',3), ('2026-11-30','B','Delhi',4)"
    )
    acme.post(
        "/transform/source/company/load/",
        {
            "datasets": ["Stock"],
            "dates:Stock": "latest",
            "filter:Stock:0:column": "Store",
            "filter:Stock:0:op": "in",
            "filter:Stock:0:value": "Pune",
        },
    )
    assert list(tables(acme)["Stock"]["Qty"]) == [3]
    held = store_of(acme).uploads["Stock"]
    assert held.source_label == "company: Stock (latest date only, 1 filter)"


# ---------- kept, shown and read again ----------


def test_the_filters_are_kept_and_shown(acme, acme_sales):
    load_filtered(
        acme, line(0, "Region", "in", "North", "West"), line(1, "Amount", "range", low="100")
    )
    held = store_of(acme).uploads["Sales"]
    assert held.input_source["filters"] == [
        {"column": "Region", "op": "in", "values": ["North", "West"]},
        {"column": "Amount", "op": "range", "values": ["100", ""]},
    ]
    assert held.source_label == "company: Sales (2 filters)"
    page = acme.get("/transform/").content.decode()
    assert "Only Region is one of North, West; Amount from 100" in page


def test_a_recipe_brings_new_matching_rows_only(acme, acme_sales):
    load_filtered(acme, line(0, "Region", "in", "North"))
    store_of(acme).add_step(double_step("Sales"))
    recipe = json.loads(acme.post("/transform/recipe/save/", {"name": "North"}).content)
    assert recipe["tables"][0]["source"]["filters"][0]["values"] == ["North"]
    sql(
        "INSERT INTO co_acme.sales (bill, region, amount) VALUES ('S6','North',1), ('S7','South',2)"
    )
    request = RequestFactory().get("/")
    request.session = acme.session
    result = read_inputs(None, recipe, {}, request)
    assert sorted(result.tables["Sales"]["Bill"]) == ["S1", "S6"]


def test_a_recipe_whose_filter_column_is_gone_stops(acme, acme_sales):
    load_filtered(acme, line(0, "Region", "in", "North"))
    store_of(acme).add_step(double_step("Sales"))
    recipe = json.loads(acme.post("/transform/recipe/save/", {"name": "North"}).content)
    recipe["tables"][0]["source"]["filters"][0]["column"] = "Zone"  # renamed since
    request = RequestFactory().get("/")
    request.session = acme.session
    with pytest.raises((InputFailed, UploadRejected), match="the filter on Zone can't run"):
        read_inputs(None, recipe, {}, request)


def test_the_list_offers_filters_but_not_when_standing_in(acme, acme_sales):
    page = acme.get("/transform/source/company/").content.decode()
    assert "＋ Filter rows" in page and "company-filter-ops" in page
    assert '"name": "Region", "kind": "text"' in page
    picking = acme.get("/transform/source/company/?as_name=Sales").content.decode()
    assert "＋ Filter rows" not in picking


def test_standing_in_for_a_recipe_table_ignores_filters(acme, acme_sales):
    load_filtered(acme, line(0, "Region", "in", "North"), as_name="Sales")
    assert len(bills(acme)) == 5


def test_the_ai_is_told_the_table_is_filtered(acme, acme_sales):
    load_filtered(acme, line(0, "Region", "in", "North", "West"))
    described = ask.describe(store_of(acme))
    assert "(Holds only the rows where Region is one of North, West.)" in described


def test_filter_words():
    words = company_data.filter_words
    assert words({"column": "Date", "op": "range", "values": ["", "31-03-2027"]}) == (
        "Date to 31-03-2027"
    )
    assert words({"column": "Customer", "op": "contains", "values": ["Tata"]}) == (
        "Customer contains “Tata”"
    )
    assert words({"column": "Note", "op": "empty", "values": []}) == "Note is empty"
