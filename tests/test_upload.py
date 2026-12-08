import copy
import io
from datetime import date
from decimal import Decimal

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from openpyxl import Workbook

from findata import definition, mapping, values
from findata import upload as uploads
from findata.models import DatasetColumn, Upload
from findata.schema_builder import ColumnSpec, SchemaBlocked

from .conftest import col, define, sql

pytestmark = pytest.mark.django_db

CHART_CSV = 'Account Code,Account Name,Group,Opening Balance\nA1,Cash,Assets,100\nA2,Bank,Assets,"1,50,000.50"\n'


@pytest.fixture(autouse=True)
def upload_folder(settings, tmp_path):
    settings.FINDATA = {**settings.FINDATA, "UPLOAD_DIR": str(tmp_path)}


def send(client, dataset, text, mode="add_update", name="data.csv", override=None, odd="reject"):
    """Upload a CSV through the screens; returns (upload, response of the mapping POST).
    If the page asks about odd cells (N/A, -), it is answered with `odd` and sent again."""
    response = client.post(
        f"/findata/{dataset.id}/upload/", {"file": SimpleUploadedFile(name, text.encode())}
    )
    assert response.status_code == 302, response.content
    upload = Upload.objects.latest("id")
    page = client.get(f"/findata/uploads/{upload.id}/map/")
    headers = page.context["headers_json"]
    chosen = dict(zip(headers, page.context["chosen_json"], strict=True))
    chosen.update(override or {})
    form = {f"map_{index}": chosen[header] for index, header in enumerate(headers)}
    form.update(mode=mode, sheet=page.context["sheet"].label)
    response = client.post(f"/findata/uploads/{upload.id}/map/", form)
    if response.status_code == 200 and response.context["odd"]:
        form.update({f"odd_{item['name']}": odd for item in response.context["odd"]})
        response = client.post(f"/findata/uploads/{upload.id}/map/", form)
    upload.refresh_from_db()
    return upload, response


def confirm(client, upload, **extra):
    return client.post(f"/findata/uploads/{upload.id}/confirm/", extra, follow=True)


def chart_rows():
    return sql(
        "SELECT account_code, account_name, group_name, opening_balance "
        "FROM co_acme.chart_of_accounts ORDER BY 1"
    )


def texts(upload):
    return " | ".join(item["text"] for item in upload.problems)


# ---------- values ----------


def spec(data_type, places=2):
    return ColumnSpec(1, "x", "X", data_type, places, False, False, False, None)


@pytest.mark.parametrize(
    "cell, data_type, expected",
    [
        ("1,50,000.50", "decimal", Decimal("150000.50")),
        (1500.5, "decimal", Decimal("1500.50")),
        ("12", "integer", 12),
        (12.0, "integer", 12),
        ("01-04-2026", "date", date(2026, 4, 1)),
        ("2026-04-01", "date", date(2026, 4, 1)),
        ("Y", "boolean", True),
        ("0", "boolean", False),
        (1001, "text", "1001"),
        ("  Cash ", "text", "Cash"),
        ("", "text", None),
    ],
)
def test_values_convert(cell, data_type, expected):
    assert values.convert(cell, spec(data_type)) == expected


@pytest.mark.parametrize(
    "cell, data_type, message",
    [
        ("abc", "decimal", "isn't a number"),
        ("1,5", "decimal", "isn't a number"),  # a decimal comma is not read as 15
        (1e30, "decimal", "is too large"),
        ("12.5", "integer", "has decimals"),
        ("31-31-2026", "date", "isn't a date"),
        ("maybe", "boolean", "isn't Yes / No"),
    ],
)
def test_values_explain_bad_cells(cell, data_type, message):
    with pytest.raises(values.BadValue, match=message):
        values.convert(cell, spec(data_type))


# ---------- mapping ----------


