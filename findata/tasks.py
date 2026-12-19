"""Tasks for periodic reports (Phase 33): one host task per expected As-of date.

A periodic report with a date plan (Dataset.schedule) and Tasks switched on (Dataset.task_settings)
gets a task in the host app for each expected date, closed by the upload that brings that date.

Example: Trial balance, month end, owner Ravi, show 3 days before, due 0 days after.
    28-12-2026  the daily job makes "Upload Trial balance · 31 Dec 2026", due 31-12-2026
    31-12-2026  Ravi uploads 31-12-2026 -> the task is closed ("Done by FinData: ravi uploaded ...")
    later       that upload is undone -> the task opens again

FinData knows no people or tasks: the host does it through three optional hooks.
    TASK_PEOPLE(request) -> [("12", "Ravi"), ...]      who may own the tasks
    MAKE_TASK(task: dict) -> "57"                       the host's task id; ValidationError = refused
    UPDATE_TASK(ref, action, **data) -> None | "by_hand"
        action "done" (by, note), "reopen" (note), "cancel" (note), "owner" (owner, owner_name)
        "by_hand": a person already finished / cancelled it, so FinData leaves it alone from now on.
Without MAKE_TASK (the standalone demo) "Tasks on" means a daily late notice through NOTIFY.

`sync` is the one place that compares the host's tasks with the data, the date plan and the
settings; it is safe to run any number of times. It runs after a data change, after the settings
or the date plan change, and from the daily job (`run_daily`, `manage.py findata_daily`).
"""

import logging
from datetime import date, timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from . import notify, periods
from .company import _hook, call_people_hook
from .models import Dataset, DueTask

logger = logging.getLogger(__name__)

SHOW_BEFORE, DUE_AFTER, MAX_DAYS = 3, 0, 60
TITLE_MAX = 200
BY_HAND = "by_hand"


def current_day() -> date:
    """Today (tests move it)."""
    return timezone.localdate()


# ---------- settings ----------


def tasks_on() -> bool:
    """True when the host makes tasks (CoinErp). False: late notices only (standalone)."""
    return _hook("MAKE_TASK") is not None and _hook("UPDATE_TASK") is not None


def settings_of(dataset: Dataset) -> dict:
    """The dataset's task settings with defaults filled in."""
    saved = dataset.task_settings or {}
    return {
        "on": bool(saved.get("on")),
        "owner": str(saved.get("owner") or ""),
        "owner_name": saved.get("owner_name") or "",
        "show_before": int(saved.get("show_before", SHOW_BEFORE)),
        "due_after": int(saved.get("due_after", DUE_AFTER)),
        "since": saved.get("since") or "",
        "late_sent": saved.get("late_sent") or "",
    }


def has_plan(dataset: Dataset) -> bool:
    """Only periodic reports with a date plan (not "Any date") can have tasks."""
    return dataset.is_snapshot and (dataset.schedule or {}).get("type") in periods.UNITS


def is_active(dataset: Dataset) -> bool:
    return has_plan(dataset) and settings_of(dataset)["on"]


def people(request, dataset_id: int | None = None) -> list[tuple[str, str]] | None:
    """Who may own the tasks of this dataset, from the host. [] without the hook; None when the
    hook failed."""
    hook = _hook("TASK_PEOPLE")
    if hook is None:
        return []
    try:
        found = call_people_hook(hook, request, dataset_id)
        return [(str(person_id), str(name)) for person_id, name in found]
    except Exception:  # the page must still open
        logger.exception("FINDATA TASK_PEOPLE hook failed")
        return None


def _days(text, label: str, problems: list) -> int:
    try:
        value = int(text)
    except (TypeError, ValueError):
        value = -1
    if not 0 <= value <= MAX_DAYS:
        problems.append(f"{label} must be a whole number of days from 0 to {MAX_DAYS}.")
        return 0
    return value


def clean_settings(post, dataset: Dataset, choices: list[tuple[str, str]] | None, today: date):
    """What the admin picked, checked: (settings, problems)."""
    old = settings_of(dataset)
    problems: list[str] = []
    on = post.get("on") == "on"
    if on and not has_plan(dataset):
        problems.append('Set the expected dates first (not "Any date"): tasks follow them.')
    settings = {
        "on": on,
        "owner": old["owner"],
        "owner_name": old["owner_name"],
        "show_before": _days(post.get("show_before", SHOW_BEFORE), "Show before", problems),
        "due_after": _days(post.get("due_after", DUE_AFTER), "Due after", problems),
        # switching on starts today: dates already missing get no task (no back-filling)
        "since": old["since"] if old["on"] and old["since"] else today.isoformat(),
        "late_sent": old["late_sent"] if old["on"] else "",
    }
    if tasks_on():
        owner = str(post.get("owner") or "")
        names = dict(choices or [])
        if choices is None and on:
            problems.append("The list of people could not be loaded. Try again later.")
        elif owner in names:
            settings["owner"], settings["owner_name"] = owner, names[owner]
        elif on:
            problems.append("Pick who the tasks go to.")
    return settings, problems


