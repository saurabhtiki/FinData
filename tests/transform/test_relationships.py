"""Phase 22 step 2: the Relationships tab (plain Transform, no host): add, check, remove,
limits, and the recipe."""

import json

import pandas as pd
import pytest

from findata.transform import data_notes, downloads
from findata.transform.engine.workspace import NamedFrame
from tests.transform.conftest import SALES, csv_file, store_of
from tests.transform.test_views import CALC

pytestmark = pytest.mark.django_db

CUSTOMER_LINK = {
    "parent_table": "customers",
    "parent_column": "Customer ID",
    "child_table": "sales",
    "child_column": "Customer ID",
}


def link(client, **changes):
    return client.post("/transform/relationships/add/", {**CUSTOMER_LINK, **changes})


def page(client):
    return client.get("/transform/?tab=links").content.decode()


# ---------- the tab ----------


def test_the_page_has_four_tabs(loaded):
    shown = loaded.get("/transform/?table=sales").content.decode()
    labels = ("Load &amp; transform", "Column descriptions", "Relationships", "Errors &amp; flags")
    positions = [shown.index(label) for label in labels]
    assert positions == sorted(positions)  # in this order
    assert "?tab=links&table=sales" in shown


def test_the_relationships_tab_offers_every_table_and_its_columns(loaded):
    shown = page(loaded)
    assert "No relationships yet" in shown and "+ Add relationship" in shown
    assert 'id="link-columns"' in shown and "Customer ID" in shown
    assert '<option value="customers">' in shown and '<option value="sales">' in shown
    assert "Your tables" not in shown


# ---------- add and check ----------


def test_a_relationship_is_kept_and_checked(loaded):
    response = link(loaded)
    assert response.status_code == 302 and "tab=links" in response["Location"]
    assert store_of(loaded).relationships == [CUSTOMER_LINK]
    shown = page(loaded)
    assert "Added the relationship customers.Customer ID → sales.Customer ID" in shown
    assert "✓ Parent column is unique" in shown
    assert "⚠ 1 child row has no parent" in shown  # C4 is not a customer
    assert 'title="1 relationship kept">1</span>' in shown  # the count on the tab


def test_repeated_parent_values_are_counted(loaded):
    link(loaded, parent_table="sales", child_table="customers")  # the other way round
    shown = page(loaded)
    assert "⚠ 1 parent value repeats" in shown  # C1 three times in sales
    assert "✓ Every child row has a parent" in shown


def test_a_relationship_inside_one_table_works_and_blanks_have_no_parent(loaded):
    store = store_of(loaded)
    accounts = pd.DataFrame(
        {"Account": ["A", "B", "C", "D"], "Parent": [None, "A", " A ", "Z"]}, dtype=object
    )
    store.uploads["accounts"] = NamedFrame(name="accounts", frame=accounts, origin="upload")
    store._run()
    accounts_link = {
        "parent_table": "accounts",
        "parent_column": "Account",
        "child_table": "accounts",
        "child_column": "Parent",
    }
    data_notes.add_link(store, accounts_link)
    check = data_notes.check_link(store, accounts_link)
    assert check == {"missing": "", "repeats": 0, "orphans": 1}  # blank: top; " A ": A; Z: none


def test_numbers_match_as_trimmed_text():
    parent = pd.Series([1001.0, 1002.0, None])  # a number column with a blank becomes decimal
    child = pd.Series(["1001 ", "1002", "1003", ""], dtype=object)
    assert list(data_notes._as_text(parent)) == ["1001", "1002"]
    assert list(data_notes._as_text(child)) == ["1001", "1002", "1003"]


def test_bad_relationships_are_refused_plainly(loaded):
    for changes, message in (
        ({"child_column": ""}, "Pick the parent table and column"),
        ({"parent_column": "Nope"}, "“customers” has no column “Nope” now"),
        ({"parent_table": "sales", "child_table": "sales"}, "be its own parent"),
    ):
        answer = loaded.post(
            "/transform/relationships/add/", {**CUSTOMER_LINK, **changes}, follow=True
        )
        assert message in answer.content.decode()
    link(loaded)
    again = link(loaded, parent_table="CUSTOMERS")  # same link, other case
    assert "already there" in loaded.get(again["Location"]).content.decode()
    assert len(store_of(loaded).relationships) == 1


