"""Phase 28 part 3: name a table when loading it (files, a database, a web API)."""

import io

import openpyxl
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from findata.transform.engine.template import PipelineTable

from .conftest import SALES, csv_file, store_of
from .test_upload_check import HX, MIXED_CSV, finish, preview, upload_id

pytestmark = pytest.mark.django_db


def two_sheets() -> SimpleUploadedFile:
    book = openpyxl.Workbook()
    book.active.title = "Sheet1"
    book.active.append(["Item", "Amount"])
    book.active.append(["a", 1])
    second = book.create_sheet("Returns")
    second.append(["Item", "Amount"])
    second.append(["b", 2])
    buffer = io.BytesIO()
    book.save(buffer)
    return SimpleUploadedFile("FILE.xlsx", buffer.getvalue())


def load(client, **names):
    """names: name_0_0="Sales" → the name-0-0 box; header rows are the guessed ones."""
    store = store_of(client)
    fields = {"upload_id": upload_id(client)}
    for number, file in enumerate(store.pending_files.files):
        for sheet_number, sheet in enumerate(file.previews):
            fields[f"header-{number}-{sheet_number}"] = sheet.suggested_header or 1
    fields.update({key.replace("_", "-"): value for key, value in names.items()})
    return client.post("/transform/upload/load/", fields, **HX)


# ---------- files ----------


def test_the_preview_has_a_name_box_per_sheet_with_the_usual_name(client):
    page = preview(client, two_sheets()).content.decode()
    assert 'name="name-0-0" value="FILE – Sheet1"' in page
    assert 'name="name-0-1" value="FILE – Returns"' in page
    assert 'maxlength="31"' in page


def test_a_typed_name_is_used(client):
    preview(client, two_sheets())
    response = load(client, name_0_0="Sales", name_0_1="Returns")
    assert response.status_code == 204
    assert list(store_of(client).uploads) == ["Sales", "Returns"]


def test_a_taken_name_is_refused_and_the_files_wait(client):
    client.post("/transform/upload/", {"files": [csv_file("sales.csv", SALES)]})
    preview(client, csv_file("more.csv", SALES))
    shown = load(client, name_0_0="SALES").content.decode()
    assert "A table called “SALES” is already loaded. Pick another name." in shown
    assert list(store_of(client).uploads) == ["sales"]
    assert store_of(client).pending_files is not None  # pick another name, Load again
    assert load(client, name_0_0="Sales April").status_code == 204
    assert list(store_of(client).uploads) == ["sales", "Sales April"]


def test_the_box_starts_with_a_free_name(client):
    client.post("/transform/upload/", {"files": [csv_file("sales.csv", SALES)]})
    page = preview(client, csv_file("sales.csv", SALES)).content.decode()
    assert 'name="name-0-0" value="sales_2"' in page


@pytest.mark.parametrize(
    "names, message",
    [
        ({"name_0_0": "  "}, "Give each table a name"),
        ({"name_0_0": "x" * 32}, "keep table names to 31 characters"),
        ({"name_0_0": "Same", "name_0_1": "same"}, "both be called “same”"),
    ],
)
def test_odd_names_are_refused(client, names, message):
    preview(client, two_sheets())
    assert message in load(client, **names).content.decode()
    assert store_of(client).uploads == {}


def test_the_name_survives_the_odd_values_screen(client):
    preview(client, csv_file("mixed.csv", MIXED_CSV))
    load(client, name_0_0="Bills")
    assert store_of(client).staged is not None  # the fix screen came first
    finish(client)
    assert list(store_of(client).uploads) == ["Bills"]


def test_a_missing_recipe_table_is_suggested(client):
    client.post("/transform/upload/", {"files": [csv_file("other.csv", "a\n1\n")]})
    store = store_of(client)
    store.recipe_tables = [
        PipelineTable(name="Bank", file_name="bank.xlsx", sheet_name="Statement"),
        PipelineTable(name="Sales", file_name="sales.xlsx", sheet_name="Returns"),
    ]
    page = preview(client, two_sheets()).content.decode()
    assert 'name="name-0-1" value="Sales"' in page  # matched by its sheet
    assert 'name="name-0-0" value="Bank"' in page  # else the next one missing


NESTED = '[{"id": 1, "items": [{"sku": "A"}]}, {"id": 2, "items": [{"sku": "B"}]}]'


def test_a_long_json_name_with_lists_is_shortened_not_refused(client):
    preview(client, csv_file("a.csv", "x\n1\n"), json_file("customer_transactions_2025.json"))
    response = load(client, name_1_0="customer_transactions_2025_q1")
    assert response.status_code == 204, response.content
    names = list(store_of(client).uploads)
    assert names[1:] == ["customer_transactions_2025_q1", "customer_transactions_2 – items"]


def test_two_json_files_with_one_name_both_get_a_box(client):
    page = preview(
        client, csv_file("a.csv", "x\n1\n"), json_file("data.json"), json_file("data.json")
    ).content.decode()
    assert 'name="name-1-0" value="data"' in page and 'name="name-2-0" value="data_2"' in page


def test_json_alone_takes_the_missing_recipe_name(client):
    client.post("/transform/upload/", {"files": [csv_file("other.csv", "a\n1\n")]})
    store_of(client).recipe_tables = [PipelineTable(name="Orders", file_name="orders.json")]
    preview(client, json_file("orders_march.json", '[{"id": 1}]'))
    assert "Orders" in store_of(client).uploads


def test_a_name_taken_while_the_fix_screen_was_open_says_upload_again(client):
    preview(client, csv_file("mixed.csv", MIXED_CSV))
    load(client, name_0_0="Bills")
    client.post("/transform/upload/", {"files": [csv_file("Bills.csv", SALES)]})  # another tab
    shown = finish(client).content.decode()
    assert "already loaded. Upload the files again and pick another name." in shown
    assert list(store_of(client).uploads) == ["Bills"]


def json_file(name, text=NESTED):
    return SimpleUploadedFile(name, text.encode(), content_type="application/json")
