"""A host app's use: run a recipe without the page, and open the page to send one table back."""

import json

import pandas as pd
import pytest
from django.test import RequestFactory, override_settings

from findata.transform.host import HostRefused, open_for_host
from findata.transform.recipes import RecipeFailed, input_names, output_name, run_recipe
from tests.transform.conftest import store_of

pytestmark = pytest.mark.django_db

# Join sales to customers, then keep the joined table as the one output.
RECIPE = {
    "kind": "transform-data recipe",
    "name": "Monthly",
    "version": 1,
    "tables": [
        {"name": "Sales", "file_name": "april.csv", "columns": ["Customer ID", "Sales"]},
        {"name": "Customers", "file_name": "cust.csv", "columns": ["Customer ID", "Name"]},
    ],
    "steps": [
        {
            "operation": "merge",
            "inputs": {"left": "Sales", "right": "Customers"},
            "params": {
                "left_on": ["Customer ID"],
                "join_type": "keep all rows from the left table",
            },
            "output": {"mode": "new", "name": "Sales with names"},
        }
    ],
    "outputs": ["Sales with names"],
}
SALES = pd.DataFrame({"Customer ID": ["C1", "C2"], "Sales": [10, 20]})
CUSTOMERS = pd.DataFrame({"Customer ID": ["C1", "C2"], "Name": ["Asha", "Ravi"]})
CALLS = []


def take_output(request, recipe, table, context):
    CALLS.append((recipe, table, context))
    if context.get("refuse"):
        raise HostRefused("FinData says no.")
    return "/done/"


HOOK = {"RETURN_HOOK": "tests.transform.test_host.take_output"}


# ---------- run_recipe ----------


def test_run_matches_inputs_by_table_name_not_file_name():
    # labels in other capitals and spacing still match
    output = run_recipe(RECIPE, {"sales": SALES, " CUSTOMERS ": CUSTOMERS})
    assert list(output["Name"]) == ["Asha", "Ravi"]
    assert input_names(RECIPE) == ["Sales", "Customers"]
    assert output_name(RECIPE) == "Sales with names"


def test_a_missing_input_is_named():
    with pytest.raises(RecipeFailed, match="needs these tables: Customers"):
        run_recipe(RECIPE, {"Sales": SALES})


def test_a_failed_step_names_its_number():
    no_key = CUSTOMERS.rename(columns={"Customer ID": "Code"})
    with pytest.raises(RecipeFailed, match="Step 1 stopped") as caught:
        run_recipe(RECIPE, {"Sales": SALES, "Customers": no_key})
    assert caught.value.step == 1


@pytest.mark.parametrize("outputs", [[], ["Sales", "Sales with names"]])
def test_exactly_one_output_is_needed(outputs):
    with pytest.raises(RecipeFailed, match="exactly one output"):
        run_recipe({**RECIPE, "outputs": outputs}, {"Sales": SALES, "Customers": CUSTOMERS})


def test_an_unreadable_recipe_says_so():
    with pytest.raises(RecipeFailed, match="can't be read"):
        run_recipe({**RECIPE, "version": 99}, {})


# ---------- the page opened by a host ----------


def open_page(client, recipe=RECIPE, context=None):
    session = client.session
    request = RequestFactory().get("/")
    request.session = session
    url = open_for_host(
        request,
        {"Sales": SALES, "Customers": CUSTOMERS},
        recipe,
        host_name="FinData",
        context=context or {"upload": 7},
        cancel_url="/back/",
    )
    session.save()
    return url


def test_host_page_shows_the_send_bar_and_hides_adding_tables(client):
    url = open_page(client)
    assert "table=Sales+with+names" in url
    page = client.get(url).content.decode()
    assert "Use this table in FinData" in page
    assert "Add more data" not in page and "Start over" not in page
    assert store_of(client).steps  # the recipe's steps ran


@override_settings(TRANSFORM_DATA=HOOK)
def test_use_this_table_calls_the_hook_with_one_output(client):
    CALLS.clear()
    open_page(client)
    response = client.post("/transform/host/return/", {"output": "Sales with names"})
    assert response.status_code == 302 and response.url == "/done/"
    recipe, table, context = CALLS[0]
    assert recipe["outputs"] == ["Sales with names"]
    assert [t["name"] for t in recipe["tables"]] == ["Sales", "Customers"]
    assert context == {"upload": 7}
    assert list(table.columns) == ["Customer ID", "Sales", "Name"]
    assert store_of(client) is None  # cleared once sent
    # the saved recipe replays next month
    assert (
        len(run_recipe(json.loads(json.dumps(recipe)), {"Sales": SALES, "Customers": CUSTOMERS}))
        == 2
    )


@override_settings(TRANSFORM_DATA=HOOK)
def test_a_failed_step_blocks_sending(client):
    CALLS.clear()
    session = client.session
    request = RequestFactory().get("/")
    request.session = session
    no_key = CUSTOMERS.rename(columns={"Customer ID": "Code"})
    open_for_host(
        request,
        {"Sales": SALES, "Customers": no_key},
        RECIPE,
        host_name="FinData",
        context={},
        cancel_url="/back/",
    )
    session.save()
    page = client.get("/transform/").content.decode()
    assert "Step 1 stops" in page
    response = client.post("/transform/host/return/", {"output": "Sales"}, follow=True)
    assert "Fix or undo it first" in response.content.decode()
    assert not CALLS


