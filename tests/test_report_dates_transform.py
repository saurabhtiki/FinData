"""Phase 23: report dates in Transform — "Dates to bring" for a periodic report (all /
month-ends / month-ends + latest / latest), kept with the table for replays and ⟳ Update data;
and clashing column names as "As of 2", "Amount 2"."""

import json
from datetime import date

import pytest
from django.conf import settings
from django.test import RequestFactory, override_settings

from findata import periods
from findata.models import Workspace
from findata.transform import company_data
from findata.transform.engine.pipeline import make_step
from findata.transform.inputs import read_inputs
from findata.transform.state import registry
from tests.transform.conftest import csv_file, store_of

from .conftest import col, define, sql
from .test_company_data import company_data_on, load, notes, tables  # noqa: F401

pytestmark = pytest.mark.django_db

D = date.fromisoformat


# ---------- pick_dates (no database) ----------

DAILY_TO_10_DEC = [D("2026-01-01").fromordinal(D("2026-01-01").toordinal() + n) for n in range(344)]


@pytest.mark.parametrize(
    "loaded, mode, expected",
    [
        (["2026-10-31", "2026-11-28", "2026-11-30", "2026-12-05"], "all",
         ["2026-10-31", "2026-11-28", "2026-11-30", "2026-12-05"]),
        # December is still running: left out of month-ends, added back as "latest"
        (["2026-10-31", "2026-11-28", "2026-11-30", "2026-12-05"], "month_ends",
         ["2026-10-31", "2026-11-30"]),
        (["2026-10-31", "2026-11-28", "2026-11-30", "2026-12-05"], "month_ends_latest",
         ["2026-10-31", "2026-11-30", "2026-12-05"]),
        (["2026-10-31", "2026-11-28", "2026-11-30", "2026-12-05"], "latest", ["2026-12-05"]),
        # 31-03 not loaded: 28-03 is March's month-end
        (["2026-03-27", "2026-03-28", "2026-04-30"], "month_ends", ["2026-03-28", "2026-04-30"]),
        # latest is a real month-end: counted once
        (["2026-10-31", "2026-11-30"], "month_ends_latest", ["2026-10-31", "2026-11-30"]),
        # weekday data up to Fri 28-11: November waits for a December date
        (["2026-10-30", "2026-11-27", "2026-11-28"], "month_ends", ["2026-10-30"]),
        (["2026-10-30", "2026-11-27", "2026-11-28"], "month_ends_latest",
         ["2026-10-30", "2026-11-28"]),
        (["2026-12-05"], "month_ends", []),
        (["2026-12-05"], "latest", ["2026-12-05"]),
        ([], "month_ends", []),
        ([], "latest", []),
    ],
)  # fmt: skip
def test_pick_dates(loaded, mode, expected):
    assert periods.pick_dates([D(day) for day in loaded], mode) == [D(day) for day in expected]


def test_pick_dates_daily_up_to_10_december():
    assert DAILY_TO_10_DEC[-1] == D("2026-12-10")
    assert len(periods.pick_dates(DAILY_TO_10_DEC, "month_ends")) == 11
    assert len(periods.pick_dates(DAILY_TO_10_DEC, "month_ends_latest")) == 12
    with pytest.raises(ValueError):
        periods.pick_dates(DAILY_TO_10_DEC, "weekly")


# ---------- reading a report's dates ----------


@pytest.fixture
def stock(db):
    dataset = define(
        "acme",
        {
            "name": "Stock",
            "kind": "snapshot",
            "description": "",
            "columns": [col("Item", is_key=True), col("Qty", "integer")],
        },
    )
    sql(
        "INSERT INTO co_acme.stock (_as_of_date, item, qty) VALUES "
        "('2026-10-31','A',1), ('2026-10-31','B',2), ('2026-11-28','A',3), "
        "('2026-11-30','A',4), ('2026-12-05','A',5)"
    )
    return dataset


def load_dates(client, name, dates, url="/transform/source/company/load/"):
    return client.post(url, {"datasets": [name], f"dates:{name}": dates})


def as_of_days(frame) -> list[str]:
    return sorted({str(value)[:10] for value in frame["As of"]})


def test_the_list_offers_dates_to_bring_for_reports_only(acme, stock):
    define(
        "acme",
        {"name": "Parties", "kind": "master", "description": "",
         "columns": [col("Party", is_key=True)]},
    )  # fmt: skip
    listing = acme.get("/transform/source/company/").content.decode()
    assert listing.count("Dates to bring") == 1
    assert 'name="dates:Stock"' in listing and 'name="dates:Parties"' not in listing
    assert "Month-ends + latest" in listing


