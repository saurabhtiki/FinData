"""Phase 20 step 2: the "🏢 Company data" source in Transform: tick the company's datasets,
no login; recipes read them again by name in the company open then."""

import json

import pytest
from django.conf import settings
from django.contrib.messages import get_messages
from django.test import RequestFactory, override_settings

from findata.transform.engine.pipeline import make_step
from findata.transform.inputs import InputFailed, read_inputs
from findata.transform.state import registry
from tests.transform.conftest import csv_file, store_of

from .conftest import col, define, sql
from .test_company_tabs import pick

pytestmark = pytest.mark.django_db

COMPANY_DATA = override_settings(
    TRANSFORM_DATA={
        **settings.TRANSFORM_DATA,
        "SCOPE": "findata.transform_company.scope",
        "COMPANY_DATA": "findata.transform_company",
        "SOURCES": ("company", "file"),
    }
)


@pytest.fixture(autouse=True)
def company_data_on():
    with COMPANY_DATA:
        registry.discard_all()
        yield
        registry.discard_all()


def payments(company="acme", name="Payments"):
    return define(
        company,
        {
            "name": name,
            "kind": "transaction",
            "description": "",
            "columns": [
                col("Invoice No", is_key=True),
                col("Paid on", "date"),
                col("Amount", "decimal"),
            ],
        },
    )


@pytest.fixture
def acme_payments(db):
    dataset = payments()
    sql(
        "INSERT INTO co_acme.payments (invoice_no, paid_on, amount) "
        "VALUES ('INV-1','2026-12-01',100.50), ('INV-2','2026-12-02',-20)"
    )
    return dataset


def load(client, *names, as_name=""):
    data = {"datasets": list(names)}
    if as_name:
        data["as_name"] = as_name
    return client.post("/transform/source/company/load/", data)


def tables(client) -> dict:
    store = store_of(client)
    return {name: table.frame for name, table in store.uploads.items()} if store else {}


def notes(response) -> str:
    return " ".join(str(message) for message in get_messages(response.wsgi_request))


def double_step(table="Payments"):
    return make_step(
        "add_calculated_column",
        {"source": table},
        {"new_column": "Double", "expression": "[Amount] * 2"},
        "in_place",
        table,
    )


def saved_recipe(client) -> str:
    store_of(client).add_step(double_step())
    response = client.post("/transform/recipe/save/", {"name": "Double"})
    return response.content.decode()


# ---------- the tab and the list ----------


def test_the_add_data_box_offers_company_data(acme, acme_payments):
    page = acme.get("/transform/").content.decode()
    assert "Company data" in page and "/transform/source/company/" in page


def test_the_list_shows_kind_rows_and_empty_datasets(acme, acme_payments):
    payments(name="Refunds")
    page = acme.get("/transform/source/company/").content.decode()
    assert "Payments" in page and "Transaction" in page and "2 rows" in page
    assert "Refunds" in page and "0 rows yet" in page


def test_without_the_hook_the_source_is_hidden_and_refused(acme, acme_payments):
    with override_settings(TRANSFORM_DATA={**settings.TRANSFORM_DATA, "SOURCES": ("file",)}):
        assert "Company data" not in acme.get("/transform/").content.decode()
        response = load(acme, "Payments")
    assert "switched off" in response.content.decode()
    assert tables(acme) == {}


# ---------- loading ----------


def test_ticked_datasets_load_with_their_labels_and_types(acme, acme_payments):
    response = load(acme, "Payments")
    assert response.status_code == 204 and response["HX-Redirect"].endswith("table=Payments")
    frame = tables(acme)["Payments"]
    assert list(frame.columns) == ["Invoice No", "Paid on", "Amount"]
    assert frame["Amount"].sum() == pytest.approx(80.5)
    assert str(frame["Paid on"].dtype).startswith("datetime64")
    held = store_of(acme).uploads["Payments"]
    assert held.input_source == {"type": "company", "dataset": "Payments", "odd_values": {}}


def test_an_empty_dataset_loads_its_columns(acme, acme_payments):
    payments(name="Refunds")
    load(acme, "Refunds")
    frame = tables(acme)["Refunds"]
    assert len(frame) == 0 and list(frame.columns) == ["Invoice No", "Paid on", "Amount"]


def test_a_periodic_report_loads_every_date_with_as_of(acme):
    define(
        "acme",
        {
            "name": "Receivables",
            "kind": "snapshot",
            "description": "",
            "columns": [col("Customer", is_key=True), col("Due", "decimal")],
        },
    )
    sql(
        "INSERT INTO co_acme.receivables (_as_of_date, customer, due) "
        "VALUES ('2026-11-30','Ravi',900), ('2026-12-31','Ravi',400)"
    )
    load(acme, "Receivables")
    frame = tables(acme)["Receivables"]
    assert list(frame.columns) == ["As of", "Customer", "Due"] and len(frame) == 2