def test_mapping_guess_exact_close_and_remembered(chart):
    guessed = mapping.guess(chart, ["ACCOUNT CODE", "Acount Name", "ledg_grp", "Notes"])
    assert guessed == {
        "ACCOUNT CODE": "account_code",
        "Acount Name": "account_name",
        "ledg_grp": "",
        "Notes": "",
    }
    mapping.remember(chart, {"ledg_grp": "group_name", "Notes": ""})
    chart.refresh_from_db()
    assert mapping.guess(chart, ["ledg_grp", "Notes"]) == {"ledg_grp": "group_name", "Notes": ""}


def test_mapping_needs_required_columns(chart):
    found = mapping.problems(chart, {"Code": "account_code", "Other": ""})
    assert len(found) == 1
    assert found[0].startswith("Account name is required but isn't in this file.")
    twice = mapping.problems(chart, {"a": "account_code", "b": "account_code", "c": "account_name"})
    assert "picked for 2 file columns" in twice[0]


def test_remembering_a_mapping_does_not_count_as_a_definition_change(chart):
    before = chart.updated_at
    mapping.remember(chart, {"x": ""})
    chart.refresh_from_db()
    assert chart.updated_at == before


# ---------- add / update ----------


def test_add_update_preview_confirm_and_history(acme, chart):
    upload, response = send(acme, chart, CHART_CSV)
    assert response.status_code == 302 and upload.status == Upload.PREVIEW
    assert (upload.added, upload.changed, upload.deleted) == (2, 0, 0)
    page = acme.get(f"/findata/uploads/{upload.id}/")
    assert "Check before saving" in page.content.decode()
    assert [(row.status, row.account_code) for row in page.context["table"].page] == [
        ("new", "A1"),
        ("new", "A2"),
    ]
    assert chart_rows() == []  # nothing saved before confirm

    confirm(acme, upload)
    assert chart_rows() == [
        ("A1", "Cash", "Assets", Decimal("100.00")),
        ("A2", "Bank", "Assets", Decimal("150000.50")),
    ]
    upload.refresh_from_db()
    assert upload.status == Upload.DONE
    assert "data.csv" in acme.get(f"/findata/{chart.id}/history/").content.decode()
    assert sql("SELECT to_regclass(%s)", [f"co_acme._stage_{upload.id}"]) == [(None,)]

    second, _ = send(acme, chart, "Account Code,Account Name\nA1,Cash in hand\nA3,Petty cash\n")
    assert (second.added, second.changed, second.unchanged) == (1, 1, 0)
    changed = acme.get(f"/findata/uploads/{second.id}/").context["table"].page  # opens on Changed
    cell = {cell["name"]: cell for cell in changed[0].cells}["account_name"]
    assert (cell["kind"], cell["old"], cell["text"]) == ("changed", "Cash", "Cash in hand")
    confirm(acme, second)
    # Group and Opening balance weren't in the file: saved rows keep them.
    assert chart_rows()[0] == ("A1", "Cash in hand", "Assets", Decimal("100.00"))
    assert chart_rows()[2] == ("A3", "Petty cash", None, None)


def test_keys_ignore_capitals_and_keep_the_saved_spelling(acme, chart):
    confirm(acme, send(acme, chart, CHART_CSV)[0])
    upload, _ = send(acme, chart, "Account Code,Account Name\na1,Cash renamed\n")
    assert (upload.added, upload.changed) == (0, 1)
    confirm(acme, upload)
    assert chart_rows()[0][:2] == ("A1", "Cash renamed")


def test_look_alike_keys_in_one_file_are_refused(acme, chart):
    upload, response = send(acme, chart, "Account Code,Account Name\nab,One\nAB,Two\n")
    assert response.url == f"/findata/uploads/{upload.id}/problems/"
    assert "Key “ab” is in rows 2, 3" in texts(upload) or "Key “AB” is in rows 2, 3" in texts(
        upload
    )
    page = acme.get(response.url).content.decode()
    assert "can't be saved yet" in page


