"""A recipe remembers where each input came from, and next month's data is read the same way."""

import contextlib
import io
import json

import openpyxl
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from findata.transform import inputs, state
from findata.transform.downloads import recipe_dict
from findata.transform.host import open_for_host
from findata.transform.inputs import InputFailed, blank_secrets, describe, has_sources, read_inputs
from findata.transform.recipes import RecipeFailed, run_recipe_tables

from .conftest import csv_file, store_of
from .test_sources import ORDERS, PASSWORD, FakeReader, connect_sqlite, server_form, shop_db  # noqa: F401
from .test_sources import load as db_load
from .test_upload_check import MIXED_CSV, finish, load, preview

pytestmark = pytest.mark.django_db

HX = {"HTTP_HX_REQUEST": "true"}


def ledger_bytes(rows) -> bytes:
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Data"
    for row in rows:
        sheet.append(row)
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


APRIL = [
    ["ABC Ltd - Ledger"],
    ["Period: April"],
    [],
    ["Date", "Account", "Amount"],
    ["01-04-2026", "Cash", 500],
    ["02-04-2026", "Bank", 700],
    ["Total", None, 1200],
]
# May: one more title line above the header, other numbers
MAY = [
    ["ABC Ltd - Ledger"],
    ["Period: May"],
    ["Printed by: Asha"],
    [],
    ["Date", "Account", "Amount"],
    ["01-05-2026", "Cash", 300],
    ["02-05-2026", "Bank", 900],
    ["03-05-2026", "Card", 100],
    ["Total", None, 1300],
]


def load_ledger(client):
    preview(client, SimpleUploadedFile("ledger.xlsx", ledger_bytes(APRIL)))
    load(client, header_0_0=4, skip_0_0=1)
    return store_of(client)


# ---------- remembered ----------


def test_file_source_keeps_header_row_and_rows_skipped(client):
    store = load_ledger(client)
    recipe = recipe_dict(store, "ledger", outputs=["ledger"])
    source = recipe["tables"][0]["source"]
    assert source == {
        "type": "file",
        "file_name": "ledger.xlsx",
        "part": "Data",
        "header_row": 4,
        "skip_bottom": 1,
        "odd_values": {},
    }
    assert describe(source) == "ledger.xlsx - Data (header row 4, skip last 1)"
    assert has_sources(recipe)


def test_odd_value_choices_are_remembered(client):
    preview(client, csv_file("mixed.csv", MIXED_CSV))
    load(client)
    finish(client, fix_0_1="zero", fix_0_2="keep")
    source = recipe_dict(store_of(client), "m")["tables"][0]["source"]
    assert source["odd_values"] == {"Amount": "zero", "Due": "keep"}


def test_a_recipe_without_sources_still_reads(client):
    old = {"kind": "transform-data recipe", "name": "old", "version": 1, "step_version": 1,
           "tables": [{"name": "sales", "file_name": "sales.csv", "sheet_name": None,
                       "columns": ["A"]}], "steps": [], "outputs": ["sales"]}  # fmt: skip
    assert not has_sources(old)
    with pytest.raises(InputFailed, match="doesn't say where"):
        read_inputs(state.registry.for_request(client, create=True)[0], old, {})


# ---------- read again ----------


def test_next_month_file_is_read_the_same_way_even_with_a_moved_header(client):
    store = load_ledger(client)
    recipe = recipe_dict(store, "ledger", outputs=["ledger"])
    result = read_inputs(store, recipe, {"ledger.xlsx": ("ledger_may.xlsx", ledger_bytes(MAY))})
    frame = result.tables["ledger"]
    assert list(frame.columns) == ["Date", "Account", "Amount"]
    assert frame["Amount"].tolist() == [300, 900, 100]  # the Total row is skipped
    assert result.problems == []
    assert "row 5 now (was 4)" in result.notes[0]
    assert result.sources["ledger"]["header_row"] == 5
    assert store.datasets == {}  # nothing left behind in DuckDB


def test_new_odd_values_are_a_problem_and_marked_seen(client):
    preview(client, csv_file("sales.csv", "Item,Amount\na,100\nb,200\n"))
    load(client)
    store = store_of(client)
    recipe = recipe_dict(store, "s", outputs=["sales"])
    later = b"Item,Amount\na,100\nb,N/A\nc,300\nd,400\n"
    result = read_inputs(store, recipe, {"sales.csv": ("sales.csv", later)})
    assert "Amount" in result.problems[0] and "not seen last time" in result.problems[0]
    assert result.tables["sales"]["Amount"].tolist()[1] == "N/A"  # kept as text, as read
    assert result.sources["sales"]["odd_values"] == {"Amount": "keep"}


def test_saved_odd_value_choice_is_used_again(client):
    preview(client, csv_file("mixed.csv", MIXED_CSV))
    load(client)
    finish(client, fix_0_1="zero", fix_0_2="keep")
    store = store_of(client)
    recipe = recipe_dict(store, "m")
    later = b"Item,Amount,Due\nx,5,01-05-2026\ny,N/A,later\nz,7,03-05-2026\nw,8,04-05-2026\n"
    result = read_inputs(store, recipe, {"mixed.csv": ("mixed.csv", later)})
    assert result.problems == []
    assert result.tables["mixed"]["Amount"].tolist() == [5, 0, 7, 8]


