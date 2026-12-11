"""Phase 17 step 7: errors & flags on Transform Data's tables (in memory, kept in the recipe)."""

import io
import json
from decimal import Decimal

import openpyxl
import pandas as pd
import pytest

from findata.rules import ai, checks, engine
from findata.rules.frames import FrameTarget, describe
from findata.rules.sources import RuleError
from findata.transform import downloads
from findata.transform import rules as transform_rules
from findata.transform.ai.providers import AiSettings
from tests.transform.conftest import csv_file, store_of
from tests.transform.test_views import CALC

pytestmark = pytest.mark.django_db

LOW_SALES = (
    'SELECT _row_key AS row_key, \'Sales \' || "Sales" AS message, "Sales" AS amount '
    'FROM "sales" WHERE "Sales" < $limit'
)


def low_sales_post(**extra):
    return {
        "source": "check",
        "check_kind": "limit",
        "check_form": json.dumps(
            {"column": "Sales", "test": "below", "limit": "1000", "filters": []}
        ),
        "name": "Small sale",
        "kind": "flag",
        **extra,
    }


def keep_rule(client, table="sales", **extra):
    return client.post(f"/transform/rules/new/save/?table={table}", low_sales_post(**extra))


# ---------- the engine on in-memory tables ----------


def test_a_rule_runs_on_a_table_with_row_numbers_as_keys():
    frame = pd.DataFrame({"Item": ["a", "b", "c"], "Amount": [5, -2, -7]})
    target = FrameTarget("Lines", {"Lines": frame, "Other": pd.DataFrame({"x": [1]})})
    found = engine.find(
        target,
        'SELECT _row_key AS row_key, "Item" AS message FROM "Lines" WHERE "Amount" < 0',
    )
    assert list(found.rows) == ["2", "3"] and found.rows_checked == 3
    assert found.rows["2"]["message"] == "b"
    assert found.rows["3"]["row_data"] == {"Item": "c", "Amount": "-7"}


def test_odd_columns_still_load_numbers_as_numbers_and_mixed_as_text():
    frame = pd.DataFrame({1: [Decimal("1.5"), Decimal(-2)], "Mixed": ["a", 3]})
    target = FrameTarget("T", {"T": frame})
    assert target.column_kinds() == {"1": "number", "Mixed": "text"}
    found = engine.find(target, 'SELECT _row_key AS row_key FROM "T" WHERE "1" < 0')
    assert list(found.rows) == ["2"]
    assert '"Mixed" (text)' in describe(target) and "row number" in describe(target)


def test_a_table_that_is_gone_is_a_plain_problem():
    with pytest.raises(RuleError, match="no table called"):
        engine.find(FrameTarget("Gone", {}), 'SELECT 1 AS row_key FROM "Gone"')


def test_a_check_builds_on_a_table_too():
    target = FrameTarget("T", {"T": pd.DataFrame({"Amount": [5, -1]})})
    built = checks.build("limit", {"column": "Amount", "test": "below", "limit": "0"}, target)
    assert list(engine.find(target, built.sql, built.settings).rows) == ["2"]


# ---------- the screens ----------


def test_new_rule_page_shows_the_checks_for_the_table(loaded):
    page = loaded.get("/transform/rules/new/?table=sales").content.decode()
    assert "New rule on “sales”" in page and "Pick a check" in page
    assert "?tab=check&amp;check=limit&amp;table=sales" in page  # a card of the picker
    form_page = loaded.get("/transform/rules/new/?table=sales&check=limit").content.decode()
    assert "1 · Limit" in form_page and "2 · What it finds" in form_page
    assert 'name="amount"' in form_page  # Amount at stake
    form = loaded.get("/transform/rules/new/check/?table=sales&kind=limit").content.decode()
    assert '<option value="Sales"' in form and "/transform/rules/new/preview/?table=sales" in form


def test_preview_then_keep_a_check_rule(loaded):
    post = {"source": "check", "check_kind": "limit", "column": "Sales", "test": "below",
            "limit": "1000"}  # fmt: skip
    page = loaded.post("/transform/rules/new/preview/?table=sales", post).content.decode()
    assert "2</strong> rows found" in page and "in 6 rows" in page
    assert "Run after every data change" not in page  # nothing runs by itself here
    response = keep_rule(loaded, sql="SELECT 'tampered' AS row_key")
    assert response.status_code == 204 and "table=sales" in response["HX-Redirect"]
    [rule] = store_of(loaded).rules
    assert (rule["table"], rule["kind"], rule["check_kind"]) == ("sales", "flag", "limit")
    assert "tampered" not in rule["sql"]


def test_missing_match_picks_another_table_on_the_page_then_previews_and_keeps(loaded):
    form = loaded.get("/transform/rules/new/check/?table=sales&kind=missing_match")
    page = form.content.decode()
    assert '<option value="customers"' in page and '<option value="sales"' not in page
    again = loaded.get(
        "/transform/rules/new/check/",
        {"table": "sales", "check_kind": "missing_match", "reload": "1", "other": "customers"},
    ).content.decode()
    assert 'name="match_other"' in again and '<option value="Customer ID"' in again
    post = {"source": "check", "check_kind": "missing_match", "other": "customers",
            "match_main": ["Customer ID", ""], "match_other": ["Customer ID", ""]}  # fmt: skip
    preview = loaded.post("/transform/rules/new/preview/?table=sales", post).content.decode()
    assert "1</strong> row found" in preview  # INV-5's customer C4 is not in customers
    saved = {"other": "customers", "match": [["Customer ID", "Customer ID"]], "filters": []}
    response = loaded.post(
        "/transform/rules/new/save/?table=sales",
        {"source": "check", "check_kind": "missing_match", "check_form": json.dumps(saved),
         "name": "Unknown customer", "kind": "error"},
    )  # fmt: skip
    assert response.status_code == 204
    [rule] = store_of(loaded).rules
    assert '"customers"' in rule["sql"]