def test_bad_cells_and_blank_keys_are_listed_with_rows(acme, chart):
    upload, _ = send(
        acme, chart, "Account Code,Account Name,Opening Balance\nA1,Cash,abc\n,Bank,5\nA3,,1\n"
    )
    found = texts(upload)
    assert "Opening balance: “abc” isn't a number" in found
    assert "Account code is blank, but it's required." in found
    assert [item["row"] for item in upload.problems] == [2, 3, 4]
    excel = acme.get(f"/findata/uploads/{upload.id}/problems.xlsx")
    assert excel["Content-Disposition"].endswith('_problems.xlsx"')


def test_missing_required_column_blocks_at_mapping(acme, chart):
    upload, response = send(acme, chart, "Account Code,Group\nA1,Assets\n")
    assert response.status_code == 400
    assert "Account name is required but isn't in this file" in response.context["problems"][0]
    assert upload.status == Upload.MAPPING


# ---------- links ----------


def test_links_match_without_capitals_and_use_the_master_spelling(acme, sales):
    chart = sales.columns.get(name="account_code").references
    confirm(acme, send(acme, chart, CHART_CSV)[0])
    text = "Voucher No,Line No,Voucher Date,Account Code,Amount\nS1,1,01-04-2026,a1,500\n"
    confirm(acme, send(acme, sales, text)[0])
    assert sql("SELECT account_code, voucher_date FROM co_acme.sales") == [("A1", date(2026, 4, 1))]

    bad, _ = send(
        acme,
        sales,
        "Voucher No,Line No,Voucher Date,Account Code,Amount\n"
        "S2,1,01-04-2026,A1,abc\nS2,2,01-04-2026,4010,5\n",
    )
    # Bad cells and broken links are listed together, in row order.
    assert [item["row"] for item in bad.problems] == [2, 3]
    assert (
        "Account code “4010” is not in Chart of Accounts. Upload Chart of Accounts first."
        in texts(bad)
    )


def test_full_refresh_cannot_delete_a_row_that_is_still_used(acme, sales):
    chart = sales.columns.get(name="account_code").references
    confirm(acme, send(acme, chart, CHART_CSV)[0])
    confirm(
        acme,
        send(acme, sales, "Voucher No,Line No,Voucher Date,Account Code\nS1,1,01-04-2026,A2\n")[0],
    )
    upload, _ = send(acme, chart, "Account Code,Account Name\nA1,Cash\n", mode="full_refresh")
    assert "“A2” isn't in the file, so Full refresh would delete it, but Sales uses it" in texts(
        upload
    )


# ---------- full refresh ----------


def test_full_refresh_deleting_most_rows_needs_the_tick(acme, chart):
    confirm(acme, send(acme, chart, CHART_CSV + "A3,Petty,Assets,1\n")[0])
    upload, _ = send(acme, chart, "Account Code,Account Name\nA1,Cash\n", mode="full_refresh")
    assert (upload.deleted, upload.existing) == (2, 3)
    assert upload.needs_delete_tick
    response = confirm(acme, upload)
    assert "Tick “Yes, delete 2 rows”" in response.content.decode()
    assert len(chart_rows()) == 3
    confirm(acme, upload, delete_ok="yes")
    assert [row[0] for row in chart_rows()] == ["A1"]


# ---------- change log and undo ----------


def test_change_log_and_undo_put_everything_back(acme, chart):
    confirm(acme, send(acme, chart, CHART_CSV)[0])
    before = chart_rows()
    upload, _ = send(
        acme, chart, "Account Code,Account Name\nA1,Cash new\nA9,New one\n", mode="full_refresh"
    )
    confirm(acme, upload, delete_ok="yes")
    log = sql(
        "SELECT action, key->>'account_code' FROM co_acme._changes WHERE upload_id = %s ORDER BY 1",
        [upload.id],
    )
    assert log == [("added", "A9"), ("changed", "A1"), ("deleted", "A2")]

    page = acme.get(f"/findata/uploads/{upload.id}/undo/")
    assert page.context["problems"] == []
    acme.post(f"/findata/uploads/{upload.id}/undo/")
    assert chart_rows() == before
    upload.refresh_from_db()
    assert upload.status == Upload.UNDONE


