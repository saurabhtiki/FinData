"""Phase 14: "Add Row ID" — a row_id that numbers itself, the key when no column is unique."""

import copy
from decimal import Decimal

import pytest

from findata import definition, edits
from findata import upload as uploads
from findata.models import Upload
from findata.schema_builder import SchemaBlocked

from .conftest import CHART, col, define, sql
from .test_upload import confirm, send, upload_folder  # noqa: F401

pytestmark = pytest.mark.django_db

RECO = {
    "name": "Bank reco",
    "kind": "transaction",
    "description": "",
    "has_row_id": True,
    "columns": [col("Account"), col("Entry date", "date"), col("Amount", "decimal")],
}
RECO_CSV = (
    "Account,Entry date,Amount\nHDFC,2026-12-01,500\nHDFC,2026-12-01,500\nSBI,2026-12-02,75\n"
)


def reco_rows():
    return sql("SELECT row_id, account, amount FROM co_acme.bank_reco ORDER BY row_id")


def constraints(table):
    return dict(
        sql(
            "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid = %s::regclass AND contype IN ('p', 'u')",
            [f"co_acme.{table}"],
        )
    )


def problems_of(payload, dataset=None):
    checked = definition.check("acme", copy.deepcopy(payload), dataset)
    return checked.form_errors, checked.row_errors


# ---------- definition rules ----------


def test_row_id_is_the_primary_key_when_nothing_is_ticked_key(db):
    reco = define("acme", RECO)
    found = constraints("bank_reco")
    assert found[f"fd_pk_{reco.id}"] == "PRIMARY KEY (row_id)"
    assert reco.keyed_by_row_id and [c.name for c in reco.key_columns()] == ["row_id"]


def test_with_two_key_columns_row_id_is_an_extra_unique_number(db):
    payload = {
        **RECO,
        "name": "Lines",
        "columns": [col("Voucher no", is_key=True), col("Line no", "integer", is_key=True)],
    }
    lines = define("acme", payload)
    found = constraints("lines")
    assert found[f"fd_pk_{lines.id}"] == "PRIMARY KEY (voucher_no, line_no)"
    assert found[f"fd_rid_{lines.id}"] == "UNIQUE (row_id)"
    assert [c.name for c in lines.key_columns()] == ["voucher_no", "line_no"]


def test_one_key_column_with_row_id_is_refused(db):
    form_errors, _ = problems_of({**CHART, "has_row_id": True})
    assert any("one column is the key" in text for text in form_errors)


def test_no_key_and_no_row_id_points_to_row_id(db):
    form_errors, _ = problems_of({**RECO, "has_row_id": False})
    assert any("tick Add Row ID" in text for text in form_errors)


def test_a_column_named_row_id_is_refused(db):
    payload = {**RECO, "columns": RECO["columns"] + [col("Row ID", "integer")]}
    _, row_errors = problems_of(payload)
    assert "Row ID's own column" in row_errors[3][0]


def test_turning_row_id_on_numbers_the_saved_rows(acme):
    payload = {
        **RECO,
        "has_row_id": False,
        "name": "Lines",
        "columns": [col("Voucher no", is_key=True), col("Line no", "integer", is_key=True)],
    }
    lines = define("acme", payload)
    confirm(acme, send(acme, lines, "Voucher no,Line no\nS1,1\nS1,2\n")[0])
    lines = define("acme", {**definition.payload_of(lines), "has_row_id": True}, lines)
    assert sql("SELECT row_id FROM co_acme.lines ORDER BY row_id") == [(1,), (2,)]


def test_key_changed_to_one_column_on_a_row_id_table_is_refused(db):
    reco = define("acme", RECO)
    payload = definition.payload_of(reco)
    payload["columns"][0]["is_key"] = True
    form_errors, _ = problems_of(payload, reco)
    assert any("This table has a Row ID. Keep 2+ key columns" in text for text in form_errors)


def test_two_key_columns_added_later_keep_every_row_id(acme):
    reco = define("acme", {**RECO, "columns": [col("Account"), col("Ref")]})
    confirm(acme, send(acme, reco, "Account,Ref\nHDFC,1\nSBI,2\n")[0])
    payload = definition.payload_of(reco)
    for column in payload["columns"]:
        column["is_key"] = True
    reco = define("acme", payload, reco)
    assert sql("SELECT row_id, account FROM co_acme.bank_reco ORDER BY 1") == [
        (1, "HDFC"),
        (2, "SBI"),
    ]
    found = constraints("bank_reco")
    assert found[f"fd_pk_{reco.id}"] == "PRIMARY KEY (account, ref)"
    assert found[f"fd_rid_{reco.id}"] == "UNIQUE (row_id)"


