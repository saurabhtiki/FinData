"""Phase 33: tasks for periodic reports (hooks TASK_PEOPLE, MAKE_TASK, UPDATE_TASK) and the
standalone late notice."""

from datetime import date

import pytest
from django.core.exceptions import ValidationError
from django.core.management import call_command

from findata import tasks
from findata.models import Dataset, DueTask, Upload

from .test_periodic import FEB, MARCH, confirm, send

pytestmark = pytest.mark.django_db

D = date.fromisoformat
MONTH_END = {"type": "monthly", "every": 1, "day": "end", "start": "2026-01-31"}
WEEKLY_MON = {"type": "weekly", "every": 1, "weekdays": [0], "start": "2026-01-05"}


@pytest.fixture(autouse=True)
def upload_folder(settings, tmp_path):
    settings.FINDATA = {**settings.FINDATA, "UPLOAD_DIR": str(tmp_path)}


@pytest.fixture(autouse=True)
def frozen_today(monkeypatch):
    """Syncs after an upload run "today": keep it inside the test's story."""
    monkeypatch.setattr(tasks, "current_day", lambda: D("2026-03-30"))


@pytest.fixture
def host(settings):
    """A host that keeps tasks in a dict. `refuse` makes MAKE_TASK say no; refs in `by_hand`
    answer "by_hand" (a person already closed them)."""
    state = {"tasks": {}, "calls": [], "refuse": "", "by_hand": set(), "events": []}

    def make_task(info):
        if state["refuse"]:
            raise ValidationError(state["refuse"])
        ref = str(len(state["tasks"]) + 1)
        state["tasks"][ref] = {**info, "status": "open"}
        return ref

    def update_task(ref, action, **data):
        state["calls"].append((ref, action, data))
        if ref in state["by_hand"]:
            return "by_hand"
        task = state["tasks"][ref]
        task["status"] = {"done": "done", "reopen": "open", "cancel": "cancelled"}.get(
            action, task["status"]
        )
        if action == "owner":
            task["owner"] = data["owner"]
        return None

    settings.FINDATA = {
        **settings.FINDATA,
        "TASK_PEOPLE": lambda request: [("12", "Ravi"), ("14", "Priya")],
        "MAKE_TASK": make_task,
        "UPDATE_TASK": update_task,
        "NOTIFY": state["events"].append,
    }
    return state


@pytest.fixture
def report(db):
    from .conftest import define
    from .test_periodic import RECEIVABLES

    dataset = define("acme", {**RECEIVABLES, "schedule": MONTH_END})
    return dataset


def switch_on(dataset, since="2026-03-29", owner="12", owner_name="Ravi", show=3, due=0):
    dataset.task_settings = {
        "on": True, "owner": owner, "owner_name": owner_name, "show_before": show,
        "due_after": due, "since": since,
    }  # fmt: skip
    Dataset.objects.filter(pk=dataset.pk).update(task_settings=dataset.task_settings)


def states(dataset):
    return {task.as_of: task.state for task in DueTask.objects.filter(dataset=dataset)}


# ---------- making tasks ----------


def test_task_appears_show_before_days_ahead(host, report):
    switch_on(report)
    assert tasks.sync(report, today=D("2026-03-27")) == []
    assert host["tasks"] == {}  # 31-03 shows from 28-03
    tasks.sync(report, today=D("2026-03-28"))
    made = host["tasks"]["1"]
    assert made["title"] == "Upload Receivables · 31 Mar 2026"
    assert (made["as_of"], made["due_date"], made["owner"]) == (
        D("2026-03-31"),
        D("2026-03-31"),
        "12",
    )
    assert made["period_label"] == "31 Mar 2026"
    assert made["link"].startswith("/findata/open/?company=acme")
    assert states(report) == {D("2026-03-31"): DueTask.OPEN}


def test_due_after_moves_the_due_date(host, report):
    switch_on(report, due=5)
    tasks.sync(report, today=D("2026-03-30"))
    assert host["tasks"]["1"]["due_date"] == D("2026-04-05")


def test_no_back_filling_and_no_duplicates(host, report):
    switch_on(report, since="2026-03-29")  # 28-02 is missing, but before Tasks were on
    for _ in range(3):
        tasks.sync(report, today=D("2026-03-30"))
    assert list(states(report)) == [D("2026-03-31")]
    assert len(host["tasks"]) == 1