def test_only_the_latest_upload_can_be_undone(acme, chart):
    first = send(acme, chart, CHART_CSV)[0]
    confirm(acme, first)
    confirm(acme, send(acme, chart, "Account Code,Account Name\nA5,Five\n")[0])
    first.refresh_from_db()
    assert "Only the latest upload" in uploads.undo_problems(first)[0]


def test_undo_is_blocked_after_a_definition_change(acme, chart):
    upload = send(acme, chart, CHART_CSV)[0]
    confirm(acme, upload)
    payload = definition.payload_of(chart)
    payload["columns"].append(col("Notes"))
    define("acme", payload, chart)
    upload.refresh_from_db()
    assert "definition was changed" in uploads.undo_problems(upload)[0]


def test_undo_is_blocked_when_another_dataset_uses_added_rows(acme, sales):
    chart = sales.columns.get(name="account_code").references
    upload = send(acme, chart, CHART_CSV)[0]
    confirm(acme, upload)
    confirm(
        acme,
        send(acme, sales, "Voucher No,Line No,Voucher Date,Account Code\nS1,1,01-04-2026,A1\n")[0],
    )
    upload.refresh_from_db()
    assert "Sales now uses rows this upload added (e.g. “A1”" in uploads.undo_problems(upload)[0]


# ---------- safety ----------


def test_preview_is_refused_when_data_changed_since(acme, chart):
    first = send(acme, chart, CHART_CSV)[0]
    second = send(acme, chart, "Account Code,Account Name\nB1,Other\n")[0]
    confirm(acme, first)
    response = confirm(acme, second)
    assert "was changed by another upload after this preview" in response.content.decode()
    assert len(chart_rows()) == 2
    # Back at the mapping, so one click gives a fresh preview.
    second.refresh_from_db()
    assert second.status == Upload.MAPPING
    assert response.redirect_chain[-1][0] == f"/findata/uploads/{second.id}/map/"


def test_older_tables_get_the_capitals_rule_at_their_first_upload(acme, chart):
    sql(f"DROP INDEX co_acme.fd_ci_pk_{chart.id}")
    sql(
        "INSERT INTO co_acme.chart_of_accounts (account_code, account_name) "
        "VALUES ('ab', 'x'), ('AB', 'y')"
    )
    upload, _ = send(acme, chart, CHART_CSV)
    assert "differ only in capitals" in texts(upload)
    sql("DELETE FROM co_acme.chart_of_accounts WHERE account_code = 'AB'")
    upload, _ = send(acme, chart, CHART_CSV)
    assert upload.status == Upload.PREVIEW
    assert sql(
        "SELECT count(*) FROM pg_indexes WHERE indexname = %s", [f"fd_ci_pk_{chart.id}"]
    ) == [(1,)]


def test_cancel_leaves_nothing_behind(acme, chart):
    upload = send(acme, chart, CHART_CSV)[0]
    acme.post(f"/findata/uploads/{upload.id}/cancel/")
    upload.refresh_from_db()
    assert upload.status == Upload.CANCELLED
    assert not uploads.file_path(upload).exists()
    assert sql("SELECT to_regclass(%s)", [f"co_acme._stage_{upload.id}"]) == [(None,)]


def test_back_from_preview_keeps_the_file(acme, chart):
    upload = send(acme, chart, CHART_CSV)[0]
    assert acme.get(f"/findata/uploads/{upload.id}/map/").status_code == 200
    upload.refresh_from_db()
    assert upload.status == Upload.MAPPING and uploads.file_path(upload).exists()


def test_other_company_cannot_touch_an_upload(client, acme, chart):
    upload = send(acme, chart, CHART_CSV)[0]
    session = acme.session
    session["demo_company"] = "globex"
    session.save()
    assert acme.get(f"/findata/uploads/{upload.id}/").status_code == 404
    assert acme.post(f"/findata/uploads/{upload.id}/confirm/").status_code == 404