def test_loading_the_same_dataset_again_gets_a_new_name(acme, acme_payments):
    load(acme, "Payments")
    load(acme, "Payments")
    assert list(tables(acme)) == ["Payments", "Payments_2"]


def test_another_companys_dataset_is_refused(acme, acme_payments):
    pick(acme, "globex")
    response = load(acme, "Payments")
    assert "no longer a dataset in Globex Pvt Ltd" in response.content.decode()
    assert tables(acme) == {}


def test_a_view_only_user_can_read_company_data(acme, acme_payments):
    findata = {**settings.FINDATA, "CAN_EDIT_DEFINITIONS": "tests.test_company_data.never"}
    with override_settings(FINDATA=findata):
        load(acme, "Payments")
    assert "Payments" in tables(acme)


def never(request):
    return False


def test_the_row_limit_holds(acme, acme_payments):
    limited = {**settings.TRANSFORM_DATA, "DB_MAX_ROWS": 1}
    with override_settings(TRANSFORM_DATA=limited):
        response = load(acme, "Payments")
    assert "has 2 rows, more than the 1" in response.content.decode()
    assert tables(acme) == {}


def test_nothing_ticked_is_refused(acme, acme_payments):
    assert "Tick at least one dataset" in load(acme).content.decode()


# ---------- recipes ----------


def test_a_recipe_reads_the_dataset_again_in_the_open_company(acme, acme_payments):
    load(acme, "Payments")
    recipe = saved_recipe(acme)
    assert json.loads(recipe)["tables"][0]["source"]["type"] == "company"
    payments("globex")
    sql("INSERT INTO co_globex.payments (invoice_no, amount) VALUES ('G-1', 7)")
    pick(acme, "globex")
    response = acme.post("/transform/recipe/load/", {"recipe": csv_file("r.json", recipe)})
    assert "applied" in notes(response)
    store = store_of(acme)
    assert list(store.result["Payments"].frame["Double"]) == [14]  # Globex's row, not ACME's


def test_a_recipe_whose_dataset_is_gone_asks_for_another(acme, acme_payments):
    load(acme, "Payments")
    recipe = saved_recipe(acme)
    payments("globex", name="Receipts")
    sql("INSERT INTO co_globex.receipts (invoice_no, amount) VALUES ('R-1', 5)")
    pick(acme, "globex")
    response = acme.post("/transform/recipe/load/", {"recipe": csv_file("r.json", recipe)})
    assert "“Payments” is no longer a dataset in Globex Pvt Ltd — pick another" in notes(response)
    page = acme.get("/transform/").content.decode()
    assert "Pick a dataset" in page
    listing = acme.get("/transform/source/company/?as_name=Payments").content.decode()
    assert 'type="radio"' in listing and "Receipts" in listing
    load(acme, "Receipts", as_name="Payments")
    store = store_of(acme)
    assert list(store.result["Payments"].frame["Double"]) == [10]


def test_a_host_replay_reads_company_data_by_name(acme, acme_payments):
    load(acme, "Payments")
    recipe = json.loads(saved_recipe(acme))
    request = RequestFactory().get("/")
    request.session = acme.session
    result = read_inputs(None, recipe, {}, request)
    assert list(result.tables["Payments"]["Amount"]) == pytest.approx([100.5, -20])
    pick(acme, "globex")
    request.session = acme.session
    with pytest.raises(InputFailed, match="no longer a dataset in Globex"):
        read_inputs(None, recipe, {}, request)


# ---------- the user's own SELECT ----------


def select(client, text, *names):
    return client.post("/transform/source/company/load/", {"query": text, "datasets": list(names)})


def test_the_list_offers_the_select_box(acme, acme_payments):
    page = acme.get("/transform/source/company/").content.decode()
    assert 'name="query"' in page and "write your own SELECT" in page
    picking = acme.get("/transform/source/company/?as_name=Payments").content.decode()
    assert 'name="query"' not in picking  # standing in for one table: a dataset only


def test_a_select_reads_the_datasets_by_name_and_label(acme, acme_payments):
    response = select(acme, 'SELECT "Invoice No", amount FROM payments WHERE Amount > 0')
    assert response.status_code == 204, response.content
    frame = tables(acme)["query"]
    assert list(frame.columns) == ["Invoice No", "Amount"]
    assert list(frame["Invoice No"]) == ["INV-1"]
    held = store_of(acme).uploads["query"]
    assert held.input_source["select"].startswith('SELECT "Invoice No"')
    assert held.source_label == "company: SQL"