def test_a_missed_day_catches_up(host, report):
    report.schedule = WEEKLY_MON
    report.save()
    switch_on(report, since="2026-03-01", show=0)
    tasks.sync(report, today=D("2026-03-16"))  # nobody ran it on 2 and 9 March
    # 09-03 was due a week ago: caught up. 02-03 is older than CATCH_UP_DAYS: left out.
    assert list(states(report)) == [D("2026-03-09"), D("2026-03-16")]


def test_no_task_for_a_date_already_loaded(host, report, acme, django_capture_on_commit_callbacks):
    switch_on(report, since="2026-03-01", show=10)
    with django_capture_on_commit_callbacks(execute=True):
        confirm(acme, send(acme, report, MARCH, as_of="2026-03-31")[0])
    tasks.sync(report, today=D("2026-03-25"))
    assert host["tasks"] == {}


def test_tasks_off_and_any_date_make_nothing(host, report):
    switch_on(report)
    report.task_settings["on"] = False
    tasks.sync(report, today=D("2026-03-30"))
    report.task_settings["on"] = True
    report.schedule = {}
    tasks.sync(report, today=D("2026-03-30"))
    assert host["tasks"] == {}


def test_owner_refused_stops_new_tasks_and_tells_admins(
    host, report, django_capture_on_commit_callbacks
):
    switch_on(report)
    host["refuse"] = "Ravi can't receive tasks any more. Pick a new owner."
    with django_capture_on_commit_callbacks(execute=True):
        counts = tasks.run_daily(D("2026-03-30"))
    assert counts["problems"] == 1 and host["tasks"] == {}
    event = host["events"][-1]
    assert event["kind"] == "task_problem"
    assert event["title"] == "Receivables: Ravi can't receive tasks any more. Pick a new owner."


# ---------- closing, reopening ----------


def test_upload_closes_the_task_and_undo_reopens_it(
    host, report, acme, django_capture_on_commit_callbacks
):
    switch_on(report)
    tasks.sync(report, today=D("2026-03-30"))
    with django_capture_on_commit_callbacks(execute=True):
        upload = send(acme, report, MARCH, as_of="2026-03-31")[0]
        confirm(acme, upload)
    assert host["tasks"]["1"]["status"] == "done"
    _ref, action, data = host["calls"][-1]
    assert action == "done" and data["by"] == upload.user
    assert "3 rows" in data["note"] and "31 Mar 2026" in data["note"]
    assert states(report) == {D("2026-03-31"): DueTask.DONE}
    with django_capture_on_commit_callbacks(execute=True):
        acme.post(f"/findata/uploads/{upload.id}/undo/")
    assert host["tasks"]["1"]["status"] == "open"
    assert host["calls"][-1][1] == "reopen"
    assert "was removed or undone" in host["calls"][-1][2]["note"]


def test_date_removal_reopens(host, report, acme, django_capture_on_commit_callbacks):
    switch_on(report)
    tasks.sync(report, today=D("2026-03-30"))
    with django_capture_on_commit_callbacks(execute=True):
        confirm(acme, send(acme, report, MARCH, as_of="2026-03-31")[0])
        acme.post(f"/findata/{report.id}/dates/2026-03-31/remove/")
    assert Upload.objects.latest("id").mode == Upload.REMOVE_DATE
    assert host["tasks"]["1"]["status"] == "open"


def test_one_upload_with_two_dates_closes_both(host, report):
    switch_on(report, since="2026-02-01", show=30)
    tasks.sync(report, today=D("2026-03-03"))
    assert len(host["tasks"]) == 2  # 28-02 and 31-03
    loaded = [(D("2026-02-28"), 2), (D("2026-03-31"), 3)]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("findata.upload.loaded_dates", lambda dataset: loaded)
        tasks.sync(report, today=D("2026-03-03"), by="ravi")
    assert {task["status"] for task in host["tasks"].values()} == {"done"}
    notes = [data["note"] for _, action, data in host["calls"] if action == "done"]
    assert notes == [
        "Done by FinData: ravi uploaded 2 rows for 28 Feb 2026.",
        "Done by FinData: ravi uploaded 3 rows for 31 Mar 2026.",
    ]


def test_closed_by_hand_is_left_alone(host, report, acme, django_capture_on_commit_callbacks):
    switch_on(report)
    tasks.sync(report, today=D("2026-03-30"))
    host["by_hand"].add("1")
    with django_capture_on_commit_callbacks(execute=True):
        upload = send(acme, report, MARCH, as_of="2026-03-31")[0]
        confirm(acme, upload)
    assert states(report) == {D("2026-03-31"): DueTask.BY_HAND}
    calls = len(host["calls"])
    with django_capture_on_commit_callbacks(execute=True):
        acme.post(f"/findata/uploads/{upload.id}/undo/")
    assert len(host["calls"]) == calls  # no reopen for a task a person closed


