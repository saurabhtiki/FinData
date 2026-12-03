"""Phase 12: the preview lists every row with its status, colours and old → new values."""

import pytest
from django.utils import timezone

from findata import upload as uploads
from findata.models import Dataset, Upload

from .conftest import sql
from .test_upload import CHART_CSV, confirm, send, upload_folder  # noqa: F401 (fixture)

pytestmark = pytest.mark.django_db


def preview(client, upload, query=""):
    return client.get(f"/findata/uploads/{upload.id}/{query}")


def rows(page):
    return [(row.status, row.account_code) for row in page.context["table"].page]


def cells(row):
    return {cell["name"]: cell for cell in row.cells}


def buttons(page):
    return {link["key"]: link["count"] for link in page.context["view_links"]}


def preview_table_exists(upload):
    return sql("SELECT to_regclass(%s)", [f"co_acme._preview_{upload.id}"]) != [(None,)]


def saved_chart(client, chart):
    confirm(client, send(client, chart, CHART_CSV)[0])  # A1 Cash, A2 Bank


def test_add_update_shows_kept_rows_and_marks_columns_not_in_the_file(acme, chart):
    saved_chart(acme, chart)
    upload, _ = send(acme, chart, "Account Code,Account Name\nA1,Cash in hand\nA3,Petty cash\n")
    page = preview(acme, upload)
    assert page.context["table"].params["view"] == "changed"  # opens on Changed
    assert buttons(page) == {"all": 3, "new": 1, "changed": 1, "unchanged": 0, "kept": 1}
    every = preview(acme, upload, "?view=all")
    assert rows(every) == [("changed", "A1"), ("new", "A3"), ("kept", "A2")]
    changed_row = every.context["table"].page[0]
    assert cells(changed_row)["account_name"]["tip"] == "was Cash, now Cash in hand"
    # Group isn't in the file: the saved value shows, marked, and stays
    assert (cells(changed_row)["group_name"]["kind"], cells(changed_row)["group_name"]["text"]) == (
        "unfilled",
        "Assets",
    )
    assert "Not in file (kept)" in every.content.decode()
    assert "Deleted" not in [link["label"] for link in every.context["view_links"]]


def test_full_refresh_shows_deleted_rows(acme, chart):
    saved_chart(acme, chart)
    upload, _ = send(acme, chart, CHART_CSV.replace("A2,Bank", "A9,Bank"), mode="full_refresh")
    page = preview(acme, upload, "?view=all")
    assert rows(page) == [("unchanged", "A1"), ("new", "A9"), ("deleted", "A2")]
    assert "kept" not in buttons(page) and buttons(page)["deleted"] == 1


def test_only_changed_columns_keeps_status_and_the_key(acme, chart):
    saved_chart(acme, chart)
    upload, _ = send(acme, chart, CHART_CSV.replace("Cash", "Cash box"))
    page = preview(acme, upload, "?only_changed=1")
    assert [column.label for column in page.context["table"].columns] == [
        "Status",
        "Account code",
        "Account name",
    ]
    assert [column.label for column in preview(acme, upload).context["table"].columns][-1] == (
        "Opening balance"
    )


def test_search_finds_new_values_not_old_ones(acme, chart):
    saved_chart(acme, chart)
    upload, _ = send(acme, chart, CHART_CSV.replace("Cash", "Mumbai"))
    assert rows(preview(acme, upload, "?view=all&q=mumbai")) == [("changed", "A1")]
    assert rows(preview(acme, upload, "?view=all&q=cash")) == []


def test_nothing_to_update_still_lists_the_rows_and_has_no_confirm(acme, chart):
    saved_chart(acme, chart)
    upload, _ = send(acme, chart, CHART_CSV)
    page = preview(acme, upload)
    assert page.context["table"].params["view"] == "all"
    assert rows(page) == [("unchanged", "A1"), ("unchanged", "A2")]
    text = page.content.decode()
    assert "Nothing to update" in text and "/confirm/" not in text.split("formaction")[-1]


def test_csv_has_status_first_and_old_to_new(acme, chart):
    saved_chart(acme, chart)
    upload, _ = send(acme, chart, CHART_CSV.replace("Cash", "Cash box"))
    response = preview(acme, upload, "?view=all&export=csv")
    lines = b"".join(response.streaming_content).decode("utf-8-sig").splitlines()
    assert lines[0].startswith("Status,Account code,Account name")
    assert lines[1].startswith("Changed,A1,Cash → Cash box,")
    assert lines[2].startswith("Unchanged,A2,Bank,")


def test_a_click_inside_the_table_sends_the_buttons_too(acme, chart):
    upload, _ = send(acme, chart, CHART_CSV)
    response = acme.get(
        f"/findata/uploads/{upload.id}/?view=all&sort=account_name",
        headers={"HX-Request": "true", "HX-Target": "findata-preview"},
    )
    text = response.content.decode()
    assert 'hx-swap-oob="true"' in text and "Check before saving" not in text


def test_every_row_is_paged_not_only_the_first_2000(acme, chart):
    lines = "".join(f"B{number:05},Name {number}\n" for number in range(5_200))
    upload, _ = send(acme, chart, "Account Code,Account Name\n" + lines)
    page = preview(acme, upload, "?page=104")
    assert page.context["table"].page.paginator.count == 5_200
    assert rows(page)[-1] == ("new", "B05199")
    csv_lines = b"".join(preview(acme, upload, "?export=csv").streaming_content).splitlines()
    assert len(csv_lines) == 5_201


def test_preview_table_goes_with_confirm_cancel_and_back_to_mapping(acme, chart):
    upload, _ = send(acme, chart, CHART_CSV)
    assert preview_table_exists(upload)
    confirm(acme, upload)
    assert not preview_table_exists(upload)

    cancelled, _ = send(acme, chart, CHART_CSV.replace("Cash", "Cash box"))
    acme.post(f"/findata/uploads/{cancelled.id}/cancel/")
    assert not preview_table_exists(cancelled)

    reopened, _ = send(acme, chart, CHART_CSV.replace("Cash", "Cash box"))
    uploads.reopen(reopened)
    assert not preview_table_exists(reopened)


def test_an_out_of_date_preview_goes_back_to_the_mapping(acme, chart):
    upload, _ = send(acme, chart, CHART_CSV)
    Dataset.objects.filter(pk=chart.pk).update(updated_at=timezone.now())
    response = preview(acme, upload)
    assert response.url == f"/findata/uploads/{upload.id}/map/"
    upload.refresh_from_db()
    assert upload.status == Upload.MAPPING and not preview_table_exists(upload)


def test_a_key_shows_the_saved_spelling(acme, chart):
    saved_chart(acme, chart)
    upload, _ = send(acme, chart, CHART_CSV.replace("A1,", "a1,"))
    assert rows(preview(acme, upload, "?view=all"))[0] == ("unchanged", "A1")


def test_a_preview_goes_back_to_the_mapping_when_another_upload_was_saved(acme, chart):
    saved_chart(acme, chart)
    first, _ = send(acme, chart, CHART_CSV.replace("Cash", "Cash box"))
    confirm(acme, send(acme, chart, CHART_CSV.replace("Bank", "Bank 2"))[0])
    response = acme.get(f"/findata/uploads/{first.id}/", follow=True)
    assert response.redirect_chain[0][0] == f"/findata/uploads/{first.id}/map/"
    assert "changed by another upload" in response.content.decode()