def test_the_limit_on_relationships(loaded, monkeypatch):
    assert data_notes.MAX_LINKS == 50
    monkeypatch.setattr(data_notes, "MAX_LINKS", 1)
    link(loaded)
    answer = loaded.post(
        "/transform/relationships/add/",
        {**CUSTOMER_LINK, "parent_table": "sales", "child_table": "customers"},
        follow=True,
    ).content.decode()
    assert "at most 1 relationships" in answer and "+ Add relationship" not in answer
    assert len(store_of(loaded).relationships) == 1


def test_a_removed_column_warns_and_the_relationship_stays(loaded):
    link(loaded)
    store = store_of(loaded)
    store.relationships = [{**CUSTOMER_LINK, "parent_column": "Old code"}]
    shown = page(loaded)
    assert "⚠ column “Old code” not found in “customers”" in shown
    store.relationships = [{**CUSTOMER_LINK, "child_table": "gone"}]
    assert "⚠ table “gone” not found" in page(loaded)


def test_a_relationship_can_be_removed(loaded):
    link(loaded)
    response = loaded.post("/transform/relationships/remove/", CUSTOMER_LINK)
    assert "tab=links" in response["Location"]
    assert store_of(loaded).relationships == []
    again = loaded.post("/transform/relationships/remove/", CUSTOMER_LINK, follow=True)
    assert "already gone" in again.content.decode()


def test_start_over_clears_the_relationships(loaded):
    link(loaded)
    loaded.post("/transform/start-over/")
    store = store_of(loaded)
    assert store is None or store.relationships == []


# ---------- in the recipe ----------


def test_relationships_travel_in_the_recipe_and_come_back(loaded):
    loaded.post("/transform/step/save/", CALC)  # a recipe needs a step
    link(loaded)
    recipe = json.loads(loaded.post("/transform/recipe/save/", {"name": "R"}).content)
    assert recipe["relationships"] == [CUSTOMER_LINK]
    loaded.post("/transform/start-over/")
    loaded.post("/transform/upload/", {"files": [csv_file("sales.csv", SALES)]})
    loaded.post(
        "/transform/recipe/load/", {"recipe": csv_file("R.recipe.json", json.dumps(recipe))}
    )
    assert store_of(loaded).relationships == [CUSTOMER_LINK]


def test_a_recipe_without_relationships_or_with_bad_ones_gives_none():
    assert downloads.recipe_relationships({"steps": []}) == []
    assert downloads.recipe_relationships("not json") == []
    bad = {"relationships": [CUSTOMER_LINK, CUSTOMER_LINK, {"parent_table": 5}, "x"]}
    assert downloads.recipe_relationships(bad) == [CUSTOMER_LINK]  # the repeat is dropped
    many = {"relationships": [{**CUSTOMER_LINK, "child_column": str(n)} for n in range(60)]}
    assert len(downloads.recipe_relationships(many)) == data_notes.MAX_LINKS


def test_mixed_columns_match_whole_numbers_too():
    mixed = pd.Series([1001.0, "N/A", 1002.0], dtype=object)  # e.g. an Excel sheet
    assert list(data_notes._as_text(mixed)) == ["1001", "N/A", "1002"]


def test_a_recipe_link_to_itself_is_left_out():
    to_itself = {**CUSTOMER_LINK, "child_table": "CUSTOMERS"}
    assert downloads.recipe_relationships({"relationships": [to_itself]}) == []


def test_removing_when_the_tables_are_gone_says_so(client):
    answer = client.post("/transform/relationships/remove/", CUSTOMER_LINK, follow=True)
    assert "Your tables are gone" in answer.content.decode()
