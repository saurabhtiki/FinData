"""Phase 13: add, change and delete rows on the Data screen (screen edits)."""

from decimal import Decimal

import pytest

from findata import edits
from findata import upload as uploads
from findata.models import Upload

from .conftest import col, define, sql
from .test_periodic import RECEIVABLES
from .test_periodic import confirm as confirm_dated
from .test_periodic import send as send_dated
from .test_upload import CHART_CSV, chart_rows, confirm, send, upload_folder  # noqa: F401

pytestmark = pytest.mark.django_db

A1, A2 = {"account_code": "A1"}, {"account_code": "A2"}


def saved_chart(client, chart):
    confirm(client, send(client, chart, CHART_CSV)[0])  # A1 Cash 100, A2 Bank 150000.50


def table_exists(name):
    return sql("SELECT to_regclass(%s)", [f"co_acme.{name}"]) != [(None,)]


def save(draft):
    edits.review(draft)
    uploads.confirm(draft, "tester", delete_ticked=False)
    draft.refresh_from_db()


# ---------- engine ----------


def test_change_add_delete_go_through_preview_confirm_and_undo(acme, chart):
    saved_chart(acme, chart)
    before = chart_rows()
    draft = edits.start_draft(chart, "tester")
    edits.change_row(draft, A1, {"account_name": "Cash box"})
    edits.add_row(
        draft,
        {"account_code": "A3", "account_name": "Petty cash", "group_name": "Assets",
         "opening_balance": Decimal("5.00")},
    )  # fmt: skip
    edits.delete_rows(draft, [A2])
    assert edits.counts(draft) == {"add": 1, "change": 1, "delete": 1}
    edits.review(draft)
    assert (draft.status, draft.added, draft.changed, draft.deleted) == ("preview", 1, 1, 1)
    statuses = sql(
        f"SELECT account_code, _status, _changed FROM co_acme._preview_{draft.id} ORDER BY 1"
    )
    assert statuses == [
        ("A1", "changed", '["account_name"]'),
        ("A2", "deleted", "[]"),
        ("A3", "new", "[]"),
    ]
    uploads.confirm(draft, "tester", delete_ticked=False)
    assert chart_rows() == [
        ("A1", "Cash box", "Assets", Decimal("100.00")),
        ("A3", "Petty cash", "Assets", Decimal("5.00")),
    ]
    assert not table_exists(draft.edits_table) and not table_exists(draft.deletes_table)
    uploads.undo(Upload.objects.get(pk=draft.pk), "tester")
    assert chart_rows() == before


def test_a_change_keeps_other_columns_changed_by_someone_else(acme, chart):
    saved_chart(acme, chart)
    draft = edits.start_draft(chart, "tester")
    edits.change_row(draft, A1, {"account_name": "Cash box"})
    # meanwhile someone uploads a new group for A1
    confirm(acme, send(acme, chart, "Account Code,Account Name,Group\nA1,Cash,Current assets\n")[0])
    save(draft)
    assert chart_rows()[0] == ("A1", "Cash box", "Current assets", Decimal("100.00"))


def test_two_changes_of_one_row_add_up_and_a_delete_replaces_them(acme, chart):
    saved_chart(acme, chart)
    draft = edits.start_draft(chart, "tester")
    edits.change_row(draft, A1, {"account_name": "Cash box"})
    edits.change_row(draft, {"account_code": "a1"}, {"group_name": "Cash"})  # capitals ignored
    assert edits.entries(draft, [A1])[edits.key_match(A1)] == (
        "change",
        {"account_name": "Cash box", "group_name": "Cash"},
    )
    edits.delete_rows(draft, [A1])
    assert edits.entries(draft, [A1])[edits.key_match(A1)] == ("delete", {})


def test_adding_a_key_that_exists_is_refused(acme, chart):
    saved_chart(acme, chart)
    draft = edits.start_draft(chart, "tester")
    with pytest.raises(edits.EditRefused, match="A1 already exists: use Edit instead"):
        edits.add_row(draft, {"account_code": "a1", "account_name": "Again"})