# ---------- settings and plan changes ----------


def test_plan_change_cancels_dates_no_longer_expected(host, report):
    switch_on(report)
    tasks.sync(report, today=D("2026-03-30"))
    report.schedule = WEEKLY_MON
    report.save()
    tasks.sync(report, today=D("2026-03-30"))
    assert host["tasks"]["1"]["status"] == "cancelled"
    assert "no longer expects" in host["calls"][0][2]["note"]
    assert states(report)[D("2026-03-31")] == DueTask.CANCELLED


def test_switch_off_cancels_and_owner_change_moves(host, report):
    switch_on(report)
    tasks.sync(report, today=D("2026-03-30"))
    switch_on(report, owner="14", owner_name="Priya")
    tasks.sync(report, today=D("2026-03-30"))
    assert host["tasks"]["1"]["owner"] == "14"
    report.task_settings["on"] = False
    tasks.sync(report, today=D("2026-03-30"))
    assert host["tasks"]["1"]["status"] == "cancelled"
    assert "switched off" in host["calls"][-1][2]["note"]


def test_switching_on_again_remakes_a_cancelled_date(host, report):
    switch_on(report)
    tasks.sync(report, today=D("2026-03-30"))
    report.task_settings["on"] = False
    tasks.sync(report, today=D("2026-03-30"))
    report.task_settings["on"] = True
    tasks.sync(report, today=D("2026-03-30"))
    assert states(report) == {D("2026-03-31"): DueTask.OPEN}
    assert len(host["tasks"]) == 2


def test_settings_page(host, report, acme, django_capture_on_commit_callbacks):
    page = acme.get(f"/findata/{report.id}/dates/").content.decode()
    assert "Tasks: off" in page and "Ravi" in page and "Show before (days)" in page
    with django_capture_on_commit_callbacks(execute=True):
        response = acme.post(
            f"/findata/{report.id}/dates/tasks/",
            {"on": "on", "owner": "12", "show_before": "3", "due_after": "0"},
            follow=True,
        )
    assert "tasks go to Ravi" in response.content.decode()
    report.refresh_from_db()
    settings = tasks.settings_of(report)
    assert (settings["on"], settings["owner_name"], settings["show_before"]) == (True, "Ravi", 3)
    assert settings["since"]  # today: dates already missing get no task


def test_settings_page_refuses_bad_input(host, report, acme):
    response = acme.post(
        f"/findata/{report.id}/dates/tasks/",
        {"on": "on", "owner": "", "show_before": "-1", "due_after": "x"},
        follow=True,
    ).content.decode()
    assert "Pick who the tasks go to." in response
    assert "Show before must be a whole number of days from 0 to 60." in response
    assert "Due after must be a whole number" in response
    report.refresh_from_db()
    assert report.task_settings == {}


def test_settings_need_a_date_plan(host, report, acme):
    report.schedule = {}
    report.save()
    response = acme.post(
        f"/findata/{report.id}/dates/tasks/", {"on": "on", "owner": "12"}, follow=True
    ).content.decode()
    assert "Set the expected dates first" in response


def test_delete_dataset_cancels_open_tasks(host, report, acme, django_capture_on_commit_callbacks):
    switch_on(report)
    tasks.sync(report, today=D("2026-03-30"))
    with django_capture_on_commit_callbacks(execute=True):
        acme.post(f"/findata/{report.id}/delete/")
    assert not Dataset.objects.filter(pk=report.pk).exists()
    assert host["tasks"]["1"]["status"] == "cancelled"


def test_changing_the_kind_cancels_open_tasks(host, report):
    switch_on(report)
    tasks.sync(report, today=D("2026-03-30"))
    report.kind = Dataset.TRANSACTION
    report.save()
    assert tasks.run_daily(D("2026-03-31"))["datasets"] == 1
    assert host["tasks"]["1"]["status"] == "cancelled"


def test_an_uploaded_date_no_longer_expected_is_done_not_cancelled(host, report):
    switch_on(report)
    tasks.sync(report, today=D("2026-03-30"))
    report.schedule = WEEKLY_MON
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("findata.upload.loaded_dates", lambda dataset: [(D("2026-03-31"), 3)])
        tasks.sync(report, today=D("2026-03-30"))
    assert host["tasks"]["1"]["status"] == "done"