# ---------- keeping the host's tasks in line ----------


def refresh(dataset: Dataset, by: str = "") -> None:
    """After a data change or a settings / date plan change: sync once the save has committed.
    Never fails the save: problems are logged."""
    if not tasks_on():
        return
    dataset_id = dataset.pk

    def run():
        try:
            current = Dataset.objects.filter(pk=dataset_id).first()
            if current is not None:
                problems = sync(current, by=by)
                if problems:
                    logger.warning("Tasks of %s: %s", current.name, "; ".join(problems))
        except Exception:
            logger.exception("Tasks of dataset %s could not be updated", dataset_id)

    transaction.on_commit(run)


def _label(day: date) -> str:
    return f"{day:%d} {day:%b %Y}"  # "31 Dec 2026"


def _call(task: DueTask, action: str, **data) -> bool:
    """One UPDATE_TASK call. True when it went through (the caller then saves the new state)."""
    hook = _hook("UPDATE_TASK")
    try:
        with transaction.atomic():  # a host error must not break the outer transaction
            answer = hook(task.task_ref, action, company=task.company_key, **data)
    except Exception:  # retried at the next sync
        logger.exception(
            "FINDATA UPDATE_TASK %s failed for %s %s", action, task.dataset.name, task.as_of
        )
        return False
    if answer == BY_HAND:
        logger.info("Task %s of %s was closed by a person", task.task_ref, task.dataset.name)
        task.state = DueTask.BY_HAND
        task.save(update_fields=["state", "updated_at"])
        return False
    return True


def _done_note(day: date, by: str, rows: int) -> str:
    count = f"{rows:,} row{'s' if rows != 1 else ''}"
    if by:
        return f"Done by FinData: {by} uploaded {count} for {_label(day)}."
    return f"Done by FinData: {_label(day)} is loaded ({count})."


def _settle(task: DueTask, dataset: Dataset, settings: dict, loaded: dict, by: str) -> None:
    """Close, reopen, cancel or move one task to match the data and the settings.
    The host call and FinData's new state are kept in one savepoint: both happen, or neither."""
    day = task.as_of
    expected = bool(periods.expected_dates(dataset.schedule, day, day))
    active = is_active(dataset)
    with transaction.atomic():
        if task.state == DueTask.OPEN:
            if day in loaded:  # data first: an uploaded date is done, even if no longer expected
                if _call(task, "done", by=by, note=_done_note(day, by, loaded[day])):
                    task.state = DueTask.DONE
            elif not active or not expected:
                why = (
                    "Tasks were switched off"
                    if not active
                    else "The date plan no longer expects it"
                )
                if _call(task, "cancel", note=f"Cancelled by FinData: {why}."):
                    task.state = DueTask.CANCELLED
            elif (
                settings["owner"]
                and task.owner != settings["owner"]
                and _call(task, "owner", owner=settings["owner"], owner_name=settings["owner_name"])
            ):
                task.owner = settings["owner"]
        elif task.state == DueTask.DONE and active and expected and day not in loaded:
            note = f"Opened again by FinData: the data for {_label(day)} was removed or undone."
            if _call(task, "reopen", note=note):
                task.state = DueTask.OPEN
        if task.state != DueTask.BY_HAND:
            task.save(update_fields=["state", "owner", "updated_at"])


def _make(dataset: Dataset, settings: dict, day: date, tasks: dict) -> None:
    """Ask the host for a new task. Raises ValidationError when the host refuses (e.g. the owner).
    The host's task and FinData's record are saved in one savepoint, so a failure leaves neither."""
    due = day + timedelta(days=settings["due_after"])
    title = f"Upload {dataset.name} · {_label(day)}"
    upload_path = f"{reverse('findata:upload', args=[dataset.pk])}?as_of={day.isoformat()}"
    info = {
        "company": dataset.company_key,
        "dataset": dataset.name,
        "dataset_id": dataset.pk,
        "as_of": day,
        "due_date": due,
        "title": title[:TITLE_MAX],
        "period_label": _label(day),
        "owner": settings["owner"],
        "owner_name": settings["owner_name"],
        "link": notify.link(dataset.company_key, upload_path),
    }
    with transaction.atomic():
        ref = _hook("MAKE_TASK")(info)
        values = {
            "company_key": dataset.company_key,
            "due_date": due,
            "owner": settings["owner"],
            "task_ref": str(ref),
            "state": DueTask.OPEN,
        }
        tasks[day], _ = DueTask.objects.update_or_create(
            dataset=dataset, as_of=day, defaults=values
        )
    logger.info("Task %s made for %s as of %s", ref, dataset.name, day)


CATCH_UP_DAYS = 7  # a missed daily run makes tasks due up to a week ago, not older ones


def wanted_days(dataset: Dataset, settings: dict, today: date) -> list[date]:
    """Expected dates that should have a task now: from `show_before` days ahead back to dates
    due at most CATCH_UP_DAYS ago (a missed daily run catches up), never before Tasks were
    switched on. So removing an old date's data doesn't make a task that is long overdue."""
    try:
        since = date.fromisoformat(settings["since"])
    except ValueError:
        since = today
    earliest = today - timedelta(days=CATCH_UP_DAYS + settings["due_after"])
    return periods.expected_dates(
        dataset.schedule, max(since, earliest), today + timedelta(days=settings["show_before"])
    )