@pytest.mark.parametrize(
    "dates, days, label",
    [
        ("all", ["2026-10-31", "2026-11-28", "2026-11-30", "2026-12-05"], "company: Stock"),
        ("month_ends", ["2026-10-31", "2026-11-30"], "company: Stock (month-ends)"),
        ("month_ends_latest", ["2026-10-31", "2026-11-30", "2026-12-05"],
         "company: Stock (month-ends + latest)"),
        ("latest", ["2026-12-05"], "company: Stock (latest date only)"),
    ],
)  # fmt: skip
def test_only_the_picked_dates_are_read(acme, stock, dates, days, label):
    load_dates(acme, "Stock", dates)
    assert as_of_days(tables(acme)["Stock"]) == days
    held = store_of(acme).uploads["Stock"]
    assert held.source_label == label
    assert held.input_source.get("dates") == (None if dates == "all" else dates)


def test_the_row_limit_counts_only_the_picked_rows(acme, stock):
    limited = {**settings.TRANSFORM_DATA, "DB_MAX_ROWS": 2}
    with override_settings(TRANSFORM_DATA=limited):
        refused = load_dates(acme, "Stock", "all")
        assert "has 5 rows, more than the 2" in refused.content.decode()
        load_dates(acme, "Stock", "latest")
    assert len(tables(acme)["Stock"]) == 1


def test_an_unknown_dates_choice_is_refused(acme, stock):
    response = load_dates(acme, "Stock", "weekly")
    assert "Pick which dates of “Stock” to bring again" in response.content.decode()
    assert tables(acme) == {}


def test_no_finished_month_yet_says_so(acme):
    define(
        "acme",
        {"name": "Daily", "kind": "snapshot", "description": "",
         "columns": [col("Item", is_key=True)]},
    )  # fmt: skip
    sql(
        "INSERT INTO co_acme.daily (_as_of_date, item) VALUES ('2026-12-01','A'), ('2026-12-05','A')"
    )
    response = load_dates(acme, "Daily", "month_ends")
    assert "“Daily” has no finished month yet" in response.content.decode()
    assert tables(acme) == {}
    load_dates(acme, "Daily", "month_ends_latest")
    assert as_of_days(tables(acme)["Daily"]) == ["2026-12-05"]


def test_an_empty_report_still_loads_its_columns_for_any_choice(acme):
    define(
        "acme",
        {"name": "Empty", "kind": "snapshot", "description": "",
         "columns": [col("Item", is_key=True)]},
    )  # fmt: skip
    load_dates(acme, "Empty", "month_ends")
    assert list(tables(acme)["Empty"].columns) == ["As of", "Item"]


def test_a_master_ignores_the_dates_choice(acme):
    define(
        "acme",
        {"name": "Parties", "kind": "master", "description": "",
         "columns": [col("Party", is_key=True)]},
    )  # fmt: skip
    sql("INSERT INTO co_acme.parties (party) VALUES ('P1'), ('P2')")
    load_dates(acme, "Parties", "latest")
    assert len(tables(acme)["Parties"]) == 2


def test_an_older_host_read_without_dates_still_works(acme, stock, monkeypatch):
    calls = []

    def old_read(request, name, max_rows):  # a host module from before Phase 23
        calls.append(name)
        return tables_frame()

    def tables_frame():
        import pandas as pd

        return pd.DataFrame({"Item": ["A"]})

    monkeypatch.setattr("findata.transform_company.read", old_read)
    load(acme, "Stock")
    assert calls == ["Stock"]


def test_a_recipe_replay_keeps_the_choice_and_latest_moves_on(acme, stock):
    load_dates(acme, "Stock", "latest")
    store_of(acme).add_step(
        make_step(
            "add_calculated_column", {"source": "Stock"},
            {"new_column": "Double", "expression": "[Qty] * 2"}, "in_place", "Stock",
        )
    )  # fmt: skip
    recipe = json.loads(acme.post("/transform/recipe/save/", {"name": "Latest"}).content)
    assert recipe["tables"][0]["source"]["dates"] == "latest"
    sql("INSERT INTO co_acme.stock (_as_of_date, item, qty) VALUES ('2026-12-09','A',9)")
    request = RequestFactory().get("/")
    request.session = acme.session
    result = read_inputs(None, recipe, {}, request)
    assert as_of_days(result.tables["Stock"]) == ["2026-12-09"]
    # the recipe loaded on an empty page reads the same choice
    registry.discard_all()
    response = acme.post(
        "/transform/recipe/load/", {"recipe": csv_file("r.json", json.dumps(recipe))}
    )
    assert response.status_code in (200, 204, 302)
    assert as_of_days(tables(acme)["Stock"]) == ["2026-12-09"]