@override_settings(TRANSFORM_DATA=HOOK)
def test_a_host_refusal_keeps_the_user_on_the_page(client):
    open_page(client, context={"refuse": True})
    response = client.post("/transform/host/return/", {"output": "Sales"}, follow=True)
    assert "FinData says no." in response.content.decode()
    assert store_of(client) is not None


def test_cancel_goes_back_and_clears(client):
    open_page(client, recipe=None)
    response = client.post("/transform/host/cancel/")
    assert response.url == "/back/"
    assert store_of(client) is None


def test_return_without_a_host_is_refused(client):
    response = client.post("/transform/host/return/", {"output": "x"}, follow=True)
    assert "not opened from another app" in response.content.decode()


# ---------- a host that lets the user add data and send several tables (e.g. My Insights) ----------

MANY = []


def take_tables(request, recipe, tables, context):
    MANY.append((recipe, tables, context))
    return "/insights/"


def open_empty(client, recipe=None):
    session = client.session
    request = RequestFactory().get("/")
    request.session = session
    url = open_for_host(
        request,
        {},
        recipe,
        host_name="My Insights",
        context={"replacing": [3]},
        cancel_url="/insights/",
        several=True,
        return_hook="tests.transform.test_host.take_tables",
    )
    session.save()
    return url


def test_an_empty_open_keeps_adding_data(client):
    from tests.transform.conftest import CUSTOMERS as CUSTOMERS_CSV
    from tests.transform.conftest import SALES as SALES_CSV
    from tests.transform.conftest import csv_file

    open_empty(client)
    page = client.get("/transform/").content.decode()
    assert "Opened from My Insights" in page and "Start by adding your data" in page
    client.post(
        "/transform/upload/",
        {"files": [csv_file("sales.csv", SALES_CSV), csv_file("customers.csv", CUSTOMERS_CSV)]},
    )
    page = client.get("/transform/").content.decode()
    assert "Add more data" in page  # still allowed: the host gave no tables
    assert 'type="checkbox" name="output"' in page and "Send to My Insights" in page
    assert store_of(client).host.name == "My Insights"


def test_several_ticked_tables_reach_the_per_open_hook(client):
    MANY.clear()
    open_empty(client)
    store = store_of(client)
    store.start_for_host({"Sales": SALES, "Customers": CUSTOMERS}, [], store.host)
    response = client.post("/transform/host/return/", {"output": ["Sales", "Customers", "Sales"]})
    assert response.status_code == 302 and response.url == "/insights/"
    recipe, tables, context = MANY[0]
    assert list(tables) == ["Sales", "Customers"]  # a repeated tick counts once
    assert list(tables["Customers"]["Name"]) == ["Asha", "Ravi"]
    assert recipe["outputs"] == ["Sales", "Customers"]
    assert context == {"replacing": [3]}
    assert store_of(client) is None


def test_nothing_ticked_is_refused(client):
    MANY.clear()
    open_empty(client)
    store = store_of(client)
    store.start_for_host({"Sales": SALES}, [], store.host)
    response = client.post("/transform/host/return/", {}, follow=True)
    assert "Tick at least one table to send." in response.content.decode()
    assert not MANY and store_of(client) is not None


def test_an_empty_open_with_a_recipe_lists_its_tables_and_pre_ticks_its_outputs(client):
    open_empty(client, recipe=RECIPE)
    page = client.get("/transform/").content.decode()
    assert "This recipe needs these tables" in page
    assert "Sales" in page and "Customers" in page
    store = store_of(client)
    assert store.host.outputs == ["Sales with names"] and store.steps
    store.start_for_host(
        {"Sales": SALES, "Customers": CUSTOMERS}, store.steps, store.host, store.recipe_tables
    )
    page = client.get("/transform/").content.decode()
    assert 'value="Sales with names" class="checkbox checkbox-sm checkbox-primary" checked' in page
    assert 'value="Sales" class="checkbox checkbox-sm checkbox-primary" checked' not in page


@override_settings(TRANSFORM_DATA=HOOK)
def test_a_recipes_rules_open_with_it_and_go_back_to_the_host(client):
    rule = {
        "table": "Sales with names",
        "name": "Small sale",
        "kind": "flag",
        "sql": 'SELECT _row_key AS row_key FROM "Sales with names" WHERE "Sales" < 15',
        "settings": {},
    }
    CALLS.clear()
    open_page(client, {**RECIPE, "rules": [rule]})
    assert [kept["name"] for kept in store_of(client).rules] == ["Small sale"]
    client.post("/transform/host/return/", {"output": "Sales with names"})
    recipe, _, _ = CALLS[-1]
    assert recipe["rules"][0]["name"] == "Small sale" and "id" not in recipe["rules"][0]
