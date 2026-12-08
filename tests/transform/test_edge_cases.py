"""Edge cases: odd files, steps that hit strange data, big / bad recipes, stray requests."""

import io
import json

import openpyxl
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from tests.transform.conftest import csv_file, store_of

pytestmark = pytest.mark.django_db


def upload(client, *files):
    return client.post("/transform/upload/", {"files": list(files)}, follow=True)


def add(client, data):
    return client.post("/transform/step/save/", data)


def calc(source, new_column, expression):
    return {
        "operation": "add_calculated_column",
        "in_source": source,
        "p_new_column": new_column,
        "p_expression": expression,
        "p_decimals": "",
        "output_mode": "in_place",
    }


def xlsx_file(name, sheets: dict[str, list[list]]) -> SimpleUploadedFile:
    workbook = openpyxl.Workbook()
    workbook.remove(workbook.active)
    for title, rows in sheets.items():
        sheet = workbook.create_sheet(title)
        for row in rows:
            sheet.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return SimpleUploadedFile(name, buffer.getvalue())


# ---------- A · uploads ----------


def test_1_empty_file_is_refused_with_its_name(client):
    page = upload(client, csv_file("blank.csv", "")).content.decode()
    assert "blank.csv:" in page
    assert store_of(client).uploads == {}


def test_2_headers_only_is_refused_with_a_reason(client):
    page = upload(client, csv_file("empty.csv", "Name,Sales\n")).content.decode()
    assert "empty.csv: The file has a header row but no data rows" in page
    assert store_of(client).uploads == {}


def test_3_same_file_twice_keeps_both(client):
    upload(client, csv_file("sales.csv", "A\n1\n"))
    upload(client, csv_file("sales.csv", "A\n2\n"))
    uploads = store_of(client).uploads
    assert len(uploads) == 2
    assert sorted(t.frame["A"].iloc[0] for t in uploads.values()) == [1, 2]


def test_4_duplicate_headers_are_refused_with_the_column_named(client):
    page = upload(client, csv_file("dup.csv", "Sales,Sales,\n1,2,3\n")).content.decode()
    assert "dup.csv:" in page and "used twice" in page and "Sales" in page
    assert store_of(client).uploads == {}


def test_5_picture_is_refused_with_its_name(client):
    picture = SimpleUploadedFile("photo.png", b"\x89PNG\r\n\x1a\n" + b"\0" * 20)
    page = upload(client, picture).content.decode()
    assert "photo.png: Only CSV, XLSX" in page


def test_6_csv_renamed_to_xlsx_gets_a_plain_message(client):
    response = upload(client, csv_file("fake.xlsx", "A,B\n1,2\n"))
    assert response.status_code == 200
    assert "fake.xlsx:" in response.content.decode()
    assert store_of(client).uploads == {}


def test_7_hindi_and_emoji_survive_preview_and_download(client):
    upload(client, csv_file("names.csv", "नाम,Mood\nअमित,😀\n"))
    assert "अमित" in client.get("/transform/?table=names").content.decode()
    data = json.loads(client.get("/transform/download/?format=json&tables=names").content)
    assert data["names"] == [{"नाम": "अमित", "Mood": "😀"}]
    workbook = openpyxl.load_workbook(
        io.BytesIO(client.get("/transform/download/?format=xlsx&tables=names").content)
    )
    assert workbook["names"]["A2"].value == "अमित"


def test_8_excel_with_an_empty_sheet(client):
    book = xlsx_file("months.xlsx", {"Jan": [["Item", "Qty"], ["Pen", 3]], "Feb": []})
    response = upload(client, book)
    assert response.status_code == 200
    uploads = store_of(client).uploads
    assert len(uploads) == 1  # the empty Feb sheet is skipped, Jan is kept
    assert next(iter(uploads.values())).frame["Qty"].tolist() == [3]


# ---------- B · steps ----------


@pytest.fixture
def numbers(client):
    upload(
        client,
        csv_file(
            "orders.csv",
            "Order,Customer ID,Unit Price (₹),Sales,Qty\n"
            "O1,C1,10,100,4\nO2,,20,50,0\nO3,,30,30,2\n",
        ),
        csv_file("people.csv", "Customer ID,Name\nC1,Asha\n,Nobody\n,Nobody2\n"),
    )
    return client


