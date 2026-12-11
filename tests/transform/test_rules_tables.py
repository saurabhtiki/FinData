"""Phase 28 part 2: Errors & flags as django-datatable tables (All found rows · Rules · one
rule's found rows with the row's own columns)."""

import pytest

from tests.transform.conftest import store_of
from tests.transform.test_rules import keep_rule

pytestmark = pytest.mark.django_db


def panel(client, query="", space=""):
    headers = {"HTTP_X_TRANSFORM_SPACE": space} if space else {}
    return client.get(f"/transform/rules/{query}", **headers).content.decode()


def test_no_rules_says_how_to_start(loaded):
    assert "No rules yet" in panel(loaded)


def test_all_found_rows_is_one_table_with_filters(loaded):
    keep_rule(loaded)
    shown = panel(loaded)
    assert 'id="transform-found-rows"' in shown
    assert "All found rows" in shown and "Rules (1)" in shown
    assert "2 flag rows" in shown and "Sales is 700 (below 1,000)" in shown


def test_a_click_in_the_table_sends_only_the_table(loaded):
    keep_rule(loaded)
    response = loaded.get(
        "/transform/rules/?view=all&sort=-row",
        HTTP_HX_REQUEST="true",
        HTTP_HX_TARGET="transform-found-rows",
    )
    shown = response.content.decode()
    assert "Small sale" in shown and "All found rows" not in shown  # no tabs: the table only


def test_the_csv_has_every_found_row(loaded):
    keep_rule(loaded)
    response = loaded.get("/transform/rules/?view=all&export=csv")
    text = b"".join(response.streaming_content if response.streaming else [response.content])
    text = text.decode("utf-8-sig")
    assert "What is wrong" in text and text.count("Small sale") == 2


def test_the_rules_list_links_to_each_rule(loaded):
    keep_rule(loaded)
    rule_id = store_of(loaded).rules[0]["id"]
    shown = panel(loaded, "?view=rules")
    assert 'id="transform-rules-list"' in shown
    assert f"view=rule&amp;rule={rule_id}" in shown and "/transform/rules/remove/" in shown


def test_one_rule_shows_the_rows_own_columns(loaded):
    keep_rule(loaded)
    rule_id = store_of(loaded).rules[0]["id"]
    shown = panel(loaded, f"?view=rule&rule={rule_id}")
    assert 'id="transform-rule-rows"' in shown and "← Rules" in shown
    for column in ("Invoice", "Customer ID", "Region", "INV-3", "North"):
        assert column in shown


def test_a_removed_rule_falls_back_to_the_rules_list(loaded):
    keep_rule(loaded)
    shown = panel(loaded, "?view=rule&rule=gone")
    assert 'id="transform-rules-list"' in shown
