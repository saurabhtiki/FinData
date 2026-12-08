"""Phase 19: the Reconcile form - pair rows, Replace rows, defaults, saving, Ask AI kept out."""

import json

import pytest

from findata.transform.ai.catalogue import catalogue_text

from .conftest import csv_file, store_of

BOOKS = "Invoice No,Party,IGST\nInv-12,X,100\nINV 13,Y,50\n,Z,9\n"
PORTAL = "Inv Number,IGST\nINV12,100\ninv13,49\n"


@pytest.fixture
def two_sides(client):
    client.post(
        "/transform/upload/",
        {"files": [csv_file("books.csv", BOOKS), csv_file("portal.csv", PORTAL)]},
    )
    return client


def _setup(page: str, name: str) -> dict:
    return json.loads(
        page.split(f'id="rows-{name}" type="application/json">')[1].split("</script>")[0]
    )


@pytest.mark.django_db
def test_form_offers_each_tables_columns_and_sensible_defaults(two_sides):
    page = two_sides.get("/transform/step/form/?operation=reconcile&table=books").content.decode()
    keys = _setup(page, "p_key_pairs")
    assert keys["columns"] == ["Invoice No", "Party", "IGST"]
    assert keys["pair_columns"] == ["Inv Number", "IGST"]
    assert keys["keys"] == ["left", "right"]
    assert _setup(page, "p_replace_values")["keys"] == ["find", "replace_with"]
    assert "Total per key" in page and "Row by row" in page
    assert 'name="p_ignore_special" checked' in page and 'name="p_ignore_case" checked' in page
    assert "But keep these characters" in page
    assert "+ Add pair" in page and "+ Add row" in page


@pytest.mark.django_db
def test_saving_reconciles_with_replace_rows_and_keeps_blank_keys(two_sides):
    response = two_sides.post(
        "/transform/step/save/",
        {
            "operation": "reconcile",
            "in_left": "books",
            "in_right": "portal",
            "p_key_pairs__left": ["Invoice No"],
            "p_key_pairs__right": ["Inv Number"],
            "p_amount_pairs__left": ["IGST", ""],
            "p_amount_pairs__right": ["IGST", ""],
            "p_method": "Total per key",
            "p_tolerance": "1",
            "p_replace_values__find": ["xyz", ""],
            "p_replace_values__replace_with": ["", ""],
            "p_ignore_special": "on",
            "p_ignore_case": "on",
            "p_keep_characters": "",
            "output_mode": "new",
            "output_name": "recon",
        },
    )
    assert response.status_code == 204, response.content.decode()
    frame = store_of(two_sides).result["recon"].frame
    assert frame["Match key"].tolist() == ["INV12", "INV13", "(blank)", "INV12", "INV13"]
    assert frame["IGST-IGST Status"].tolist() == [
        "Matched",
        "Matched",
        "Unmatched",
        "Matched",
        "Matched",
    ]
    step = store_of(two_sides).steps[-1]
    assert step["params"]["replace_values"] == [{"find": "xyz", "replace_with": ""}]
    assert step["params"]["amount_pairs"] == [{"left": "IGST", "right": "IGST"}]


@pytest.mark.django_db
def test_a_half_filled_pair_is_refused_with_a_clear_message(two_sides):
    response = two_sides.post(
        "/transform/step/save/",
        {
            "operation": "reconcile",
            "in_left": "books",
            "in_right": "portal",
            "p_key_pairs__left": ["Invoice No"],
            "p_key_pairs__right": [""],
            "p_amount_pairs__left": ["IGST"],
            "p_amount_pairs__right": ["IGST"],
            "p_method": "Total per key",
            "output_mode": "new",
            "output_name": "recon",
        },
    )
    page = response.content.decode()
    assert "Key columns, pair 1: pick a column on both sides." in page
    assert "recon" not in store_of(two_sides).result


@pytest.mark.django_db
def test_unticking_ignore_special_hides_the_keep_box(two_sides):
    page = two_sides.post(
        "/transform/step/form/",
        {
            "operation": "reconcile",
            "in_left": "books",
            "in_right": "portal",
            "p_ignore_case": "on",
        },
    ).content.decode()
    assert "But keep these characters" not in page


def test_ask_ai_is_not_offered_reconcile():
    assert "reconcile:" not in catalogue_text()