def test_an_old_source_without_dates_reads_every_date(acme, stock):
    request = RequestFactory().get("/")
    request.session = acme.session
    frame = company_data.read_source(request, {"type": "company", "dataset": "Stock"})
    assert len(as_of_days(frame)) == 4


def test_update_data_in_a_workspace_uses_the_saved_choice(workspaces_on):
    from tests.test_workspace_versions import update
    from tests.test_workspaces import browser, new_workspace, store

    define(
        "acme",
        {"name": "Stock", "kind": "snapshot", "description": "",
         "columns": [col("Item", is_key=True), col("Qty", "integer")]},
    )  # fmt: skip
    sql(
        "INSERT INTO co_acme.stock (_as_of_date, item, qty) VALUES "
        "('2026-10-31','A',1), ('2026-11-30','A',2), ('2026-12-05','A',3)"
    )
    alice = browser("alice")
    space = new_workspace(alice)
    load_dates(alice, "Stock", "month_ends", url=f"/transform/source/company/load/?space={space}")
    assert as_of_days(store(alice, space).uploads["Stock"].frame) == ["2026-10-31", "2026-11-30"]
    sql("INSERT INTO co_acme.stock (_as_of_date, item, qty) VALUES ('2026-12-31','A',4)")
    response = update(alice, Workspace.objects.get(), **{"refresh-0": "on"})
    assert "Stock: 2 → 3 rows" in notes(response)
    days = as_of_days(store(alice, space).uploads["Stock"].frame)
    assert days == ["2026-10-31", "2026-11-30", "2026-12-31"]  # December is finished now


@pytest.fixture
def workspaces_on(settings, tmp_path):
    settings.TRANSFORM_DATA = {
        **settings.TRANSFORM_DATA,
        "SCOPE": "findata.transform_company.scope",
        "HEADER_TEMPLATE": "findata/partials/company_tabs.html",
        "COMPANY_DATA": "findata.transform_company",
        "WORKSPACES": "findata.transform_workspaces",
        "SOURCES": ("company", "file", "sql", "api"),
    }
    settings.FINDATA = {**settings.FINDATA, "WORKSPACE_DIR": tmp_path}
    registry.discard_all()
    yield tmp_path
    registry.discard_all()


# ---------- clashing names: "As of 2", "Amount 2" ----------


def clash_dataset(columns, kind="snapshot"):
    return define(
        "acme",
        {"name": "Clash", "kind": kind, "description": "",
         "columns": [col("Customer", is_key=True), *columns]},
    )  # fmt: skip


def test_a_column_called_as_of_becomes_as_of_2(acme):
    clash_dataset([col("As of", "decimal")])
    load(acme, "Clash")
    assert list(tables(acme)["Clash"].columns) == ["As of", "Customer", "As of 2"]


def test_two_clashes_count_on_and_capitals_are_ignored(acme):
    clash_dataset([col("as of"), col("As of 2")])
    load(acme, "Clash")
    # "as of" clashes with the report's "As of" → "as of 2"; the own "As of 2" is then taken
    assert list(tables(acme)["Clash"].columns) == ["As of", "Customer", "as of 2", "As of 2 2"]


def test_no_clash_keeps_the_names(acme):
    clash_dataset([col("Due", "decimal")], kind="master")
    load(acme, "Clash")
    assert list(tables(acme)["Clash"].columns) == ["Customer", "Due"]


def test_a_select_sees_the_same_names(acme):
    clash_dataset([col("As of", "decimal")])
    sql("INSERT INTO co_acme.clash (_as_of_date, customer, as_of) VALUES ('2026-11-30','Ravi',7)")
    response = acme.post(
        "/transform/source/company/load/", {"query": 'SELECT "As of 2" FROM Clash'}
    )
    assert response.status_code in (200, 204, 302), response.content
    assert list(tables(acme)["query"]["As of 2"]) == [7]
