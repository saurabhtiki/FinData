"""Phase 30 step 2: relative dates ("in the last 12 months", "this financial year"), the
"is one of" list of a column's values with their rows, and the live "≈ N rows will load"."""

import html
import json
from datetime import date

import pytest
from django.conf import settings
from django.test import RequestFactory, override_settings
from django.utils import timezone

from findata.core.loading import UploadRejected
from findata.transform import company_data
from findata.transform.inputs import read_inputs
from tests.transform.conftest import store_of

from . import test_company_filters as step_one
from .conftest import sql
from .test_company_data import company_data_on, double_step, tables  # noqa: F401
from .test_company_filters import bills, line, load_filtered
from .test_company_tabs import pick

pytestmark = pytest.mark.django_db

acme_sales = step_one.acme_sales  # the Sales dataset with rows S1 – S5

VALUES_URL = "/transform/source/company/values/"
COUNT_URL = "/transform/source/company/count/?dataset=Sales"


@pytest.fixture
def today(monkeypatch):
    """Set the site's today: today(date(2026, 12, 12))."""

    def set_today(day: date):
        monkeypatch.setattr(timezone, "localdate", lambda *args, **kwargs: day)

    set_today(date(2026, 12, 12))
    return set_today


def last(number, column, amount, unit):
    prefix = f"filter:Sales:{number}:"
    return {
        f"{prefix}column": column,
        f"{prefix}op": "last",
        f"{prefix}number": str(amount),
        f"{prefix}unit": unit,
    }


# ---------- relative dates ----------


@pytest.mark.parametrize(
    ("item", "span"),
    [
        ({"op": "last", "values": ["7", "days"]}, (date(2026, 12, 6), date(2026, 12, 12))),
        ({"op": "last", "values": ["12", "months"]}, (date(2025, 12, 13), date(2026, 12, 12))),
        ({"op": "last", "values": ["1", "years"]}, (date(2025, 12, 13), date(2026, 12, 12))),
        ({"op": "this_fy"}, (date(2026, 4, 1), date(2027, 3, 31))),
    ],
)
def test_date_span_from_today(item, span):
    assert company_data.date_span("Sales", item, date(2026, 12, 12)) == span


def test_date_span_edges():
    span = company_data.date_span
    # a shorter month: 31-03 one month back is 28-02 (+1 day = 01-03)
    assert span("S", {"op": "last", "values": ["1", "months"]}, date(2027, 3, 31))[0] == (
        date(2027, 3, 1)
    )
    # January to March still belongs to the year that started last April
    assert span("S", {"op": "this_fy"}, date(2027, 2, 1)) == (date(2026, 4, 1), date(2027, 3, 31))
    with pytest.raises(UploadRejected, match="1 to 999"):
        span("S", {"column": "Sold on", "op": "last", "values": ["0", "days"]}, date(2026, 1, 1))


@pytest.mark.parametrize(
    ("filter_line", "expected"),
    [
        (last(0, "Sold on", 12, "months"), ["S1", "S2", "S5"]),
        (last(0, "Sold on", 30, "days"), ["S5"]),
        (last(0, "Logged at", 1, "years"), ["S1", "S2"]),
        (line(0, "Sold on", "this_fy"), ["S1", "S2", "S3", "S5"]),
    ],
)
def test_relative_dates_keep_the_right_rows(acme, acme_sales, today, filter_line, expected):
    response = load_filtered(acme, filter_line)
    assert response.status_code == 204, response.content
    assert bills(acme) == expected


@pytest.mark.parametrize(
    ("amount", "unit"), [("0", "days"), ("1000", "days"), ("abc", "months"), ("3", "weeks")]
)
def test_a_bad_relative_date_is_refused(acme, acme_sales, today, amount, unit):
    response = load_filtered(acme, last(0, "Sold on", amount, unit))
    assert "type how many days, months or years for Sold on" in html.unescape(
        response.content.decode()
    )
    assert tables(acme) == {}


def test_relative_dates_only_on_date_columns(acme, acme_sales, today):
    response = load_filtered(acme, last(0, "Amount", 3, "days"))
    assert "can't be filtered with “in the last”" in html.unescape(response.content.decode())