def test_9_divide_by_zero_gives_a_blank(numbers):
    response = add(numbers, calc("orders", "Per unit", "[Sales] / [Qty]"))
    assert response.status_code == 204, response.content.decode()
    values = store_of(numbers).result["orders"].frame["Per unit"].tolist()
    assert values[0] == 25
    assert values[1] is None or values[1] != values[1]  # blank / NaN, not inf
    assert values[2] == 15


def test_10_unknown_column_in_a_formula_is_refused(numbers):
    response = add(numbers, calc("orders", "X", "[Salez] * 2"))
    assert response.status_code == 200
    assert "Salez" in response.content.decode()
    assert store_of(numbers).steps == []


def test_11_column_name_with_spaces_and_brackets(numbers):
    response = add(numbers, calc("orders", "Double", "[Unit Price (₹)] * 2"))
    assert response.status_code == 204, response.content.decode()
    assert store_of(numbers).result["orders"].frame["Double"].tolist() == [20, 40, 60]


def test_12_filter_that_removes_every_row_still_works_after(numbers):
    response = add(
        numbers,
        {
            "operation": "filter_rows",
            "in_source": "orders",
            "p_conditions__column": ["Sales"],
            "p_conditions__comparison": ["is greater than"],
            "p_conditions__value": ["1000000"],
            "p_conditions__value2": [""],
            "output_mode": "in_place",
        },
    )
    assert response.status_code == 204, response.content.decode()
    assert len(store_of(numbers).result["orders"].frame) == 0
    assert add(numbers, calc("orders", "Twice", "[Sales] * 2")).status_code == 204
    assert numbers.get("/transform/?table=orders").status_code == 200
    data = json.loads(numbers.get("/transform/download/?format=json&tables=orders").content)
    assert data["orders"] == []


def test_13_blank_join_keys_do_not_match_each_other(numbers):
    response = add(
        numbers,
        {
            "operation": "merge",
            "in_left": "orders",
            "in_right": "people",
            "p_left_on": ["Customer ID"],
            "p_join_type": "keep all rows from the left table",
            "output_mode": "new",
            "output_name": "joined",
        },
    )
    assert response.status_code == 204, response.content.decode()
    joined = store_of(numbers).result["joined"].frame
    assert len(joined) == 3  # no row multiplied by the blank keys
    assert joined["Name"].tolist()[0] == "Asha"
    assert joined["Name"].isna().tolist()[1:] == [True, True]


def test_13b_blank_lookup_keys_find_nothing(numbers):
    response = add(
        numbers,
        {
            "operation": "lookup",
            "in_source": "orders",
            "in_lookup_table": "people",
            "p_source_key": "Customer ID",
            "p_bring_columns": ["Name"],
            "output_mode": "in_place",
        },
    )
    assert response.status_code == 204, response.content.decode()
    names = store_of(numbers).result["orders"].frame["Name"]
    assert names.tolist()[0] == "Asha" and names.isna().tolist()[1:] == [True, True]


def test_13c_full_join_keeps_blank_key_rows_from_both_sides(numbers):
    add(
        numbers,
        {
            "operation": "merge",
            "in_left": "orders",
            "in_right": "people",
            "p_left_on": ["Customer ID"],
            "p_join_type": "keep all rows from both",
            "output_mode": "new",
            "output_name": "everything",
        },
    )
    joined = store_of(numbers).result["everything"].frame
    assert len(joined) == 5  # 1 match + 2 blank orders + 2 blank people, none paired
    assert "__blank_key__" not in joined.columns


def test_14_undo_with_no_steps_is_harmless(numbers):
    response = numbers.post("/transform/step/undo/")
    assert response.status_code in (200, 204, 302)
    assert store_of(numbers).steps == [] and "orders" in store_of(numbers).result


