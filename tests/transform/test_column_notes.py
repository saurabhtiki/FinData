"""Phase 22 step 1: the page's tabs and the Column descriptions tab (plain Transform, no host)."""

import json

import pytest

from findata.transform import data_notes, downloads
from tests.transform.conftest import SALES, csv_file, store_of
from tests.transform.test_views import CALC

pytestmark = pytest.mark.django_db

HX = {"HTTP_HX_REQUEST": "true"}


def describe(client, column="Invoice", note="Invoice number, one per bill", table="sales"):
    return client.post(
        "/transform/columns/note/", {"table": table, "column": column, "note": note}, **HX
    )


# ---------- the tabs ----------


def test_the_page_has_three_tabs_and_opens_on_load_and_transform(loaded):
    page = loaded.get("/transform/?table=sales").content.decode()
    assert 'role="tablist"' in page
    for label in ("Load &amp; transform", "Column descriptions", "Errors &amp; flags"):
        assert label in page
    load_tab = page.split("Load &amp; transform", 1)[0].rsplit("<a", 1)[1]
    assert "tab-active" in load_tab
    assert "Your tables" in page and "Steps" in page  # tab 1 is today's screen
    assert 'id="transform-rules"' not in page  # Errors & flags has its own tab now
    assert "?tab=columns&table=sales" in page and "?tab=rules&table=sales" in page


def test_an_unknown_tab_opens_the_first_one(loaded):
    page = loaded.get("/transform/?tab=nonsense").content.decode()
    assert "Your tables" in page


def test_the_errors_and_flags_tab_shows_the_rules_card_only(loaded):
    page = loaded.get("/transform/?tab=rules&table=sales").content.decode()
    assert 'id="transform-rules"' in page and "+ New rule on sales" in page
    assert "Your tables" not in page
    assert "?tab=rules&table=customers" in page  # pick the table for + New rule


def test_the_rules_tab_count_comes_with_the_panel_or_by_itself(loaded):
    badge = loaded.get("/transform/rules/?badge=1", **HX).content.decode()
    assert 'id="rules-tab-badge"' in badge and "found" not in badge  # no rules: no count
    panel = loaded.get("/transform/rules/", **HX).content.decode()
    assert 'id="rules-tab-badge" hx-swap-oob="true"' in panel


# ---------- column descriptions ----------


def test_the_columns_tab_lists_every_column_with_type_and_examples(loaded):
    page = loaded.get("/transform/?tab=columns&table=sales").content.decode()
    for column in ("Invoice", "Customer ID", "Date", "Region", "Sales", "Cost"):
        assert f"Description of {column}" in page
    assert "INV-1" in page and "INV-2" in page and "INV-3" in page
    assert "INV-4" not in page  # three examples at most
    assert "0/9" in page  # 6 + 3 columns, none described yet
    assert "?tab=columns&table=customers" in page  # every table can be described


def test_a_description_is_kept_as_you_type_and_shown_again(loaded):
    answer = describe(loaded).content.decode()
    assert "Saved ✓" in answer
    assert store_of(loaded).column_notes == {"sales": {"Invoice": "Invoice number, one per bill"}}
    page = loaded.get("/transform/?tab=columns&table=sales").content.decode()
    assert "Invoice number, one per bill</textarea>" in page and "1/9" in page


def test_an_empty_description_removes_it(loaded):
    describe(loaded)
    describe(loaded, note="   ")
    assert store_of(loaded).column_notes == {}


def test_a_long_description_or_an_unknown_column_is_refused_plainly(loaded):
    too_long = describe(loaded, note="x" * (data_notes.MAX_NOTE + 1)).content.decode()
    assert "at most 500 characters" in too_long
    unknown = describe(loaded, column="Nope").content.decode()
    assert "has no column “Nope”" in unknown
    assert store_of(loaded).column_notes == {}


def test_a_description_of_a_gone_column_is_kept_marked_and_can_be_removed(loaded):
    describe(loaded)
    store = store_of(loaded)
    store.column_notes = {"sales": {"Invoice": "Invoice number", "Old name": "Was renamed"}}
    page = loaded.get("/transform/?tab=columns&table=sales").content.decode()
    assert "column not found" in page and "Was renamed" in page
    removed = loaded.post(
        "/transform/columns/note/",
        {"table": "sales", "column": "Old name", "remove": "1"},
        **HX,
    )
    assert removed.content == b""
    assert store_of(loaded).column_notes == {"sales": {"Invoice": "Invoice number"}}


def test_a_gone_table_with_descriptions_can_still_be_opened(loaded):
    store_of(loaded).column_notes = {"old table": {"A": "Something"}}
    page = loaded.get("/transform/?tab=columns&table=sales").content.decode()
    assert "?tab=columns&table=old%20table" in page and "not found" in page
    gone = loaded.get("/transform/?tab=columns&table=old%20table").content.decode()
    assert "table not found" in gone and "Something" in gone


def test_start_over_clears_the_descriptions(loaded):
    describe(loaded)
    loaded.post("/transform/start-over/")
    store = store_of(loaded)
    assert store is None or store.column_notes == {}


# ---------- in the recipe ----------


def test_descriptions_travel_in_the_recipe_and_come_back(loaded):
    loaded.post("/transform/step/save/", CALC)  # a recipe needs a step
    describe(loaded)
    recipe = json.loads(loaded.post("/transform/recipe/save/", {"name": "R"}).content)
    assert recipe["column_notes"] == {"sales": {"Invoice": "Invoice number, one per bill"}}
    loaded.post("/transform/start-over/")
    loaded.post("/transform/upload/", {"files": [csv_file("sales.csv", SALES)]})
    loaded.post(
        "/transform/recipe/load/", {"recipe": csv_file("R.recipe.json", json.dumps(recipe))}
    )
    assert store_of(loaded).column_notes == {"sales": {"Invoice": "Invoice number, one per bill"}}


def test_a_recipe_without_descriptions_or_with_bad_ones_gives_none():
    assert downloads.recipe_column_notes({"steps": []}) == {}
    assert downloads.recipe_column_notes("not json") == {}
    bad = {"column_notes": {"t": {"A": 5, "B": " ok ", "C": ""}, "u": "x", 3: {}}}
    assert downloads.recipe_column_notes(bad) == {"t": {"B": "ok"}}
    long = {"column_notes": {"t": {"A": "y" * 900}}}
    assert len(downloads.recipe_column_notes(long)["t"]["A"]) == data_notes.MAX_NOTE


def test_fill_empty_never_changes_typed_text(loaded):
    describe(loaded, note="Typed by me")
    store = store_of(loaded)
    filled = data_notes.fill_empty(
        store, "sales", {"Invoice": "From company", "Region": "Sales area", "Nope": "x"}
    )
    assert filled == 1
    assert store.column_notes["sales"] == {"Invoice": "Typed by me", "Region": "Sales area"}


# ---------- rules keep their tab ----------


def test_a_new_rule_goes_back_to_the_errors_and_flags_tab(loaded):
    from tests.transform.test_rules import keep_rule

    response = keep_rule(loaded)
    assert "tab=rules" in response["HX-Redirect"]