def test_a_relative_date_moves_on_with_today(acme, acme_sales, today):
    load_filtered(acme, last(0, "Sold on", 30, "days"))
    assert bills(acme) == ["S5"]
    held = store_of(acme).uploads["Sales"]
    assert held.input_source["filters"] == [
        {"column": "Sold on", "op": "last", "values": ["30", "days"]}
    ]
    store_of(acme).add_step(double_step("Sales"))
    recipe = json.loads(acme.post("/transform/recipe/save/", {"name": "Recent"}).content)
    today(date(2027, 1, 15))  # a month later: the last 30 days are 17-12-2026 – 15-01-2027
    request = RequestFactory().get("/")
    request.session = acme.session
    assert list(read_inputs(None, recipe, {}, request).tables["Sales"]["Bill"]) == ["S3"]


def test_relative_dates_in_words():
    words = company_data.filter_words
    assert words({"column": "Sold on", "op": "last", "values": ["12", "months"]}) == (
        "Sold on in the last 12 months"
    )
    assert words({"column": "Sold on", "op": "this_fy", "values": []}) == (
        "Sold on this financial year"
    )


# ---------- the "is one of" list ----------


def values_of(client, column, search=""):
    return client.get(VALUES_URL, {"dataset": "Sales", "column": column, "q": search}).json()


def test_the_list_shows_values_with_rows_most_first(acme, acme_sales):
    assert values_of(acme, "Region")["values"] == [
        {"value": "(empty)", "rows": 2},  # NULL and "" both
        {"value": "North", "rows": 1},
        {"value": "South", "rows": 1},
        {"value": "West", "rows": 1},
    ]
    assert values_of(acme, "Paid")["values"] == [
        {"value": "No", "rows": 2},
        {"value": "Yes", "rows": 2},
        {"value": "(empty)", "rows": 1},
    ]


def test_the_list_searches_any_case(acme, acme_sales):
    assert values_of(acme, "Region", "OR")["values"] == [{"value": "North", "rows": 1}]
    assert values_of(acme, "Region", "%")["values"] == []


def test_a_value_from_the_list_loads(acme, acme_sales):
    picked = [item["value"] for item in values_of(acme, "Amount")["values"]][:2]
    load_filtered(acme, line(0, "Amount", "in", *picked))
    assert len(bills(acme)) == 2


def test_the_list_shows_the_most_common_only(acme, acme_sales):
    sql(
        "INSERT INTO co_acme.sales (bill, region) "
        "SELECT 'B' || n, 'R' || n FROM generate_series(1, 250) n"
    )
    found = values_of(acme, "Region")["values"]
    assert len(found) == company_data.MAX_VALUES


def test_the_list_refuses_a_column_that_isnt_there(acme, acme_sales):
    found = values_of(acme, "Zone")
    assert found["values"] == [] and "has no column Zone" in found["error"]
    gone = acme.get(VALUES_URL, {"dataset": "Nope", "column": "Region"}).json()
    assert "no longer a dataset" in gone["error"]


def test_the_list_is_this_companys_only(acme, acme_sales):
    pick(acme, "globex")
    found = acme.get(VALUES_URL, {"dataset": "Sales", "column": "Region"}).json()
    assert found["values"] == [] and "no longer a dataset" in found["error"]


# ---------- the live row count ----------


def count_text(client, *lines, **extra):
    data = {"datasets": ["Sales"], **extra}
    for item in lines:
        data.update(item)
    return html.unescape(client.post(COUNT_URL, data).content.decode())


def test_the_count_matches_what_load_brings(acme, acme_sales, today):
    filters = (line(0, "Region", "in", "North", "West", "(empty)"), last(1, "Sold on", 1, "years"))
    assert count_text(acme, *filters) == "≈ 3 rows will load"
    load_filtered(acme, *filters)
    assert len(bills(acme)) == 3
    assert count_text(acme) == "≈ 5 rows will load"  # no filter: the whole dataset


def test_the_count_says_when_it_is_still_too_many(acme, acme_sales):
    with override_settings(TRANSFORM_DATA={**settings.TRANSFORM_DATA, "DB_MAX_ROWS": 2}):
        text = count_text(acme, line(0, "Region", "not_empty"))
    assert "≈ 3 rows: more than the 2 that can load. Add a filter." in text