def test_15_new_table_cannot_take_an_existing_name(numbers):
    before = store_of(numbers).result["people"].frame.copy()
    add(
        numbers,
        {
            "operation": "filter_rows",
            "in_source": "orders",
            "p_conditions__column": ["Sales"],
            "p_conditions__comparison": ["is greater than"],
            "p_conditions__value": ["40"],
            "p_conditions__value2": [""],
            "output_mode": "new",
            "output_name": "people",
        },
    )
    store = store_of(numbers)
    assert store.uploads["people"].frame.equals(before)  # the upload itself is untouched
    people = store.table("people").frame
    assert people.equals(before) or len(store.steps) == 0


# ---------- C · recipes ----------


def test_16_a_60_step_recipe_saves_and_loads(numbers):
    for number in range(1, 61):
        assert (
            add(numbers, calc("orders", f"Col {number}", f"[Sales] + {number}")).status_code == 204
        )
    recipe = numbers.post("/transform/recipe/save/", {"name": "Big"}).content
    assert len(recipe) < 512 * 1024  # well under the default limit
    numbers.post("/transform/steps/clear/")
    page = numbers.post(
        "/transform/recipe/load/",
        {"recipe": csv_file("Big.recipe.json", recipe.decode())},
        follow=True,
    ).content.decode()
    assert "applied: 60 step(s)" in page
    assert store_of(numbers).result["orders"].frame["Col 60"].tolist() == [160, 110, 90]


def test_16b_recipe_over_the_limit_is_refused(numbers):
    huge = '{"steps": [], "pad": "' + "x" * (513 * 1024) + '"}'
    page = numbers.post(
        "/transform/recipe/load/", {"recipe": csv_file("huge.json", huge)}, follow=True
    ).content.decode()
    assert "must be under 512 KB" in page


def test_17_recipe_with_a_bad_step_gets_a_clear_message(numbers):
    add(numbers, calc("orders", "Twice", "[Sales] * 2"))
    recipe = json.loads(numbers.post("/transform/recipe/save/", {"name": "R"}).content)
    numbers.post("/transform/steps/clear/")

    bad_operation = json.loads(json.dumps(recipe))
    bad_operation["steps"][0]["operation"] = "hack"
    response = numbers.post(
        "/transform/recipe/load/",
        {"recipe": csv_file("r.json", json.dumps(bad_operation))},
        follow=True,
    )
    assert response.status_code == 200
    assert store_of(numbers).steps == []

    missing_param = json.loads(json.dumps(recipe))
    missing_param["steps"][0]["params"] = {}
    response = numbers.post(
        "/transform/recipe/load/",
        {"recipe": csv_file("r.json", json.dumps(missing_param))},
        follow=True,
    )
    assert response.status_code == 200
    page = response.content.decode()
    assert "Traceback" not in page


def test_18_recipe_before_any_upload(client):
    page = client.post(
        "/transform/recipe/load/", {"recipe": csv_file("r.json", '{"steps": []}')}, follow=True
    ).content.decode()
    assert "Upload your data files first" in page


# ---------- D · downloads and session ----------


def test_19_download_a_table_that_does_not_exist(numbers):
    response = numbers.get("/transform/download/?format=xlsx&tables=nope", follow=True)
    assert "Some of those tables are gone" in response.content.decode()


@pytest.mark.parametrize(
    "method, url, data",
    [
        ("get", "/transform/download/?format=xlsx&tables=x", None),
        ("post", "/transform/step/save/", calc("x", "Y", "1")),
        ("post", "/transform/step/undo/", {}),
        ("post", "/transform/steps/clear/", {}),
        ("post", "/transform/table/remove/", {"name": "x"}),
        ("post", "/transform/recipe/save/", {"name": "r"}),
        ("post", "/transform/formula/check/", {"in_source": "x", "p_expression": "1"}),
        ("get", "/transform/step/form/?operation=add_calculated_column", None),
        ("get", "/transform/table/profile/?table=x", None),
    ],
)
def test_20_pages_with_no_session_never_crash(client, method, url, data):
    response = (
        getattr(client, method)(url, data) if data is not None else getattr(client, method)(url)
    )
    assert response.status_code < 500