def test_removing_row_id_with_no_key_is_refused(db):
    reco = define("acme", RECO)
    form_errors, _ = problems_of({**definition.payload_of(reco), "has_row_id": False}, reco)
    assert any("tick Add Row ID" in text for text in form_errors)


def test_two_key_columns_that_repeat_are_refused_with_rows_kept(acme):
    reco = define("acme", RECO)
    confirm(acme, send(acme, reco, RECO_CSV)[0])
    payload = definition.payload_of(reco)
    payload["columns"][0]["is_key"] = payload["columns"][1]["is_key"] = True
    checked = definition.check("acme", payload, reco)
    with pytest.raises(SchemaBlocked):
        definition.save("acme", checked, reco)
    assert len(reco_rows()) == 3


# ---------- uploads ----------


def test_every_file_row_is_added_and_a_second_upload_warns_of_repeats(acme):
    reco = define("acme", RECO)
    upload, _ = send(acme, reco, RECO_CSV)
    assert (upload.added, upload.changed, upload.repeated) == (3, 0, 0)
    confirm(acme, upload)
    assert reco_rows() == [
        (1, "HDFC", Decimal("500.00")),
        (2, "HDFC", Decimal("500.00")),
        (3, "SBI", Decimal("75.00")),
    ]
    again, _ = send(acme, reco, RECO_CSV)
    assert (again.added, again.repeated) == (3, 3)
    page = acme.get(f"/findata/uploads/{again.id}/")
    assert "look exactly like rows already saved" in page.content.decode()
    confirm(acme, again)
    assert len(reco_rows()) == 6
    uploads.undo(Upload.objects.get(pk=again.pk), "tester")
    assert [row[0] for row in reco_rows()] == [1, 2, 3]


def test_full_refresh_gives_new_numbers_and_warns(acme):
    reco = define("acme", RECO)
    confirm(acme, send(acme, reco, RECO_CSV)[0])
    upload, _ = send(acme, reco, "Account,Entry date,Amount\nICICI,2026-12-03,9\n", "full_refresh")
    assert (upload.added, upload.deleted) == (1, 3)
    page = acme.get(f"/findata/uploads/{upload.id}/")
    assert "Row IDs will change" in page.content.decode()
    confirm(acme, upload, delete_ok="yes")
    assert reco_rows() == [(4, "ICICI", Decimal("9.00"))]
    uploads.undo(Upload.objects.get(pk=upload.pk), "tester")
    assert [row[0] for row in reco_rows()] == [1, 2, 3]  # put back with their own numbers


def test_with_a_key_an_update_keeps_the_row_id(acme):
    payload = {
        **RECO,
        "name": "Lines",
        "columns": [
            col("Voucher no", is_key=True),
            col("Line no", "integer", is_key=True),
            col("Amount", "decimal"),
        ],
    }
    lines = define("acme", payload)
    confirm(acme, send(acme, lines, "Voucher no,Line no,Amount\nS1,1,10\nS1,2,20\n")[0])
    confirm(acme, send(acme, lines, "Voucher no,Line no,Amount\nS1,2,25\nS2,1,5\n")[0])
    assert sql("SELECT row_id, voucher_no, line_no, amount FROM co_acme.lines ORDER BY 1") == [
        (1, "S1", 1, Decimal("10.00")),
        (2, "S1", 2, Decimal("25.00")),
        (3, "S2", 1, Decimal("5.00")),
    ]


# ---------- screen edits and browse ----------


def test_screen_edits_find_rows_by_row_id(acme):
    reco = define("acme", RECO)
    confirm(acme, send(acme, reco, RECO_CSV)[0])
    draft = edits.start_draft(reco, "tester")
    edits.change_row(draft, {"row_id": 1}, {"amount": Decimal("450.00")})
    edits.delete_rows(draft, [{"row_id": 2}])
    edits.add_row(draft, {"account": "AXIS", "entry_date": None, "amount": Decimal("1.00")})
    edits.add_row(draft, {"account": "AXIS", "entry_date": None, "amount": Decimal("1.00")})
    assert edits.counts(draft) == {"add": 2, "change": 1, "delete": 1}
    edits.review(draft)
    assert (draft.added, draft.changed, draft.deleted) == (2, 1, 1)
    uploads.confirm(draft, "tester", delete_ticked=False)
    assert reco_rows() == [
        (1, "HDFC", Decimal("450.00")),
        (3, "SBI", Decimal("75.00")),
        (4, "AXIS", Decimal("1.00")),
        (5, "AXIS", Decimal("1.00")),
    ]
    uploads.undo(Upload.objects.get(pk=draft.pk), "tester")
    assert [row[:2] for row in reco_rows()] == [(1, "HDFC"), (2, "HDFC"), (3, "SBI")]