def test_a_used_master_row_cannot_be_deleted_or_get_a_new_key(acme, chart, sales):
    saved_chart(acme, chart)
    confirm(acme, send(acme, sales, "Voucher no,Line no,Voucher date,Account code,Amount\n"
                       "S1,1,01-04-2026,A1,10\n")[0])  # fmt: skip
    draft = edits.start_draft(chart, "tester")
    with pytest.raises(edits.EditRefused, match="“A1” can't be deleted: 1 row\\(s\\) in Sales"):
        edits.delete_rows(draft, [A1])
    with pytest.raises(edits.EditRefused, match="can't get a new key"):
        edits.change_key(draft, A1, {"account_code": "A9", "account_name": "Cash"})
    assert edits.counts(draft) == {"add": 0, "change": 0, "delete": 0}


def test_key_change_is_delete_plus_add(acme, chart):
    saved_chart(acme, chart)
    draft = edits.start_draft(chart, "tester")
    edits.change_key(
        draft, A2,
        {"account_code": "A5", "account_name": "Bank", "group_name": "Assets",
         "opening_balance": Decimal("150000.50")},
    )  # fmt: skip
    save(draft)
    assert (draft.added, draft.deleted) == (1, 1)
    assert [row[0] for row in chart_rows()] == ["A1", "A5"]


def test_a_row_deleted_meanwhile_is_a_problem_with_its_key(acme, chart):
    saved_chart(acme, chart)
    draft = edits.start_draft(chart, "tester")
    edits.change_row(draft, A2, {"account_name": "Bank 2"})
    confirm(acme, send(acme, chart, "Account Code,Account Name\nA1,Cash\n", mode="full_refresh")[0])
    with pytest.raises(uploads.UploadProblems) as caught:
        edits.review(draft)
    (found,) = caught.value.problems
    assert found["text"] == "A2 no longer exists: your change was not used."
    assert found["edit_key"] == '{"account_code": "A2"}'
    edits.forget(draft, A2)
    assert edits.counts(draft)["change"] == 0


def test_set_column_and_editing_during_review_goes_back_to_draft(acme, chart):
    saved_chart(acme, chart)
    draft = edits.start_draft(chart, "tester")
    column = chart.columns.get(name="group_name")
    edits.set_column(draft, [A1, A2], column, "Cash")
    edits.review(draft)
    assert draft.changed == 2
    edits.change_row(draft, A1, {"account_name": "Cash box"})
    draft.refresh_from_db()
    assert draft.status == "draft" and not table_exists(draft.stage_table)
    assert table_exists(draft.edits_table)


def test_discard_drops_the_draft(acme, chart):
    saved_chart(acme, chart)
    draft = edits.start_draft(chart, "tester")
    edits.change_row(draft, A1, {"account_name": "X"})
    edits.discard(draft)
    draft.refresh_from_db()
    assert draft.status == "cancelled" and not table_exists(draft.edits_table)
    assert edits.draft_of(chart, "tester") is None


def test_drafts_are_per_person_and_not_swept(acme, chart):
    saved_chart(acme, chart)
    mine, theirs = edits.start_draft(chart, "me"), edits.start_draft(chart, "you")
    assert mine.id != theirs.id and edits.start_draft(chart, "me").id == mine.id
    Upload.objects.filter(pk=mine.pk).update(created_at="2020-01-01T00:00Z")
    uploads.sweep_stale()
    assert Upload.objects.get(pk=mine.pk).status == "draft"


def test_removed_column_edits_are_dropped_with_a_note(acme, chart):
    saved_chart(acme, chart)
    draft = edits.start_draft(chart, "tester")
    edits.change_row(draft, A1, {"region": "West"})  # as if Region was removed since
    edits.change_row(draft, A2, {"account_name": "Bank 2"})
    notes = edits.review(draft)
    assert notes == ["region no longer exists: 1 edit dropped."]
    assert draft.changed == 1


def test_overwrite_warning_after_full_refresh(acme, chart):
    assert edits.overwrite_warning(chart) == ""
    confirm(acme, send(acme, chart, CHART_CSV, mode="full_refresh")[0])
    assert "Full refresh" in edits.overwrite_warning(chart)


# ---------- screens ----------


def data_page(client, dataset, query="?edit=1"):
    return client.get(f"/findata/{dataset.id}/{query}")


def row_post(client, dataset, form):
    return client.post(f"/findata/{dataset.id}/edits/row/", {"back": "?edit=1", **form})


CHART_FORM = {
    "c_account_code": "A1",
    "c_account_name": "Cash box",
    "c_group_name": "Assets",
    "c_opening_balance": "100.00",
}