def test_removing_an_old_date_makes_no_overdue_task(host, report):
    switch_on(report, since="2026-01-01")
    with pytest.MonkeyPatch.context() as patch:  # 31-01 was loaded before its task window
        patch.setattr("findata.upload.loaded_dates", lambda dataset: [(D("2026-01-31"), 3)])
        tasks.sync(report, today=D("2026-01-30"))
    tasks.sync(report, today=D("2026-03-30"))  # its data is gone now, two months later
    assert D("2026-01-31") not in states(report)


def test_settings_page_shows_a_refused_owner(host, report, acme):
    host["refuse"] = "Ravi can't receive tasks any more. Pick a new owner."
    response = acme.post(
        f"/findata/{report.id}/dates/tasks/",
        {"on": "on", "owner": "12", "show_before": "60", "due_after": "0"},
        follow=True,
    ).content.decode()
    assert "Ravi can&#x27;t receive tasks any more" in response


def test_people_list_failure_says_so(host, report, acme, settings):
    def broken(request):
        raise RuntimeError("down")

    settings.FINDATA = {**settings.FINDATA, "TASK_PEOPLE": broken}
    assert acme.get(f"/findata/{report.id}/dates/").status_code == 200
    response = acme.post(
        f"/findata/{report.id}/dates/tasks/", {"on": "on", "owner": "12"}, follow=True
    ).content.decode()
    assert "The list of people could not be loaded. Try again later." in response


def test_a_crashing_host_never_breaks_an_upload(
    host, report, acme, settings, django_capture_on_commit_callbacks
):
    switch_on(report)
    tasks.sync(report, today=D("2026-03-30"))

    def broken(*args, **kwargs):
        raise RuntimeError("host down")

    settings.FINDATA = {**settings.FINDATA, "UPDATE_TASK": broken}
    with django_capture_on_commit_callbacks(execute=True):
        upload = send(acme, report, MARCH, as_of="2026-03-31")[0]
        confirm(acme, upload)
    upload.refresh_from_db()
    assert upload.status == Upload.DONE
    assert states(report) == {D("2026-03-31"): DueTask.OPEN}  # retried at the next sync


# ---------- standalone: late notices ----------


@pytest.fixture
def standalone(settings, monkeypatch):
    """No task hooks; NOTIFY events are kept (sent at once: the daily job runs outside a
    transaction, a test runs inside one)."""
    events = []
    settings.FINDATA = {**settings.FINDATA, "NOTIFY": events.append}
    monkeypatch.setattr("findata.notify.transaction.on_commit", lambda call: call())
    return events


def test_late_notice_lists_every_late_date(standalone, report, acme):
    confirm(acme, send(acme, report, FEB, as_of="2026-02-28")[0])
    switch_on(report, since="2026-01-01", due=2)
    assert tasks.run_daily(D("2026-04-03"))["late_notices"] == 1
    event = standalone[-1]
    assert event["kind"] == "late_report"
    assert event["title"] == "Receivables: late, 2 dates missing"
    assert event["message"] == "Missing: 31-01-2026, 31-03-2026."  # 31-03 was due 02-04
    assert DueTask.objects.count() == 0


def test_late_notice_once_a_day_and_stops_when_loaded(standalone, report, acme):
    switch_on(report, since="2026-03-01")
    tasks.run_daily(D("2026-04-01"))
    tasks.run_daily(D("2026-04-01"))
    late = [event for event in standalone if event["kind"] == "late_report"]
    assert len(late) == 1
    confirm(acme, send(acme, report, MARCH, as_of="2026-03-31")[0])
    tasks.run_daily(D("2026-04-02"))
    assert len([event for event in standalone if event["kind"] == "late_report"]) == 1


def test_standalone_page_shows_late_notices(standalone, report, acme):
    page = acme.get(f"/findata/{report.id}/dates/").content.decode()
    assert "Late notices: off" in page and "Show before" not in page


def test_no_late_notice_without_a_message_channel(report, settings, acme):
    settings.FINDATA = {**settings.FINDATA, "NOTIFY": None}
    switch_on(report, since="2026-03-01")
    assert tasks.run_daily(D("2026-04-05"))["late_notices"] == 0
    report.refresh_from_db()
    assert not tasks.settings_of(report)["late_sent"]  # tried again once NOTIFY is set
    assert (
        "late notices can't be sent yet"
        in acme.get(f"/findata/{report.id}/dates/").content.decode()
    )


def test_daily_command(standalone, report, capsys):
    switch_on(report, since="2026-03-01")
    call_command("findata_daily", "--date", "2026-04-05")
    assert "1 late notice(s)" in capsys.readouterr().out