def test_edit_form_changes_a_row_by_row_id(acme):
    reco = define("acme", RECO)
    confirm(acme, send(acme, reco, RECO_CSV)[0])
    response = acme.post(
        f"/findata/{reco.id}/edits/row/",
        {
            "key": '{"row_id": 3}',
            "c_account": "SBI",
            "c_entry_date": "2026-12-02",
            "c_amount": "80",
        },
    )
    assert response.status_code == 204, response.content
    draft = edits.draft_of(reco, "")
    assert edits.counts(draft) == {"add": 0, "change": 1, "delete": 0}


def test_data_screen_shows_row_id_and_history(acme):
    reco = define("acme", RECO)
    confirm(acme, send(acme, reco, RECO_CSV)[0])
    page = acme.get(f"/findata/{reco.id}/")
    assert page.status_code == 200
    body = page.content.decode()
    assert "Row ID" in body
    history = acme.get(f"/findata/{reco.id}/row-history/", {"key": '{"row_id": 2}'})
    assert history.status_code == 200


def test_row_id_can_be_removed_when_two_key_columns_stay(acme):
    payload = {
        **RECO,
        "name": "Lines",
        "columns": [col("Voucher no", is_key=True), col("Line no", "integer", is_key=True)],
    }
    lines = define("acme", payload)
    confirm(acme, send(acme, lines, "Voucher no,Line no\nS1,1\n")[0])
    lines = define("acme", {**definition.payload_of(lines), "has_row_id": False}, lines)
    assert sql("SELECT * FROM co_acme.lines")[0][:2] == ("S1", 1)
    assert f"fd_rid_{lines.id}" not in constraints("lines")


def test_row_ids_follow_file_order_and_are_logged_for_new_keyed_rows(acme):
    payload = {
        **RECO,
        "name": "Lines",
        "columns": [col("Voucher no", is_key=True), col("Line no", "integer", is_key=True)],
    }
    lines = define("acme", payload)
    upload, _ = send(acme, lines, "Voucher no,Line no\nS9,1\nS1,1\nS5,1\n")
    confirm(acme, upload)
    assert sql("SELECT row_id, voucher_no FROM co_acme.lines ORDER BY 1") == [
        (1, "S9"),
        (2, "S1"),
        (3, "S5"),
    ]
    logged = sql(
        "SELECT (new->>'row_id')::int FROM co_acme._changes WHERE upload_id = %s ORDER BY 1",
        [upload.id],
    )
    assert logged == [(1,), (2,), (3,)]


def test_preview_shows_row_id_of_changed_and_deleted_rows(acme):
    reco = define("acme", RECO)
    confirm(acme, send(acme, reco, RECO_CSV)[0])
    draft = edits.start_draft(reco, "tester")
    edits.change_row(draft, {"row_id": 1}, {"amount": Decimal("1.00")})
    edits.delete_rows(draft, [{"row_id": 3}])
    edits.review(draft)
    assert sql(f"SELECT row_id, _status FROM co_acme._preview_{draft.id} ORDER BY 1") == [
        (1, "changed"),
        (3, "deleted"),
    ]
    page = acme.get(f"/findata/uploads/{draft.id}/", {"only_changed": "1", "view": "all"})
    assert page.status_code == 200
    assert "Row ID" in page.content.decode()


def test_review_problems_tell_new_rows_apart(acme):
    reco = define("acme", {**RECO, "columns": RECO["columns"] + [col("Ref", unique=True)]})
    draft = edits.start_draft(reco, "tester")
    for _ in range(2):
        edits.add_row(draft, {"account": "A", "entry_date": None, "amount": None, "ref": "R1"})
    with pytest.raises(uploads.UploadProblems) as error:
        edits.review(draft)
    assert "New row 1, New row 2" in error.value.problems[0]["text"]