def test_data_page_edit_switch_shows_ticks_and_buttons(acme, chart):
    saved_chart(acme, chart)
    plain = data_page(acme, chart, "").content.decode()
    assert "row_tick" not in plain and "Edit rows" in plain
    page = data_page(acme, chart).content.decode()
    assert 'name="row_tick"' in page and "+ Add row" in page and "Set a column" in page
    # one ticked row opens the row form: each tick box carries its Edit form link
    assert "Edit row…" in page and 'data-edit-url="/findata/' in page


def test_edit_form_changes_one_cell_and_the_row_shows_edited(acme, chart):
    saved_chart(acme, chart)
    form = acme.get(f"/findata/{chart.id}/edits/row/?key=%7B%22account_code%22%3A%20%22A1%22%7D")
    assert [f["value"] for f in form.context["fields"]] == ["A1", "Cash", "Assets", "100.00"]
    response = row_post(acme, chart, {"key": '{"account_code": "A1"}', **CHART_FORM})
    assert response.status_code == 204 and response["HX-Redirect"].endswith("?edit=1")
    draft = edits.draft_of(chart, "")
    assert edits.entries(draft, [A1])[edits.key_match(A1)] == (
        "change",
        {"account_name": "Cash box"},
    )
    page = data_page(acme, chart)
    first = page.context["table"].page[0]
    assert (first.edit_action, first.edit_tip) == ("change", "Will be: Account name Cash box")
    assert "1 change not saved" in page.content.decode()


def test_form_errors_are_specific_and_nothing_is_kept(acme, chart):
    saved_chart(acme, chart)
    response = row_post(
        acme,
        chart,
        {**CHART_FORM, "c_account_code": "A7", "c_opening_balance": "12a", "c_account_name": ""},
    )
    errors = {f["name"]: f["error"] for f in response.context["fields"] if f["error"]}
    assert errors == {
        "account_name": "Account name is required.",
        "opening_balance": "“12a” isn't a number (use e.g. 1500.50 or 1,500.50).",
    }
    assert edits.draft_of(chart, "") is None


def test_add_row_and_existing_key_refused(acme, chart):
    saved_chart(acme, chart)
    refused = row_post(acme, chart, CHART_FORM)
    assert refused.context["refused"] == "A1 already exists: use Edit instead."
    added = row_post(acme, chart, {**CHART_FORM, "c_account_code": "A3"})
    assert added.status_code == 204
    assert edits.counts(edits.draft_of(chart, ""))["add"] == 1


def test_key_change_needs_the_tick(acme, chart):
    saved_chart(acme, chart)
    form = {"key": '{"account_code": "A1"}', **CHART_FORM, "c_account_code": "A9"}
    first = row_post(acme, chart, form)
    assert first.context["needs_key_ok"] and "Yes, change the key" in first.content.decode()
    assert row_post(acme, chart, {**form, "key_ok": "yes"}).status_code == 204
    assert edits.counts(edits.draft_of(chart, "")) == {"add": 1, "change": 0, "delete": 1}


def test_linked_column_checks_and_pick_list(acme, chart, sales):
    saved_chart(acme, chart)
    form = {
        "c_voucher_no": "S1",
        "c_line_no": "1",
        "c_voucher_date": "2026-04-01",
        "c_account_code": "a9",
        "c_amount": "10",
    }
    bad = acme.post(f"/findata/{sales.id}/edits/row/", form)
    assert {f["name"]: f["error"] for f in bad.context["fields"]}["account_code"] == (
        "“a9” is not in Chart of Accounts."
    )
    good = acme.post(f"/findata/{sales.id}/edits/row/", {**form, "c_account_code": "a1"})
    assert good.status_code == 204
    draft = edits.draft_of(sales, "")
    (cells,) = sql(f"SELECT cells::text FROM co_acme._edits_{draft.id}")[0]
    assert '"account_code": "A1"' in cells  # the master's spelling
    column = sales.columns.get(name="account_code")
    picks = acme.get(f"/findata/{sales.id}/edits/pick/{column.id}/?c_account_code=bank")
    assert picks.content.decode().strip() == '<option value="A2">A2 · Bank</option>'


