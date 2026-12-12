"""Phase 31: the NOTIFY hook (new errors, upload saved, upload undone) and /findata/open/."""

import pytest

from findata import notify
from findata.models import Rule, Upload

from .test_rule_autorun import CHART_CSV, FIXED_CSV, NEGATIVE_BALANCE, make_rule
from .test_upload import confirm, send

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def upload_folder(settings, tmp_path):
    settings.FINDATA = {**settings.FINDATA, "UPLOAD_DIR": str(tmp_path)}


@pytest.fixture
def events(settings):
    """The events the host's hook received, in order."""
    received = []
    settings.FINDATA = {**settings.FINDATA, "NOTIFY": received.append}
    return received


def kinds(events):
    return [event["kind"] for event in events]


def test_a_confirmed_upload_with_a_new_error_sends_saved_then_errors(
    acme, chart, events, django_capture_on_commit_callbacks
):
    make_rule(chart, NEGATIVE_BALANCE)
    upload, _ = send(acme, chart, CHART_CSV)
    with django_capture_on_commit_callbacks(execute=True):
        confirm(acme, upload)
    assert kinds(events) == ["upload_saved", "errors_found"]
    saved, errors = events
    assert saved["title"] == f"Chart of Accounts: upload saved by {upload.user or 'someone'}"
    assert saved["message"] == "2 new rows"
    assert errors["title"] == "Chart of Accounts: 1 new error"
    assert errors["message"] == "Negative balance: 1"
    assert errors["counts"] == {"Negative balance": 1}
    assert (errors["company"], errors["dataset_id"], errors["upload_id"]) == (
        "acme",
        chart.id,
        upload.id,
    )
    assert errors["link"] == (
        f"/findata/open/?company=acme&next=%2Ffindata%2F{chart.id}%2Frules%2F"
    )


def test_only_new_errors_are_sent_and_flags_never(
    acme, chart, events, django_capture_on_commit_callbacks
):
    make_rule(chart, NEGATIVE_BALANCE)
    Rule.objects.create(
        company_key="acme", dataset=chart, kind=Rule.FLAG, name="Odd", sql=NEGATIVE_BALANCE
    )
    with django_capture_on_commit_callbacks(execute=True):
        confirm(acme, send(acme, chart, CHART_CSV)[0])
        confirm(acme, send(acme, chart, CHART_CSV)[0])  # same error again: not new
    assert kinds(events) == ["upload_saved", "errors_found", "upload_saved"]
    assert events[1]["counts"] == {"Negative balance": 1}  # the flag isn't counted


def test_undo_sends_undone_and_the_errors_it_brings_back(
    acme, chart, events, django_capture_on_commit_callbacks
):
    make_rule(chart, NEGATIVE_BALANCE)
    confirm(acme, send(acme, chart, CHART_CSV)[0])
    fix, _ = send(acme, chart, FIXED_CSV)
    confirm(acme, fix)
    with django_capture_on_commit_callbacks(execute=True):
        acme.post(f"/findata/uploads/{fix.id}/undo/", follow=True)
    assert kinds(events) == ["upload_undone", "errors_found"]
    fix.refresh_from_db()
    assert events[0]["by"] == fix.undone_by and events[1]["by"] == fix.undone_by
    assert "undone by" in events[0]["title"]


def test_nothing_is_sent_before_the_save_commits(acme, chart, events):
    make_rule(chart, NEGATIVE_BALANCE)
    confirm(acme, send(acme, chart, CHART_CSV)[0])  # test transaction never commits
    assert events == []


def test_screen_edits_never_say_upload_saved(chart, events, django_capture_on_commit_callbacks):
    upload = Upload.objects.create(dataset=chart, user="ravi", mode=Upload.EDITS, added=1)
    with django_capture_on_commit_callbacks(execute=True):
        notify.upload_saved(upload)
    assert events == []


def test_no_hook_means_nothing_happens(acme, chart, django_capture_on_commit_callbacks):
    make_rule(chart, NEGATIVE_BALANCE)
    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        confirm(acme, send(acme, chart, CHART_CSV)[0])
    assert callbacks == [] or not any("_send" in getattr(c, "__qualname__", "") for c in callbacks)


def test_a_failing_hook_does_not_break_the_upload(
    acme, chart, settings, django_capture_on_commit_callbacks
):
    def broken(event):
        raise RuntimeError("mail server down")

    settings.FINDATA = {**settings.FINDATA, "NOTIFY": broken}
    make_rule(chart, NEGATIVE_BALANCE)
    upload, _ = send(acme, chart, CHART_CSV)
    with django_capture_on_commit_callbacks(execute=True):
        page = confirm(acme, upload)
    upload.refresh_from_db()
    assert page.status_code == 200 and upload.status == Upload.DONE


# ---------- /findata/open/ ----------


def test_open_switches_company_and_goes_to_next(client, chart):
    response = client.get(
        "/findata/open/", {"company": "acme", "next": f"/findata/{chart.id}/rules/"}
    )
    assert response.status_code == 302 and response.url == f"/findata/{chart.id}/rules/"
    assert client.session["demo_company"] == "acme"


def test_open_refuses_a_company_the_user_may_not_use(client):
    response = client.get("/findata/open/", {"company": "initech", "next": "/findata/"})
    assert response.status_code == 403
    assert "You no longer have access to INITECH in FinData" in response.content.decode()


@pytest.mark.parametrize(
    "unsafe",
    [
        "https://evil.example/findata/",
        "//evil.example/findata/",
        "/admin/",
        "",
        "/findata/../admin/",
    ],
)
def test_open_only_goes_to_findata_pages(client, unsafe):
    response = client.get("/findata/open/", {"company": "acme", "next": unsafe})
    assert response.status_code == 302 and response.url == "/findata/"


def test_open_without_a_set_company_hook_works_only_on_the_current_company(acme, settings):
    settings.FINDATA = {**settings.FINDATA, "SET_COMPANY": None}
    assert acme.get("/findata/open/", {"company": "acme"}).status_code == 302
    assert acme.get("/findata/open/", {"company": "globex"}).status_code == 403


def test_a_switch_is_said_on_the_page(acme, chart):
    page = acme.get("/findata/open/", {"company": "globex"}, follow=True)
    assert "Now working on Globex Pvt Ltd." in page.content.decode()
    page = acme.get("/findata/open/", {"company": "globex"}, follow=True)
    assert "Now working on" not in page.content.decode()  # already on it: nothing to say


def test_a_notify_setting_that_cant_be_imported_does_not_break_the_upload(
    acme, chart, settings, django_capture_on_commit_callbacks
):
    settings.FINDATA = {**settings.FINDATA, "NOTIFY": "demo.hooks.notfy"}  # a typo
    make_rule(chart, NEGATIVE_BALANCE)
    upload, _ = send(acme, chart, CHART_CSV)
    with django_capture_on_commit_callbacks(execute=True):
        page = confirm(acme, upload)
    upload.refresh_from_db()
    assert page.status_code == 200 and upload.status == Upload.DONE
    assert "Rules re-checked: 1 new error." in page.content.decode()  # rules still ran


def test_undoing_screen_edits_says_nothing(chart, events, django_capture_on_commit_callbacks):
    upload = Upload.objects.create(dataset=chart, user="ravi", mode=Upload.EDITS, undone_by="ravi")
    with django_capture_on_commit_callbacks(execute=True):
        notify.upload_undone(upload)
    assert events == []