def test_upload_permission_hook(acme, chart, settings):
    confirm(acme, send(acme, chart, CHART_CSV)[0])
    settings.FINDATA = {**settings.FINDATA, "CAN_UPLOAD": lambda request: False}
    response = acme.get(f"/findata/{chart.id}/upload/")
    assert response.status_code == 403
    assert b"upload or undo" in response.content
    history = acme.get(f"/findata/{chart.id}/history/")
    assert not any(row["can_undo"] for row in history.context["table"].page)


def test_unique_column_ignores_capitals_in_the_definition_check(chart):
    sql(
        "INSERT INTO co_acme.chart_of_accounts (account_code, account_name) "
        "VALUES ('1', 'Cash'), ('2', 'CASH')"
    )
    payload = definition.payload_of(chart)
    payload["columns"][1]["unique"] = True
    checked = definition.check("acme", copy.deepcopy(payload), chart)
    with pytest.raises(
        SchemaBlocked, match="Account name. has values that differ only in capitals"
    ):
        definition.save("acme", checked, chart)


def test_database_refuses_look_alike_keys(chart):
    sql("INSERT INTO co_acme.chart_of_accounts (account_code, account_name) VALUES ('ab', 'x')")
    with pytest.raises(Exception, match="fd_ci_pk"):
        sql("INSERT INTO co_acme.chart_of_accounts (account_code, account_name) VALUES ('AB', 'y')")


def test_deleting_a_dataset_clears_its_change_log(acme, chart):
    confirm(acme, send(acme, chart, CHART_CSV)[0])
    acme.post(f"/findata/{chart.id}/delete/")
    assert sql("SELECT count(*) FROM co_acme._changes") == [(0,)]


def test_types_match_column_choices():
    assert set(values.CONVERTERS) == {value for value, _ in DatasetColumn.TYPE_CHOICES}


def test_text_codes_stay_as_typed(acme, chart):
    upload, _ = send(acme, chart, "Account Code,Account Name,Opening Balance\n1.10,Cash,1500.5\n")
    confirm(acme, upload)
    assert chart_rows() == [("1.10", "Cash", None, Decimal("1500.50"))]


def test_problem_rows_are_the_rows_in_the_excel_sheet(acme, chart):
    workbook = Workbook()
    sheet = workbook.active
    for row in ([], ["Account Code", "Account Name"], ["A1", "Cash"], [], ["A2", ""]):
        sheet.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    response = acme.post(
        f"/findata/{chart.id}/upload/", {"file": SimpleUploadedFile("c.xlsx", buffer.getvalue())}
    )
    upload = Upload.objects.latest("id")
    assert response.url.endswith("/rows/")
    map_url = f"/findata/uploads/{upload.id}/map/"
    page = acme.get(map_url)
    form = {f"map_{i}": name for i, name in enumerate(page.context["chosen_json"])}
    form.update(mode="add_update", sheet=page.context["sheet"].label)
    acme.post(map_url, form)
    upload.refresh_from_db()
    assert upload.problems == [
        {"row": 5, "text": "Account name is blank, but it's required.", "key": "A2"}
    ]


# ---------- the "Check rows" step ----------

TITLED_CSV = (
    "Acme Ltd\nChart of accounts\n\n"
    "Account Code,Account Name,Opening Balance\nA1,Cash,10\nA2,Bank,20\nTotal,,30\n"
)


def _post_csv(client, dataset, text, name="titled.csv"):
    client.post(f"/findata/{dataset.id}/upload/", {"file": SimpleUploadedFile(name, text.encode())})
    return Upload.objects.latest("id")


def test_csv_upload_goes_to_the_rows_step(acme, chart):
    upload = _post_csv(acme, chart, TITLED_CSV)
    page = acme.get(f"/findata/uploads/{upload.id}/rows/")
    assert page.status_code == 200
    assert (
        page.context["shown"][0]["header"] == 3
    )  # findata.core's guess; blank rows are not counted