def test_missing_file_is_refused(client):
    store = load_ledger(client)
    recipe = recipe_dict(store, "ledger", outputs=["ledger"])
    with pytest.raises(InputFailed, match="ledger.xlsx"):
        read_inputs(store, recipe, {})


def test_sqlite_source_read_again(client, shop_db):  # noqa: F811
    connect_sqlite(client, shop_db)
    db_load(client, ["orders"])
    store = store_of(client)
    recipe = recipe_dict(store, "shop")
    assert recipe["tables"][0]["source"]["type"] == "sqlite"
    result = read_inputs(store, recipe, {"shop.sqlite": ("shop_may.sqlite", shop_db)})
    assert result.tables["orders"]["sales"].tolist() == [100, 250, 75]


@pytest.fixture
def fake_server(monkeypatch, settings):
    settings.TRANSFORM_DATA = {"DB_BLOCK_INTERNAL": False}

    @contextlib.contextmanager
    def fake_reading(server, limits):
        assert server.password == PASSWORD
        yield FakeReader()

    monkeypatch.setattr(state, "list_tables", lambda server, limits: [ORDERS])
    monkeypatch.setattr(state, "reading", fake_reading)
    monkeypatch.setattr(inputs, "reading", fake_reading)


def test_database_source_secrets_blank_by_default_and_fetched_again(client, fake_server):
    client.post("/transform/source/db/connect/", server_form(), **HX)
    db_load(client, ["sales.orders"])
    store = store_of(client)
    blanked = recipe_dict(store, "erp")  # RECIPE_KEEP_SECRETS is off by default
    assert blanked["tables"][0]["source"]["password"] == ""
    assert PASSWORD not in json.dumps(blanked)
    kept = recipe_dict(store, "erp", keep_secrets=True)
    source = kept["tables"][0]["source"]
    assert (source["host"], source["password"], source["table"]) == (
        "erp.local",
        PASSWORD,
        "sales.orders",
    )
    result = read_inputs(store, kept, {})
    assert result.tables["orders"]["amount"].tolist() == [10, 20]


def test_api_source_key_blanked_and_fetched_again(client, monkeypatch):
    reply = json.dumps({"data": {"items": [{"id": 1, "name": "Asha"}]}}).encode()
    seen = []

    def fake_fetch(request, limits):
        seen.append(request)
        return reply

    monkeypatch.setattr(state, "fetch_json", fake_fetch)
    monkeypatch.setattr(inputs, "fetch_json", fake_fetch)
    client.post(
        "/transform/source/api/fetch/",
        {"method": "GET", "url": "https://api.example.com/v1/users?key=zq9xk7&page=1",
         "headers": "Authorization: Bearer abc\nAccept: json", "rows_at": "data.items"},
        **HX,
    )  # fmt: skip
    store = store_of(client)
    blank = recipe_dict(store, "api")["tables"][0]["source"]
    assert blank["url"] == "https://api.example.com/v1/users?key=&page=1"
    assert blank["headers"] == "Authorization:\nAccept: json"
    result = read_inputs(store, recipe_dict(store, "api", keep_secrets=True), {})
    assert result.tables["users"]["name"].tolist() == ["Asha"]
    assert seen[-1].headers.startswith("Authorization: Bearer abc")


def test_blank_secrets_blanks_key_like_body_values():
    recipe = {"tables": [{"name": "t", "source": {
        "type": "api", "url": "https://x.io/a", "method": "POST", "headers": "",
        "body": '{"auth": {"token": "abc"}, "page": "1"}', "rows_at": "", "part": ""}}]}  # fmt: skip
    body = json.loads(blank_secrets(recipe)["tables"][0]["source"]["body"])
    assert body == {"auth": {"token": ""}, "page": "1"}
    assert "abc" in recipe["tables"][0]["source"]["body"]  # the original is unchanged


# ---------- several outputs, and the host ----------


def test_run_recipe_tables_gives_every_output(loaded):
    store = store_of(loaded)
    recipe = recipe_dict(store, "two", outputs=["sales", "customers"])
    tables = run_recipe_tables(recipe, {"sales": store.uploads["sales"].frame,
                                        "customers": store.uploads["customers"].frame})  # fmt: skip
    assert set(tables) == {"sales", "customers"}
    assert len(tables["customers"]) == 3
    with pytest.raises(RecipeFailed, match="no output"):
        run_recipe_tables(recipe | {"outputs": []}, {})


def test_host_sources_and_notice_kept(client, rf, settings):
    import pandas as pd

    request = rf.get("/")
    request.session = client.session
    from django.contrib.messages.storage.fallback import FallbackStorage

    request._messages = FallbackStorage(request)
    source = {"type": "file", "file_name": "a.csv", "part": "", "header_row": None,
              "skip_bottom": 0, "odd_values": {}}  # fmt: skip
    open_for_host(
        request,
        {"a": pd.DataFrame({"x": [1]})},
        None,
        host_name="Host",
        context={},
        cancel_url="/",
        sources={"a": source},
        notice="Step 2 stopped: no column Cost.",
    )
    store, _ = state.registry.for_request(request)
    assert store.uploads["a"].input_source == source
    assert recipe_dict(store, "r", outputs=["a"])["tables"][0]["source"] == source
    assert [str(m) for m in request._messages] == ["Step 2 stopped: no column Cost."]
