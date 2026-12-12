"""Telling the host app that something happened, so it can send messages (Phase 31).

FinData doesn't know people or channels. It builds one plain event and hands it to the host's
FINDATA["NOTIFY"] hook, e.g. "myapp.hooks.notify". The host picks who hears about it.

    {"kind": "errors_found", "company": "acme", "dataset": "Sales", "dataset_id": 12,
     "by": "ravi", "title": "Sales: 3 new errors", "message": "Cash below 0: 3",
     "link": "/findata/open/?company=acme&next=/findata/12/rules/", "counts": {"Cash below 0": 3}}

The hook runs after the database transaction commits. A hook that fails is logged only: the
saved data never fails because a message couldn't go.
"""

import logging
from functools import wraps
from urllib.parse import urlencode

from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from .company import _hook
from .models import Dataset, Rule, RuleRun, Upload

logger = logging.getLogger(__name__)

ERRORS_FOUND, UPLOAD_SAVED, UPLOAD_UNDONE = "errors_found", "upload_saved", "upload_undone"
LATE_REPORT, TASK_PROBLEM = "late_report", "task_problem"  # Phase 33: no upload behind them


def _never_fails(build):
    """The data is already saved when these run: a bad NOTIFY setting or any other mistake while
    building a message is logged, never raised to the upload, undo or date removal."""

    @wraps(build)
    def wrapper(*args, **kwargs):
        try:
            build(*args, **kwargs)
        except Exception:
            logger.exception("FinData message %s could not be prepared", build.__name__)

    return wrapper


def link(company_key: str, path: str) -> str:
    """A site path that opens FinData on this company, then on `path`."""
    return f"{reverse('findata:open')}?{urlencode({'company': company_key, 'next': path})}"


def _send(event: dict) -> None:
    hook = _hook("NOTIFY")
    if hook is None:
        return

    def call():
        try:
            hook(event)
        except Exception:  # a message that can't go must never undo the saved data
            logger.exception(
                "FINDATA NOTIFY hook failed for %s on %s", event["kind"], event["dataset"]
            )

    transaction.on_commit(call)


def _base(kind: str, upload: Upload, by: str, title: str, message: str, path: str) -> dict:
    dataset = upload.dataset
    return {
        "kind": kind,
        "company": dataset.company_key,
        "dataset": dataset.name,
        "dataset_id": dataset.pk,
        "upload_id": upload.pk,
        "by": by,
        "title": title,
        "message": message,
        "link": link(dataset.company_key, path),
        "counts": {},
    }


def _plural(count: int, word: str) -> str:
    return f"{count:,} {word}" + ("" if count == 1 else "s")


@_never_fails
def upload_saved(upload: Upload) -> None:
    """Upload confirmed (not screen edits: those are small and notify only on new errors)."""
    if upload.mode == Upload.EDITS:
        return
    parts = [
        _plural(upload.added, "new row") if upload.added else "",
        f"{upload.changed:,} changed" if upload.changed else "",
        f"{upload.deleted:,} deleted" if upload.deleted else "",
    ]
    message = ", ".join(part for part in parts if part) or "No rows changed"
    title = f"{upload.dataset.name}: upload saved by {upload.user or 'someone'}"
    path = reverse("findata:changes", args=[upload.dataset_id])
    _send(_base(UPLOAD_SAVED, upload, upload.user, title, message, path))


@_never_fails
def upload_undone(upload: Upload) -> None:
    """An undo (not of screen edits, which never said "saved" either)."""
    if upload.mode == Upload.EDITS:
        return
    who = upload.undone_by or "someone"
    title = f"{upload.dataset.name}: upload of {_saved_on(upload)} undone by {who}"
    message = (
        f"Upload #{upload.pk} ({upload.get_mode_display()}) was undone. Its rows were put back."
    )
    path = reverse("findata:changes", args=[upload.dataset_id])
    _send(_base(UPLOAD_UNDONE, upload, upload.undone_by, title, message, path))


def _saved_on(upload: Upload) -> str:
    when = upload.confirmed_at or upload.created_at
    return timezone.localtime(when).strftime("%d-%m-%Y") if when else f"#{upload.pk}"


@_never_fails
def errors_found(upload: Upload, runs: list[RuleRun]) -> None:
    """New errors after a data change: one event per dataset whose error rules opened rows.
    Flags never notify (too noisy)."""
    by_dataset: dict[int, dict[str, int]] = {}
    datasets = {}
    for run in runs:
        rule = run.rule
        if not run.ok or not run.opened or rule.kind != Rule.ERROR:
            continue
        counts = by_dataset.setdefault(rule.dataset_id, {})
        counts[rule.name] = counts.get(rule.name, 0) + run.opened
        datasets[rule.dataset_id] = rule.dataset
    by = upload.undone_by if upload.status == Upload.UNDONE else upload.user
    for dataset_id, counts in by_dataset.items():
        dataset = datasets[dataset_id]
        total = sum(counts.values())
        message = ", ".join(f"{name}: {count:,}" for name, count in counts.items())
        event = _base(
            ERRORS_FOUND,
            upload,
            by,
            f"{dataset.name}: {_plural(total, 'new error')}",
            message,
            reverse("findata:rules", args=[dataset_id]),
        )
        # a linked dataset's rules can be the ones that broke: name that dataset
        event.update(dataset=dataset.name, dataset_id=dataset_id, counts=counts)
        _send(event)


def _dataset_event(kind: str, dataset: Dataset, title: str, message: str, path: str) -> dict:
    """An event from the daily job: no upload and nobody who made a change."""
    return {
        "kind": kind,
        "company": dataset.company_key,
        "dataset": dataset.name,
        "dataset_id": dataset.pk,
        "upload_id": None,
        "by": "",
        "title": title,
        "message": message,
        "link": link(dataset.company_key, path),
        "counts": {},
    }


SHOWN_DATES = 20


@_never_fails
def late_report(dataset: Dataset, days: list) -> None:
    """Standalone daily notice: dates past their due date with no data, e.g. 'Missing: 30-11-2026'."""
    shown = ", ".join(f"{day:%d-%m-%Y}" for day in days[:SHOWN_DATES])
    more = f" and {len(days) - SHOWN_DATES} more" if len(days) > SHOWN_DATES else ""
    title = f"{dataset.name}: late, {_plural(len(days), 'date')} missing"
    path = reverse("findata:dates", args=[dataset.pk])
    _send(_dataset_event(LATE_REPORT, dataset, title, f"Missing: {shown}{more}.", path))


@_never_fails
def task_problem(dataset: Dataset, text: str) -> None:
    """The daily job could not make a task, e.g. the owner can't receive tasks any more."""
    path = reverse("findata:dates", args=[dataset.pk])
    _send(_dataset_event(TASK_PROBLEM, dataset, f"{dataset.name}: {text}", text, path))