def test_a_select_and_ticked_datasets_load_together(acme, acme_payments):
    select(acme, "SELECT COUNT(*) AS n FROM Payments", "Payments")
    assert list(tables(acme)) == ["Payments", "query"]


@pytest.mark.parametrize(
    ("text", "refusal"),
    [
        ("DELETE FROM Payments", "Only a SELECT"),
        ("SELECT 1; SELECT 2", "one SELECT only"),
        ("SELECT * FROM read_csv('secret.csv')", "not allowed"),
        ("SELECT * FROM co_globex.payments", "co_globex.payments"),
        ("SELECT * FROM Refunds", "“refunds”, which is not a dataset in"),
        ("SELECT getenv('HOME')", "not allowed"),
    ],
)
def test_the_guard_refuses_anything_but_a_select_of_this_companys_datasets(
    acme, acme_payments, text, refusal
):
    response = select(acme, text)
    assert refusal in response.content.decode()
    assert tables(acme) == {}


def test_a_select_keeps_to_the_row_limit(acme, acme_payments):
    limited = {**settings.TRANSFORM_DATA, "DB_MAX_ROWS": 3}
    with override_settings(TRANSFORM_DATA=limited):
        response = select(acme, "SELECT a.Amount FROM Payments a, Payments b")  # 4 rows
    assert "more than the 3 rows" in response.content.decode()
    assert tables(acme) == {}


def test_a_select_recipe_runs_again_in_the_open_company(acme, acme_payments):
    select(acme, "SELECT * FROM Payments WHERE Amount > 0")
    store_of(acme).add_step(double_step("query"))
    recipe = acme.post("/transform/recipe/save/", {"name": "Double"}).content.decode()
    assert json.loads(recipe)["tables"][0]["source"]["select"]
    payments("globex")
    sql("INSERT INTO co_globex.payments (invoice_no, amount) VALUES ('G-1', 7), ('G-2', -1)")
    pick(acme, "globex")
    response = acme.post("/transform/recipe/load/", {"recipe": csv_file("r.json", recipe)})
    assert "applied" in notes(response)
    assert list(store_of(acme).result["query"].frame["Double"]) == [14]


def test_a_company_table_shows_the_company_icon(acme, acme_payments):
    load(acme, "Payments")
    page = acme.get("/transform/").content.decode()
    assert "🏢</span>" in page and "🏢 company data ·" in page


def test_two_columns_with_one_label_keep_apart(acme):
    define(
        "acme",
        {
            "name": "Receivables",
            "kind": "snapshot",
            "description": "",
            "columns": [col("Customer", is_key=True), col("As of", "decimal")],
        },
    )
    load(acme, "Receivables")
    columns = list(tables(acme)["Receivables"].columns)
    assert len(set(columns)) == len(columns) == 3 and columns[0] == "As of"


def test_a_recipe_that_cannot_be_read_says_so(acme, acme_payments, monkeypatch):
    load(acme, "Payments")
    recipe = saved_recipe(acme)
    registry.discard_all()

    def broken(request, name, max_rows):
        raise ValueError("odd value")

    monkeypatch.setattr("findata.transform_company.read", broken)
    response = acme.post("/transform/recipe/load/", {"recipe": csv_file("r.json", recipe)})
    assert response.status_code in (200, 204, 302)
    assert "could not be read from company data" in notes(response)


# ---------- Phase 28: name the tables when loading ----------


def test_a_company_dataset_can_be_named(acme, acme_payments):
    response = acme.post(
        "/transform/source/company/load/",
        {"datasets": ["Payments"], "name:Payments": "Receipts", "name:Other": "Ignored"},
    )
    assert response.status_code == 204
    assert list(tables(acme)) == ["Receipts"]


def test_blank_keeps_the_datasets_name_and_a_taken_name_is_refused(acme, acme_payments):
    acme.post("/transform/source/company/load/", {"datasets": ["Payments"], "name:Payments": ""})
    assert list(tables(acme)) == ["Payments"]
    shown = acme.post(
        "/transform/source/company/load/", {"datasets": ["Payments"], "name:Payments": "payments"}
    ).content.decode()
    assert "already loaded" in shown and list(tables(acme)) == ["Payments"]
    # left as it is, the usual name is made free as before
    acme.post("/transform/source/company/load/", {"datasets": ["Payments"]})
    assert list(tables(acme)) == ["Payments", "Payments_2"]