def test_the_count_shows_a_half_filled_line_plainly(acme, acme_sales):
    assert "type a value for Region is one of" in count_text(acme, line(0, "Region", "in"))
    assert "isn't a number" in count_text(acme, line(0, "Amount", "in", "abc"))


# ---------- the page ----------


def test_the_page_offers_the_list_the_count_and_the_tip(acme, acme_sales, monkeypatch):
    page = acme.get("/transform/source/company/").content.decode()
    assert VALUES_URL in page and "/transform/source/company/count/?dataset=Sales" in page
    assert "Search or type a value" in page and "One per line" not in page
    assert '"last": "in the last"' in page and "April – March" in page
    assert "For big datasets, use ＋ Filter rows first" in page
    # a host without filter_values(): values are typed, one per line
    monkeypatch.setattr(company_data, "can_list_values", lambda: False)
    monkeypatch.setattr(company_data, "can_count", lambda: False)
    plain = acme.get("/transform/source/company/").content.decode()
    assert "One per line" in plain and "/count/" not in plain


def test_the_list_searches_as_it_shows(acme, acme_sales):
    assert values_of(acme, "Paid", "ye")["values"] == [{"value": "Yes", "rows": 2}]
    sql("INSERT INTO co_acme.sales (bill, amount) VALUES ('S9', 1500)")
    assert [item["value"] for item in values_of(acme, "Amount", "1,500")["values"]] == ["1500.00"]


def test_odd_digits_are_refused_plainly(acme, acme_sales, today):
    response = load_filtered(acme, last(0, "Sold on", "²", "days"))
    assert response.status_code == 200
    assert "type how many days" in html.unescape(response.content.decode())


# ---------- after the Phase 30 review ----------


@pytest.mark.parametrize(
    ("low", "high", "expected"),
    [
        ("15-05-2026 12:00", "", ["S2"]),  # a moment: S2 is 12:30 that day
        ("", "01-04-2026 09:00", []),  # S1 is 10:00, after it
        ("", "01-04-2026 10:00", ["S1"]),  # up to and with that moment
        ("01-04-2026", "01-04-2026", ["S1"]),  # a bare day still counts whole
    ],
)
def test_a_date_and_time_range_takes_a_time(acme, acme_sales, low, high, expected):
    load_filtered(acme, line(0, "Logged at", "range", low=low, high=high))
    assert bills(acme) == expected


def test_a_bad_date_and_time_says_so(acme, acme_sales):
    response = load_filtered(acme, line(0, "Logged at", "range", low="31-31-2026 99:00"))
    assert "date and time" in html.unescape(response.content.decode())
    assert "Sales" not in tables(acme)


def test_a_value_picked_from_the_list_is_kept_as_stored(acme, acme_sales):
    sql("UPDATE co_acme.sales SET region = ' North' WHERE bill = 'S1'")
    assert {"value": " North", "rows": 1} in values_of(acme, "Region")["values"]
    load_filtered(
        acme,
        {
            "filter:Sales:0:column": "Region",
            "filter:Sales:0:op": "in",
            "filter:Sales:0:picked": [" North"],
        },
    )
    assert bills(acme) == ["S1"]


def test_the_helpers_put_the_time_limit_back(acme, acme_sales):
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute("SHOW statement_timeout")
        before = cursor.fetchone()[0]
        values_of(acme, "Region")
        count_text(acme, line(0, "Region", "in", "North"))
        cursor.execute("SHOW statement_timeout")
        assert cursor.fetchone()[0] == before


def test_a_slow_count_says_load_still_works(acme, acme_sales, monkeypatch):
    from findata import transform_company

    monkeypatch.setitem(settings.TRANSFORM_DATA, "DB_QUERY_SECONDS", 0.001)
    monkeypatch.setattr(
        transform_company.sources,
        "where_of",
        lambda days, where: (transform_company.sql.SQL("pg_sleep(0.05) IS NOT NULL"), []),
    )
    assert "Load still works" in count_text(acme, line(0, "Region", "in", "North"))
