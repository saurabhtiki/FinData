"""A pick-list on an ordinary dataset column: only its choices are taken, on screen and from files."""

import pytest

from findata import definition, edits, template_file, values
from findata.schema_builder import SchemaBlocked

from .conftest import col, define, sql
from .test_edits import save
from .test_upload import confirm, send, upload_folder  # noqa: F401

pytestmark = pytest.mark.django_db
HEAD = "Bill no,Status\n"


def payload(choices="Paid, Disputed, paid", kind="choice"):
    return {
        "name": "Bills",
        "kind": "master",
        "description": "",
        "columns": [col("Bill no", is_key=True), col("Status", kind, choices=choices)],
    }


@pytest.fixture
def bills(db):
    return define("acme", payload())


def rows():
    return sql("SELECT bill_no, status FROM co_acme.bills ORDER BY 1")


def changed(dataset, choices, kind="choice"):
    """The saved definition again with another list."""
    again = definition.payload_of(dataset)
    again["columns"][1].update(data_type=kind, choices=choices)
    return define("acme", again, dataset)


def test_the_list_is_kept_and_shown(acme, bills):
    column = bills.columns.get(name="status")
    assert (column.data_type, column.choices) == ("text", ["Paid", "Disputed"])
    assert column.type_label == "Pick-list (Paid, Disputed)"
    assert definition.payload_of(bills)["columns"][1]["data_type"] == "choice"
    assert template_file.build_template(bills)
    page = acme.get(f"/findata/{bills.pk}/edit/").content.decode()
    assert '"label": "Pick-list"' in page and "Choices, with a comma" in page


def test_a_list_needs_choices():
    checked = definition.check("acme", payload(""))
    assert "Type the choices" in checked.row_errors[1][0]


def test_only_choices_are_taken(bills):
    column = bills.columns.get(name="status")
    assert values.convert(" paid ", column) == "Paid" and values.convert("", column) is None
    with pytest.raises(values.BadValue, match="isn't in the list"):
        values.convert("Late", column)


def test_a_file_with_another_value_is_refused(acme, bills):
    upload, page = send(acme, bills, HEAD + "B1,paid\nB2,Late\n")
    assert "isn&#x27;t in the list" in page.content.decode() or "isn't in the list" in str(
        upload.problems
    )
    confirm(acme, send(acme, bills, HEAD + "B1,paid\nB2,\n")[0])
    assert rows() == [("B1", "Paid"), ("B2", None)]


def test_picked_from_a_list_on_screen(acme, bills):
    confirm(acme, send(acme, bills, HEAD + "B1,Paid\n")[0])
    page = acme.get(f"/findata/{bills.pk}/edits/row/", {"key": '{"bill_no": "B1"}'})
    assert "<option selected>Paid</option><option>Disputed</option>" in page.content.decode()
    shown = acme.get(f"/findata/{bills.pk}/")
    assert "Disputed" in shown.content.decode()  # the filter is a list too
    draft = edits.start_draft(bills, "tester")
    edits.change_row(draft, {"bill_no": "B1"}, {"status": "Disputed"})
    save(draft)
    assert rows() == [("B1", "Disputed")]


def test_a_list_must_fit_the_saved_rows(acme, bills):
    confirm(acme, send(acme, bills, HEAD + "B1,Paid\nB2,Disputed\n")[0])
    with pytest.raises(SchemaBlocked) as blocked:
        changed(bills, "Paid, Legal")
    assert "1 row(s) have a value that isn't in the list, e.g. “Disputed”" in str(
        blocked.value.problems
    )
    changed(bills, "PAID, Disputed, Legal")  # another spelling is fine
    assert bills.columns.get(name="status").choices == ["PAID", "Disputed", "Legal"]
    changed(bills, "", "text")
    assert bills.columns.get(name="status").choices == []