def test_the_same_name_twice_on_a_table_is_refused(loaded):
    keep_rule(loaded)
    assert "already has a rule called" in keep_rule(loaded).content.decode()
    assert len(store_of(loaded).rules) == 1


def test_the_panel_runs_every_rule_and_says_what_it_found(loaded):
    keep_rule(loaded)
    keep_rule(loaded, table="customers", name="Bad", source="sql", check_form="",
              sql='SELECT _row_key AS row_key FROM "customers" WHERE "Nope" > 1')  # fmt: skip
    assert len(store_of(loaded).rules) == 1  # a rule that does not run is not kept
    store_of(loaded).rules.append({**store_of(loaded).rules[0], "id": "x", "table": "old"})
    panel = loaded.get("/transform/rules/").content.decode()  # Phase 28: All found rows table
    assert "Small sale" in panel and "700" in panel
    assert "Could not run" in panel and "no table called “old”" in panel


def test_remove_a_rule(loaded):
    keep_rule(loaded)
    rule_id = store_of(loaded).rules[0]["id"]
    page = loaded.post("/transform/rules/remove/", {"id": rule_id}, follow=True).content.decode()
    assert "Removed the rule “Small sale”" in page and store_of(loaded).rules == []


def test_ask_ai_on_a_table(loaded, monkeypatch):
    store_of(loaded).ai_settings = AiSettings("claude", api_key="k", model="m")
    answer = {"sql": LOW_SALES, "kind": "error", "name": "Low", "settings": {"limit": 1000}}
    asked = []

    def fake(settings, system, messages, timeout):
        asked.append(system)
        return json.dumps(answer)

    monkeypatch.setattr(ai, "chat", fake)
    page = loaded.post(
        "/transform/rules/new/ask/?table=sales", {"request": "small sales"}
    ).content.decode()
    assert "2</strong> rows found" in page and 'name="setting__limit"' in page
    assert 'Main table "sales"' in asked[0] and '"customers"' in asked[0]
    assert "Asha" not in asked[0]  # names and types only, never rows


def test_ask_ai_without_an_ai_says_how_to_connect(loaded):
    page = loaded.get("/transform/rules/new/?table=sales&tab=ai").content.decode()
    assert "/transform/ai/?place=rules" in page and "go back to the Transform page" not in page


def test_the_page_shows_the_rules_card_and_the_sheet_ticks(loaded):
    page = loaded.get("/transform/?table=sales&tab=rules").content.decode()  # its own tab
    assert "Errors &amp; flags" in page and "+ New rule on sales" in page
    assert 'name="sheets"' not in page  # no rules yet: no sheet ticks
    keep_rule(loaded)
    page = loaded.get("/transform/?table=sales").content.decode()
    assert 'name="sheets" value="error"' in page and 'name="sheets" value="flag"' in page


# ---------- download and recipe ----------


def test_download_adds_the_ticked_errors_and_flags_sheets(loaded):
    keep_rule(loaded)
    response = loaded.get("/transform/download/?format=xlsx&tables=sales&sheets=flag&sheets=error")
    book = openpyxl.load_workbook(io.BytesIO(response.content))
    assert book.sheetnames[:3] == ["sales", "Errors", "Flags"]
    flags = [[cell.value for cell in row] for row in book["Flags"].iter_rows()]
    assert flags[0] == transform_rules.SHEET_COLUMNS
    assert [line[:3] for line in flags[1:]] == [
        ["sales", "Small sale", 3],
        ["sales", "Small sale", 4],
    ]
    assert book["Errors"].max_row == 1  # the header only: no error rules


def test_only_the_rule_sheets_can_be_downloaded(loaded):
    keep_rule(loaded)
    response = loaded.get("/transform/download/?format=xlsx&sheets=flag")
    assert openpyxl.load_workbook(io.BytesIO(response.content)).sheetnames[0] == "Flags"


def test_rules_travel_with_the_recipe(loaded):
    loaded.post("/transform/step/save/", CALC)
    keep_rule(loaded)
    recipe = json.loads(loaded.post("/transform/recipe/save/", {"name": "R"}).content)
    assert recipe["rules"][0]["name"] == "Small sale" and "id" not in recipe["rules"][0]
    loaded.post("/transform/start-over/")
    loaded.post(
        "/transform/upload/", {"files": [csv_file("sales.csv", "Sales,Cost\n5,1\n2000,1\n")]}
    )
    page = loaded.post(
        "/transform/recipe/load/",
        {"recipe": csv_file("R.recipe.json", json.dumps(recipe))},
        follow=True,
    ).content.decode()
    assert "1 rule(s)" in page
    [result] = transform_rules.run_all(store_of(loaded))
    assert list(result.found.rows) == ["1"]


def test_recipe_rules_are_checked_when_read():
    raw = {"rules": [
        {"table": "t", "name": "Ok", "kind": "error", "sql": "SELECT 1 AS row_key"},
        {"table": "t", "name": "No kind", "kind": "warning", "sql": "SELECT 1"},
        "not a rule",
    ]}  # fmt: skip
    assert [rule["name"] for rule in downloads.recipe_rules(raw)] == ["Ok"]
    assert downloads.recipe_rules("not json") == [] and downloads.recipe_rules({}) == []
