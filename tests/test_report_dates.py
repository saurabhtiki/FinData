"""Phase 23: report dates — delete many dates at once (one history line, one Undo)."""

import pytest

from findata import upload as uploads
from findata.models import Dataset, Upload

from .conftest import col, define
from .test_periodic import FEB, MARCH, RECEIVABLES, D, confirm, report, saved, send  # noqa: F401

JAN = "Party,Amount\nP1,80\n"


@pytest.fixture
def three_dates(acme, report):  # noqa: F811
    for text, day in ((JAN, "2026-01-31"), (FEB, "2026-02-28"), (MARCH, "2026-03-31")):
        confirm(acme, send(acme, report, text, as_of=day)[0])
    return report


def days_saved():
    return sorted({row[0] for row in saved()})


# ---------- delete many dates ----------


@pytest.mark.django_db
def test_confirm_page_lists_the_ticked_dates_and_rows(acme, three_dates):
    url = f"/findata/{three_dates.id}/dates/remove/?day=2026-03-31&day=2026-01-31"
    page = acme.get(url)
    assert page.status_code == 200
    text = page.content.decode()
    assert "Remove 2 dates from Receivables?" in text
    assert "<strong>4</strong> rows" in text  # 1 (Jan) + 3 (Mar)
    assert text.index("31-01-2026") < text.index("31-03-2026")  # oldest first
    assert days_saved() == ["2026-01-31", "2026-02-28", "2026-03-31"]  # nothing removed yet


@pytest.mark.django_db
def test_delete_two_of_three_dates_is_one_history_line_and_one_undo(acme, three_dates):
    response = acme.post(
        f"/findata/{three_dates.id}/dates/remove/",
        {"day": ["2026-01-31", "2026-03-31"], "confirmed": "yes"},
        follow=True,
    )
    assert "Removed 2 dates from Receivables (4 rows)" in response.content.decode()
    assert days_saved() == ["2026-02-28"]
    removal = Upload.objects.latest("id")
    assert removal.mode == Upload.REMOVE_DATE
    assert removal.file_name == "Removed 2 dates (31-01-2026, 31-03-2026)"
    assert (removal.deleted, removal.as_of_date) == (4, None)
    assert [item["date"] for item in removal.dates] == ["2026-01-31", "2026-03-31"]
    assert Upload.objects.filter(mode=Upload.REMOVE_DATE).count() == 1
    history = acme.get(f"/findata/{three_dates.id}/history/").content.decode()
    assert "Removed 2 dates (31-01-2026, 31-03-2026)" in history and "Remove dates" in history

    acme.post(f"/findata/uploads/{removal.id}/undo/")
    assert days_saved() == ["2026-01-31", "2026-02-28", "2026-03-31"]
    assert len(saved()) == 6


@pytest.mark.django_db
def test_a_date_with_no_rows_stops_the_whole_delete(acme, three_dates):
    with pytest.raises(uploads.UploadProblems) as error:
        uploads.remove_dates(three_dates, [D("2026-01-31"), D("2026-04-30")], "ravi")
    assert "no rows for 30-04-2026" in error.value.problems[0]["text"]
    assert len(days_saved()) == 3  # all or nothing: January is still there
    page = acme.get(f"/findata/{three_dates.id}/dates/remove/?day=2026-04-30")
    assert "has no rows for 30-04-2026" in page.content.decode()
    assert b"Remove 0 rows" not in page.content


@pytest.mark.django_db
def test_no_ticked_or_bad_dates_are_refused(acme, three_dates):
    url = f"/findata/{three_dates.id}/dates/remove/"
    response = acme.post(url, {}, follow=True)
    assert "Tick at least one date" in response.content.decode()
    response = acme.post(url, {"day": "soon", "confirmed": "yes"}, follow=True)
    assert "could not be read" in response.content.decode()
    assert len(days_saved()) == 3


@pytest.mark.django_db
def test_single_remove_still_works_and_long_names_are_cut(acme, three_dates):
    acme.post(f"/findata/{three_dates.id}/dates/2026-02-28/remove/")
    removal = Upload.objects.latest("id")
    assert (removal.file_name, removal.as_of_date) == ("Removed 28-02-2026", D("2026-02-28"))
    days = [D("2026-01-01").replace(day=n) for n in range(1, 8)]
    assert uploads.removed_name(days) == (
        "Removed 7 dates (01-01-2026, 02-01-2026, 03-01-2026, 04-01-2026, 05-01-2026 … and 2 more)"
    )


@pytest.mark.django_db
def test_needs_upload_permission(acme, three_dates, settings):
    settings.FINDATA = {**settings.FINDATA, "CAN_UPLOAD": lambda request: False}
    url = f"/findata/{three_dates.id}/dates/remove/"
    assert acme.post(url, {"day": "2026-01-31", "confirmed": "yes"}).status_code == 403
    assert len(days_saved()) == 3
    page = acme.get(f"/findata/{three_dates.id}/dates/")
    assert b"Delete ticked" not in page.content and b'name="day_tick"' not in page.content


@pytest.mark.django_db
def test_not_a_periodic_report_is_404(acme):
    master = define(
        "acme", {"name": "Parties", "kind": "master", "description": "",
                 "columns": [col("Party", is_key=True)]}
    )  # fmt: skip
    assert acme.get(f"/findata/{master.id}/dates/remove/?day=2026-01-31").status_code == 404
    assert Dataset.objects.count() == 1


@pytest.mark.django_db
def test_dates_page_has_tick_boxes_and_the_delete_bar(acme, three_dates):
    page = acme.get(f"/findata/{three_dates.id}/dates/").content.decode()
    assert page.count('name="day_tick"') == 3
    assert "Tick all on this page" in page and "Delete ticked" in page


@pytest.mark.django_db
def test_the_ticked_dates_come_by_post_and_need_confirming(acme, three_dates):
    """The Dates page sends the ticks by POST (hundreds don't fit in a web address): that
    shows the confirm page; only its own button (confirmed=yes) removes anything."""
    url = f"/findata/{three_dates.id}/dates/remove/"
    many = [f"2026-01-{n:02d}" for n in range(1, 32)] * 20  # repeats count once
    page = acme.post(url, {"day": many})
    assert page.status_code == 200
    assert "Remove 31 dates from Receivables?" in page.content.decode()
    page = acme.post(url, {"day": ["2026-01-31", "2026-02-28"]})
    assert 'name="confirmed" value="yes"' in page.content.decode()
    assert len(days_saved()) == 3  # nothing removed without confirming