def sync(dataset: Dataset, today: date | None = None, by: str = "") -> list[str]:
    """Bring the host's tasks in line. Returns problems that stopped new tasks (the owner)."""
    if not tasks_on() or (not dataset.task_settings and not dataset.due_tasks.exists()):
        return []  # never set up: nothing to do (most datasets)
    from .upload import loaded_dates  # upload.py calls refresh(); import here to avoid a loop

    today = today or current_day()
    settings = settings_of(dataset)
    loaded = dict(loaded_dates(dataset)) if dataset.is_snapshot else {}
    problems: list[str] = []
    with transaction.atomic():
        Dataset.objects.select_for_update().filter(pk=dataset.pk).first()  # one sync at a time
        tasks = {
            task.as_of: task
            for task in DueTask.objects.select_for_update()
            .filter(dataset=dataset)
            .select_related("dataset")
        }
        for task in tasks.values():
            try:
                _settle(task, dataset, settings, loaded, by)
            except Exception:  # one task's trouble must not stop the others; retried next time
                logger.exception(
                    "Task of %s as of %s could not be settled", dataset.name, task.as_of
                )
        if not is_active(dataset):
            return problems
        for day in wanted_days(dataset, settings, today):
            task = tasks.get(day)
            if day in loaded or (task is not None and task.state != DueTask.CANCELLED):
                continue
            try:
                _make(dataset, settings, day, tasks)
            except ValidationError as error:  # e.g. the owner can't receive tasks any more
                text = " ".join(error.messages)
                logger.warning("No task for %s as of %s: %s", dataset.name, day, text)
                problems.append(text)
                break
            except Exception:
                logger.exception("FINDATA MAKE_TASK failed for %s as of %s", dataset.name, day)
                break
    return problems


def cancel_all(dataset: Dataset) -> None:
    """Call inside the delete's transaction: once the delete has committed, cancel the dataset's
    open tasks in the host. A delete that fails leaves them alone."""
    if not tasks_on():
        return
    open_tasks = [
        (task.task_ref, task.company_key, task.as_of)
        for task in dataset.due_tasks.filter(state=DueTask.OPEN)
    ]
    name = dataset.name

    def run():
        hook = _hook("UPDATE_TASK")
        for ref, company_key, as_of in open_tasks:
            try:
                hook(
                    ref,
                    "cancel",
                    company=company_key,
                    note="Cancelled by FinData: the dataset was deleted.",
                )
            except Exception:
                logger.exception(
                    "Task %s of deleted dataset %s (%s) not cancelled", ref, name, as_of
                )

    if open_tasks:
        transaction.on_commit(run)


# ---------- standalone: late notices ----------


def late_days(dataset: Dataset, today: date) -> list[date]:
    """Expected dates since Tasks were switched on whose due date has passed with no data."""
    from .upload import loaded_dates

    settings = settings_of(dataset)
    try:
        since = date.fromisoformat(settings["since"])
    except ValueError:
        return []
    loaded = dict(loaded_dates(dataset))
    last_due = today - timedelta(days=settings["due_after"] + 1)  # due yesterday or earlier
    return [
        day
        for day in periods.expected_dates(dataset.schedule, since, last_due)
        if day not in loaded
    ]


def send_late_notice(dataset: Dataset, today: date) -> bool:
    """One notice a day per dataset. True when one was sent."""
    settings = settings_of(dataset)
    if settings["late_sent"] == today.isoformat():
        return False
    days = late_days(dataset, today)
    if not days:
        return False
    if _hook("NOTIFY") is None:
        logger.warning("Late notice for %s not sent: FINDATA NOTIFY is not set", dataset.name)
        return False
    notify.late_report(dataset, days)
    saved = {**(dataset.task_settings or {}), "late_sent": today.isoformat()}
    Dataset.objects.filter(pk=dataset.pk).update(task_settings=saved)
    dataset.task_settings = saved
    return True


# ---------- the daily job ----------


def run_daily(today: date | None = None) -> dict:
    """Every morning: make due tasks, settle the rest, or (standalone) send late notices.
    One broken dataset is logged and does not stop the others."""
    today = today or current_day()
    counts = {"datasets": 0, "problems": 0, "late_notices": 0}
    making = tasks_on()
    for dataset in Dataset.objects.exclude(
        task_settings={}
    ):  # any kind: one changed away still settles
        try:
            if making:
                counts["datasets"] += 1
                for text in sync(dataset, today=today):
                    counts["problems"] += 1
                    notify.task_problem(dataset, text)
            elif is_active(dataset):
                counts["datasets"] += 1
                counts["late_notices"] += send_late_notice(dataset, today)
        except Exception:
            logger.exception("Daily tasks failed for %s (%s)", dataset.name, dataset.company_key)
    logger.info("FinData daily tasks for %s: %s", today, counts)
    return counts