def test_bulk_delete_set_column_and_tick_all_matching(acme, chart):
    saved_chart(acme, chart)
    base = {"back": "?edit=1"}
    acme.post(
        f"/findata/{chart.id}/edits/set/",
        {**base, "column": "group_name", "set_group_name": "Cash", "all": "1", "filters": "q=a"},
    )
    draft = edits.draft_of(chart, "")
    assert edits.counts(draft)["change"] == 2
    response = acme.post(
        f"/findata/{chart.id}/edits/delete/",
        {**base, "keys": ['{"account_code": "A2"}']},
        follow=True,
    )
    assert "1 row marked to delete." in response.content.decode()
    assert edits.counts(draft) == {"add": 0, "change": 1, "delete": 1}
    bad = acme.post(
        f"/findata/{chart.id}/edits/set/",
        {
            **base,
            "column": "opening_balance",
            "set_opening_balance": "abc",
            "keys": ['{"account_code": "A1"}'],
        },
        follow=True,
    )
    assert "Opening balance: “abc” isn&#x27;t a number" in bad.content.decode()


def test_review_preview_back_and_confirm(acme, chart):
    saved_chart(acme, chart)
    row_post(acme, chart, {"key": '{"account_code": "A1"}', **CHART_FORM})
    review = acme.post(f"/findata/{chart.id}/edits/review/", {"back": "?edit=1"})
    draft = edits.draft_of(chart, "")
    assert review["Location"] == f"/findata/uploads/{draft.id}/"
    page = acme.get(review["Location"]).content.decode()
    assert "Check your edits" in page and "Back to editing" in page
    assert "Change mapping" not in page
    back = acme.post(f"/findata/uploads/{draft.id}/back-to-editing/")
    assert back["Location"].endswith("?edit=1")
    draft.refresh_from_db()
    assert draft.status == "draft"
    acme.post(f"/findata/{chart.id}/edits/review/")
    done = confirm(acme, draft)
    assert "Saved into Chart of Accounts: 0 new · 1 changed · 0 deleted." in done.content.decode()
    assert chart_rows()[0][1] == "Cash box"
    assert edits.draft_of(chart, "") is None


def test_review_problems_page_and_remove_from_draft(acme, chart):
    saved_chart(acme, chart)
    draft = edits.start_draft(chart, "")
    edits.change_row(draft, A2, {"account_name": "Bank 2"})
    edits.change_row(draft, A1, {"account_name": "Cash 2"})
    sql("DELETE FROM co_acme.chart_of_accounts WHERE account_code = 'A2'")
    response = acme.post(f"/findata/{chart.id}/edits/review/", follow=True)
    assert "A2 no longer exists: your change was not used." in response.content.decode()
    assert "Remove from draft" in response.content.decode()
    removed = acme.post(
        f"/findata/{chart.id}/edits/forget/", {"key": '{"account_code": "A2"}', "to": "problems"}
    )
    assert removed["Location"] == f"/findata/uploads/{draft.id}/"


def test_discard_from_the_bar(acme, chart):
    saved_chart(acme, chart)
    row_post(acme, chart, {"key": '{"account_code": "A1"}', **CHART_FORM})
    response = acme.post(f"/findata/{chart.id}/edits/discard/", {"back": "?edit=1"}, follow=True)
    assert "Your edits were thrown away" in response.content.decode()
    assert edits.draft_of(chart, "") is None


def test_no_upload_permission_means_no_editing(acme, chart, settings):
    saved_chart(acme, chart)
    settings.FINDATA = {**settings.FINDATA, "CAN_UPLOAD": lambda request: False}
    assert "row_tick" not in data_page(acme, chart).content.decode()
    assert row_post(acme, chart, CHART_FORM).status_code == 403


def test_periodic_report_edits_stay_in_the_picked_date(acme):
    report = define("acme", RECEIVABLES)
    confirm_dated(acme, send_dated(acme, report, "Party,Amount\nP1,100\n", as_of="2026-03-31")[0])
    confirm_dated(acme, send_dated(acme, report, "Party,Amount\nP1,90\n", as_of="2026-02-28")[0])
    page = data_page(acme, report, "?edit=1&as_of=2026-03-31")
    assert page.context["can_add"]
    added = acme.post(
        f"/findata/{report.id}/edits/row/",
        {"as_of": "2026-03-31", "c_party": "P2", "c_amount": "5", "c_note": ""},
    )
    assert added.status_code == 204
    draft = edits.draft_of(report, "")
    edits.review(draft)
    assert draft.dates == [
        {"date": "2026-03-31", "rows": 1, "added": 1, "changed": 0, "deleted": 0, "existing": 0}
    ]
    uploads.confirm(draft, "", delete_ticked=False)
    assert sql("SELECT _as_of_date::text, party FROM co_acme.receivables ORDER BY 1, 2") == [
        ("2026-02-28", "P1"),
        ("2026-03-31", "P1"),
        ("2026-03-31", "P2"),
    ]