def test_header_row_and_bottom_rows_are_used(acme, chart):
    upload = _post_csv(acme, chart, TITLED_CSV)
    response = acme.post(f"/findata/uploads/{upload.id}/rows/", {"header_0": "3", "bottom_0": "1"})
    assert response.status_code == 302 and response.url.endswith("/map/")
    upload.refresh_from_db()
    assert upload.header_rows == {"titled.csv": 3} and upload.skip_bottoms == {"titled.csv": 1}
    page = acme.get(response.url)
    assert page.context["headers_json"] == ["Account Code", "Account Name", "Opening Balance"]
    assert page.context["sheet"].row_count == 2


@pytest.mark.parametrize("header,bottom", [("0", "0"), ("x", "0"), ("3", "-1"), ("99", "0")])
def test_bad_row_numbers_show_a_message(acme, chart, header, bottom):
    upload = _post_csv(acme, chart, TITLED_CSV)
    response = acme.post(
        f"/findata/uploads/{upload.id}/rows/", {"header_0": header, "bottom_0": bottom}
    )
    assert response.status_code == 400
    assert response.context["errors"]
    upload.refresh_from_db()
    assert upload.header_rows == {}


def test_excel_sheets_have_their_own_header_row(acme, chart):
    workbook = Workbook()
    first = workbook.active
    first.title = "Titled"
    for row in (["Report"], ["Account Code", "Account Name"], ["A1", "Cash"], ["Total", ""]):
        first.append(row)
    second = workbook.create_sheet("Plain")
    for row in (["Account Code", "Account Name"], ["B1", "Bank"]):
        second.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    acme.post(
        f"/findata/{chart.id}/upload/", {"file": SimpleUploadedFile("c.xlsx", buffer.getvalue())}
    )
    upload = Upload.objects.latest("id")
    response = acme.post(
        f"/findata/uploads/{upload.id}/rows/",
        {"header_0": "2", "bottom_0": "1", "header_1": "1", "bottom_1": "0"},
    )
    assert response.status_code == 302
    upload.refresh_from_db()
    assert upload.header_rows == {"Titled": 2, "Plain": 1}
    assert upload.skip_bottoms == {"Titled": 1, "Plain": 0}


def test_json_skips_the_rows_step(acme, chart):
    response = acme.post(
        f"/findata/{chart.id}/upload/",
        {"file": SimpleUploadedFile("c.json", b'[{"Account Code": "A1", "Account Name": "Cash"}]')},
    )
    assert response.url.endswith("/map/")


# ---------- odd cells (N/A, -, nil in a number column) ----------

ODD_CSV = (
    "Account Code,Account Name,Opening Balance\n"
    "A1,Cash,100\nA2,Bank,N/A\nA3,Loan,-\nA4,Fund,N/A\nA5,Stock,7\n"
    "A6,Tax,5\nA7,Rent,6\nA8,Pay,9\n"
)


def _balances():
    return sql("SELECT account_code, opening_balance FROM co_acme.chart_of_accounts ORDER BY 1")


def test_odd_cells_are_listed_with_counts_before_anything_is_saved(acme, chart):
    acme.post(
        f"/findata/{chart.id}/upload/", {"file": SimpleUploadedFile("o.csv", ODD_CSV.encode())}
    )
    fresh = Upload.objects.latest("id")
    page = acme.get(f"/findata/uploads/{fresh.id}/map/")
    form = {f"map_{i}": v for i, v in enumerate(page.context["chosen_json"])}
    form.update(mode="add_update", sheet=page.context["sheet"].label)
    asked = acme.post(f"/findata/uploads/{fresh.id}/map/", form)
    assert asked.status_code == 200
    (item,) = asked.context["odd"]
    assert item["label"] == "Opening balance" and item["values"] == [("N/A", 2), ("-", 1)]
    assert item["can_zero"] is True
    assert b"N/A" in asked.content
    fresh.refresh_from_db()
    assert fresh.status == Upload.MAPPING


def test_reject_keeps_todays_row_problems(acme, chart):
    upload, _ = send(acme, chart, ODD_CSV, odd="reject")
    assert "“N/A” isn't a number" in texts(upload)
    assert upload.status == Upload.MAPPING