# ---------- after /code-review ----------

CONTACTS = {
    "name": "Contacts",
    "kind": "master",
    "description": "",
    "columns": [
        col("Code", is_key=True),
        col("Name"),
        col("Email", unique=True),
        col("Seen at", "datetime"),
        col("Qty"),
    ],
}


def saved_contacts(client):
    contacts = define("acme", CONTACTS)
    text = (
        "Code,Name,Email,Seen at,Qty\n"
        "C1,Asha,a@x.in,01-01-2026 10:30:45,5\n"
        "C2,Ravi,r@x.in,01-01-2026 11:00:00,6\n"
    )
    confirm(client, send(client, contacts, text)[0])
    return contacts


def test_editing_one_cell_leaves_the_seconds_of_a_date_time_alone(acme):
    contacts = saved_contacts(acme)
    form = acme.get(f"/findata/{contacts.id}/edits/row/?key=%7B%22code%22%3A%20%22C1%22%7D")
    shown = {f["name"]: f["value"] for f in form.context["fields"]}
    assert shown["seen_at"] == "2026-01-01T10:30"
    posted = {f"c_{name}": value for name, value in shown.items()} | {"c_name": "Asha K"}
    row_post(acme, contacts, {"key": '{"code": "C1"}', **posted})
    draft = edits.draft_of(contacts, "")
    key = {"code": "C1"}
    assert edits.entries(draft, [key])[edits.key_match(key)] == ("change", {"name": "Asha K"})


def test_set_a_column_does_not_undelete_a_row(acme, chart):
    saved_chart(acme, chart)
    draft = edits.start_draft(chart, "")
    edits.delete_rows(draft, [A2])
    edits.set_column(draft, [A1, A2], chart.columns.get(name="group_name"), "Cash")
    assert edits.entries(draft, [A2])[edits.key_match(A2)] == ("delete", {})
    assert edits.counts(draft) == {"add": 0, "change": 1, "delete": 1}


def test_review_problems_name_rows_by_key(acme):
    contacts = saved_contacts(acme)
    draft = edits.start_draft(contacts, "")
    edits.change_row(draft, {"code": "C1"}, {"email": "same@x.in"})
    edits.change_row(draft, {"code": "C2"}, {"email": "same@x.in"})
    with pytest.raises(uploads.UploadProblems) as caught:
        edits.review(draft)
    (found,) = caught.value.problems
    assert found["text"] == "Email “same@x.in” is in rows C1, C2, but it must be unique."
    assert (found["row"], found["key"], found["edit_key"]) == (None, "C1", '{"code": "C1"}')


def test_edits_that_no_longer_fit_a_changed_column_type_are_a_problem(acme):
    contacts = saved_contacts(acme)
    draft = edits.start_draft(contacts, "")
    edits.change_row(draft, {"code": "C1"}, {"seen_at": "not a time"})  # as if Text before
    with pytest.raises(uploads.UploadProblems) as caught:
        edits.review(draft)
    assert "no longer fit their column" in caught.value.problems[0]["text"]


def test_key_with_only_other_capitals_is_refused_with_a_message(acme, chart):
    saved_chart(acme, chart)
    response = row_post(
        acme, chart, {"key": '{"account_code": "A1"}', **CHART_FORM, "c_account_code": "a1"}
    )
    assert "a key can't be changed only in its capitals" in response.context["refused"]


def test_periodic_add_needs_a_readable_as_of_date(acme):
    report = define("acme", RECEIVABLES)
    confirm_dated(acme, send_dated(acme, report, "Party,Amount\nP1,100\n", as_of="2026-03-31")[0])
    response = acme.post(
        f"/findata/{report.id}/edits/row/",
        {"as_of": "31-13-2026", "c_party": "P2", "c_amount": "5"},
    )
    assert response.context["message"] == "The As-of date is missing. Reload the page."
    assert edits.draft_of(report, "") is None