def test_odd_cells_can_become_blank(acme, chart):
    upload, response = send(acme, chart, ODD_CSV, odd="blank")
    assert response.status_code == 302 and upload.status == Upload.PREVIEW
    assert upload.odd_choices == {"opening_balance": "blank"}
    confirm(acme, upload)
    assert _balances() == [
        ("A1", 100),
        ("A2", None),
        ("A3", None),
        ("A4", None),
        ("A5", 7),
        ("A6", 5),
        ("A7", 6),
        ("A8", 9),
    ]


def test_odd_cells_can_become_zero(acme, chart):
    upload, _ = send(acme, chart, ODD_CSV, odd="zero")
    confirm(acme, upload)
    assert [row[1] for row in _balances()] == [100, 0, 0, 0, 7, 5, 6, 9]


def test_a_mostly_odd_column_is_not_offered_a_fix(acme, chart):
    text = "Account Code,Account Name,Opening Balance\nA1,Cash,abc\nA2,Bank,N/A\nA3,Loan,5\n"
    upload, _ = send(acme, chart, text, odd="blank")
    assert "isn't a number" in texts(upload)  # 2 of 3 are odd: probably the wrong column


def test_blank_in_a_required_date_column_is_still_a_problem(acme, chart):
    sales = define("acme", {**__import__("tests.conftest", fromlist=["x"]).sales_payload(chart.id)})
    lines = "".join(f"V{n},1,0{n}-04-2026,,{n}\n" for n in range(1, 8))
    text = "Voucher no,Line no,Voucher date,Account code,Amount\n" + lines + "V8,1,N/A,,1\n"
    upload, _ = send(acme, sales, text, odd="blank")
    assert "is blank, but it's required" in texts(upload)
    assert upload.status == Upload.MAPPING
    assert len(upload.problems) == 1  # listed once, not twice


# ---------- Phase 11: the row picker and odd values remember last time ----------


def test_check_rows_shows_the_row_picker(acme, chart):
    upload = _post_csv(acme, chart, TITLED_CSV)
    html = acme.get(f"/findata/uploads/{upload.id}/rows/").content.decode()
    assert "Click to use row 3 as the column names" in html
    assert 'name="header_0"' in html and 'name="bottom_0"' in html
    assert "Which row has your headers?" not in html  # the typed box is gone


def test_the_next_upload_starts_on_last_uploads_rows(acme, chart):
    first = _post_csv(acme, chart, TITLED_CSV)
    acme.post(f"/findata/uploads/{first.id}/rows/", {"header_0": "3", "bottom_0": "1"})
    chart.refresh_from_db()
    assert chart.remembered_rows == {"(csv)": [3, 1]}
    second = _post_csv(acme, chart, TITLED_CSV, name="next_month.csv")  # a new name each month
    page = acme.get(f"/findata/uploads/{second.id}/rows/")
    entry = page.context["shown"][0]
    assert (entry["header"], entry["bottom"]) == (3, 1)
    assert "header: 3, skip: 1" in page.content.decode()


def test_odd_values_use_the_badge_look_and_preselect_last_time(acme, chart):
    upload, _ = send(acme, chart, ODD_CSV, odd="zero")
    chart.refresh_from_db()
    assert chart.remembered_odd == {"opening_balance": "zero"}
    acme.post(f"/findata/uploads/{upload.id}/cancel/")
    acme.post(
        f"/findata/{chart.id}/upload/", {"file": SimpleUploadedFile("o.csv", ODD_CSV.encode())}
    )
    fresh = Upload.objects.latest("id")
    page = acme.get(f"/findata/uploads/{fresh.id}/map/")
    form = {f"map_{i}": v for i, v in enumerate(page.context["chosen_json"])}
    form.update(mode="add_update", sheet=page.context["sheet"].label)
    asked = acme.post(f"/findata/uploads/{fresh.id}/map/", form)
    (item,) = asked.context["odd"]
    assert item["block"]["picked"] == "zero"  # still asked, last answer ticked
    html = asked.content.decode()
    assert "×2" in html and 'value="zero" checked' in html
    assert "Leave as they are (rows refused)" in html
