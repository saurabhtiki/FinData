"""Row actions (Phase 38): send ticked rows to an app of the host, e.g. "Create task".

Example: in Sales, Ravi ticks INV-101 and INV-117 and picks Actions ▾ → Create task. FinData
saves a "pick" (the rows' keys and a copy of their values as he saw them) and opens the host's
page in the same tab: /tasks/new-from-findata/?pick=8f3a…. That page shows its own form:

    from findata.actions import read_pick, record_result, remove_result, RowActionError

    pick = read_pick(request, request.GET["pick"])   # pick.rows, pick.columns, pick.action …
    record_result(request, pick.token, ref="Task #45", link="/tasks/45/")  # rows get 📌 Task #45
    remove_result("Task #45", action="task", company_key="acme")  # e.g. the task was cancelled

Which actions a user sees comes from the host's hook (FINDATA["ROW_ACTIONS"]):
    def row_actions(request, dataset, screen):  # dataset = the table name, e.g. "sales";
        # screen = "browse", "follow_ups" or "findings" (where the rows were ticked)
        return [{"key": "task", "label": "Create task", "url": "/tasks/new-from-findata/",
                 "tip": "A follow-up task for these rows"}]

Workspaces (Phase 41) have their own hook, FINDATA["WORKSPACE_ROW_ACTIONS"]:
    def workspace_row_actions(request, workspace, screen):  # a findata.models.Workspace;
        # screen = "ws_table" (its table) or "ws_findings" (its Errors & flags)
        return [...]
A workspace pick is only a copy: its rows are numbered ("37") and change on every re-run, so
it has no badges (record_result refuses it). read_pick tells the two apart with `source`.

Buttons for a whole dataset or workspace (Phase 44) come from FINDATA["ITEM_ACTIONS"]:
    def item_actions(request, kind, item):  # kind = "dataset" or "workspace", item = the model
        return [{"key": "task", "label": "Create task", "url": "/tasks/new/?dataset=12"},
                {"key": "list", "label": "Tasks & approvals", "url": "/…", "count": 3}]
FinData draws them in the dataset header and the open workspace's bar; nothing is ticked.

A pick may be read only by the person who made it, in the same company, for a day.
Every problem raises RowActionError with a message ready to show the user (logged first).
"""

import inspect
import logging
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from . import browse
from .company import _hook, current_company
from .models import ROW_ID, Dataset, Finding, RowActionMark, RowPick, Workspace
from .rules.sources import KEY_SEPARATOR
from .schema_builder import AS_OF

logger = logging.getLogger(__name__)

MAX_ROWS = 1_000  # rows in one pick
PICK_LIFE = timedelta(days=1)
ACTION_KEY = re.compile(r"[a-z][a-z0-9_-]{0,39}")
REF_MAX, LINK_MAX, LABEL_MAX = 100, 500, 100
LABEL_KEEP = 200  # a badge keeps this much of a row's key text (RowActionMark.row_label)
NOT_YOURS = "This selection isn't yours or has expired. Go back to FinData and tick the rows again."


class RowActionError(Exception):
    """A row action can't go ahead. The message can be shown to the user as it is."""


def _fail(message: str) -> RowActionError:
    logger.warning("Row action: %s", message)
    return RowActionError(message)


# ---------- the host's actions ----------


@dataclass(frozen=True)
class Action:
    key: str  # "task"
    label: str  # "Create task"
    url: str  # "/tasks/new-from-findata/" (the pick's code is added: ?pick=…)
    tip: str = ""


def _safe_link(link: str) -> bool:
    """A path on this site ("/tasks/45/") or a web address; never javascript: or //other."""
    return (link.startswith("/") and not link.startswith("//")) or link.startswith(
        ("https://", "http://")
    )


def _action(entry) -> Action | None:
    """One entry of the hook's list, checked. A bad one is logged and left out."""
    if not isinstance(entry, dict):
        logger.error("FINDATA row actions hook gave %r, not a dict", entry)
        return None
    key, label, url = (str(entry.get(name) or "") for name in ("key", "label", "url"))
    if not ACTION_KEY.fullmatch(key) or not label or not _safe_link(url):
        logger.error(
            "FINDATA row actions entry left out: key %r (small letters, digits, - or _), "
            "label %r and url %r (a path like /tasks/new/ or a web address) are needed",
            key,
            label,
            url,
        )
        return None
    return Action(key, label[:LABEL_MAX], url, str(entry.get("tip") or ""))


def available(request, dataset: Dataset, screen: str) -> list[Action]:
    """The actions this user may use on this dataset's screen ([] without the hook)."""
    return _from_hook("ROW_ACTIONS", request, dataset.table_name, screen)


def workspace_available(request, workspace: Workspace, screen: str) -> list[Action]:
    """The actions this user may use on this workspace's screen ([] without the hook)."""
    return _from_hook("WORKSPACE_ROW_ACTIONS", request, workspace, screen)


def _takes_screen(hook) -> bool:
    """A hook written before Phase 41 takes (request, dataset): it is still called that way."""
    try:
        inspect.signature(hook).bind(None, None, None)
    except TypeError:
        return False
    except ValueError:  # no signature to read (some built-ins): try the new way
        return True
    return True


def _from_hook(setting: str, request, item, screen: str) -> list[Action]:
    hook = _hook(setting)
    if hook is None:
        return []
    try:
        entries = (
            hook(request, item, screen) if _takes_screen(hook) else hook(request, item)
        ) or []
    except Exception:  # the host's code: its failure must not break FinData's page
        logger.exception("FINDATA %s failed for %s (%s)", setting, item, screen)
        return []
    found, seen = [], set()
    for entry in entries:
        action = _action(entry)
        if action is not None and action.key not in seen:
            seen.add(action.key)
            found.append(action)
    return found


# ---------- buttons for a whole dataset / workspace (Phase 44) ----------


@dataclass(frozen=True)
class ItemAction:
    key: str  # "task"
    label: str  # "Create task"
    url: str  # the host's page, opened as it is (FinData adds nothing)
    tip: str = ""
    count: int | None = None  # shown as a small badge, e.g. "Tasks & approvals (3)"


def _count(value) -> int | None:
    try:
        return max(int(value), 0) if value not in (None, "") else None
    except (TypeError, ValueError):
        logger.error("FINDATA item action count %r is not a number: left out", value)
        return None


def item_available(request, kind: str, item) -> list[ItemAction]:
    """The host's buttons for this dataset or workspace ([] without the hook, or if it fails)."""
    hook = _hook("ITEM_ACTIONS")
    if hook is None or item is None:
        return []
    try:
        entries = hook(request, kind, item) or []
    except Exception:  # the host's code: its failure must not break FinData's page
        logger.exception("FINDATA ITEM_ACTIONS failed for %s %s", kind, getattr(item, "pk", item))
        return []
    found, seen = [], set()
    for entry in entries:
        action = _action(entry)
        if action is not None and action.key not in seen:
            seen.add(action.key)
            found.append(ItemAction(action.key, action.label, action.url, action.tip, _count(entry.get("count"))))
    return found


# ---------- a row as text and as values ----------


def _text(value) -> str:
    """One key value as rule findings write it (DuckDB's text of the value)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, datetime):  # rules write them in UTC: the site's zone can't move keys
        in_utc = value.astimezone(UTC)
        fraction = f".{in_utc.microsecond:06d}" if in_utc.microsecond else ""
        return in_utc.strftime("%Y-%m-%d %H:%M:%S") + fraction + "+00"
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def labeler(dataset: Dataset):
    """A function row -> the row's key as one text, the same as a rule finding's row:
    "2026-04-01 | S1 | 2". The key columns are read once, not once per row."""
    names = [browse.attr(column) for column in dataset.own_key_columns()] or [ROW_ID]
    if dataset.is_snapshot:
        names.insert(0, AS_OF)

    def label(row) -> str:
        values = (getattr(row, name, None) for name in names)
        return KEY_SEPARATOR.join(_text(value) for value in values if value is not None)

    return label


def row_label(dataset: Dataset, row) -> str:
    return labeler(dataset)(row)


def _stored(label: str) -> str:
    """A label as a badge keeps it (long keys are cut, so the database index stays small)."""
    return label[:LABEL_KEEP]


def columns_of(dataset: Dataset) -> list[list[str]]:
    """[[name, label]]: Row ID and As of when the dataset has them, then every column."""
    found = []
    if dataset.has_row_id:
        found.append([ROW_ID, "Row ID"])
    if dataset.is_snapshot:
        found.append([AS_OF, "As of"])
    return found + [[column.name, column.label] for column in dataset.columns.all()]


def row_entries(dataset: Dataset, rows) -> list[dict]:
    """Saved rows (Browse / Follow-ups) as a pick keeps them. The columns are read once."""
    columns = list(dataset.columns.all())
    names = [(column.name, browse.attr(column)) for column in columns]
    if dataset.is_snapshot:
        names.insert(0, (AS_OF, AS_OF))
    if dataset.has_row_id:
        names.insert(0, (ROW_ID, ROW_ID))
    key_names = [(column.name, browse.attr(column)) for column in dataset.key_columns()]
    if dataset.is_snapshot:
        key_names.append((AS_OF, AS_OF))
    label = labeler(dataset)
    return [
        {
            "key": {name: browse._plain(getattr(row, attr)) for name, attr in key_names},
            "label": label(row),
            "values": {name: getattr(row, attr, None) for name, attr in names},
            "finding": None,
        }
        for row in rows
    ]


def finding_entries(dataset: Dataset, findings) -> list[dict]:
    """Rule findings as a pick keeps them: the row's copy from the rule's last run, plus what
    is wrong. A finding about a group (e.g. a missing invoice number) has no row values."""
    key_names = {column.name for column in dataset.key_columns()}
    entries = []
    for finding in findings:
        values = dict(finding.row_data or {})
        key = {name: values[name] for name in key_names if name in values}
        if key and dataset.is_snapshot and AS_OF in values:
            key[AS_OF] = values[AS_OF]
        entries.append(
            {
                "key": key or None,
                "label": finding.row_key,
                "values": values,
                "finding": {
                    "id": finding.id,
                    "rule": finding.rule.name,
                    "message": finding.message,
                    "details": finding.details,
                    "amount": finding.amount,
                },
            }
        )
    return entries


def findings_of(dataset: Dataset, rule_id, finding_ids) -> list[Finding]:
    """The ticked findings of one rule of this dataset (others' ids are ignored)."""
    return list(
        Finding.objects.filter(rule__dataset=dataset, rule_id=rule_id, id__in=finding_ids)
        .select_related("rule")
        .order_by("row_key")
    )


# ---------- badges ----------


def marks_by_label(dataset: Dataset, labels) -> dict[str, list[RowActionMark]]:
    """{row label: [its badges]} for the rows on a page (one query)."""
    labels = {label for label in labels if label}
    if not labels:
        return {}
    stored: dict[str, list[RowActionMark]] = {}
    wanted = {_stored(label) for label in labels}
    for mark in RowActionMark.objects.filter(dataset=dataset, row_label__in=wanted):
        stored.setdefault(mark.row_label, []).append(mark)
    return {label: stored[_stored(label)] for label in labels if _stored(label) in stored}


def mark_rows(dataset: Dataset, rows) -> None:
    """Give each saved row on a page its badges (row.marks), with one query."""
    label = labeler(dataset)
    labels = {id(row): label(row) for row in rows}
    marks = marks_by_label(dataset, labels.values())
    for row in rows:
        row.marks = marks.get(labels[id(row)], [])


def repeats(dataset: Dataset, action: Action, labels) -> tuple[int, list[str]]:
    """(rows that already have this action's badge, their refs), e.g. (2, ["Task #45"])."""
    marks = RowActionMark.objects.filter(
        dataset=dataset,
        action=action.key,
        row_label__in={_stored(label) for label in labels if label},
    ).values_list("row_label", "ref")
    rows, refs = set(), []
    for label, ref in marks:
        rows.add(label)
        if ref not in refs:
            refs.append(ref)
    return len(rows), refs


# ---------- making a pick (FinData's own screens) ----------


def make_pick(
    request, dataset: Dataset, action: Action, screen: str, entries: list[dict]
) -> RowPick:
    """Save what was ticked. Old picks (more than a day) are cleared out on the way."""
    return _save_pick(
        request,
        action,
        screen,
        entries,
        columns_of(dataset),
        company_key=dataset.company_key,
        dataset=dataset,
        source=dataset.name,
    )


def make_workspace_pick(
    request,
    workspace: Workspace,
    version_name: str,
    table: str,
    action: Action,
    screen: str,
    columns: list[list[str]],
    entries: list[dict],
) -> RowPick:
    """Save a copy of rows ticked on a workspace's current version (no badges follow)."""
    return _save_pick(
        request,
        action,
        screen,
        entries,
        columns,
        company_key=workspace.company_key,
        workspace=workspace,
        version_name=version_name[:100],
        table=table[:200],
        source=f"{workspace.name} · {version_name} · {table or 'Errors & flags'}",
    )


def _save_pick(request, action: Action, screen: str, entries, columns, source: str, **fields):
    if not entries:
        raise _fail("No rows were ticked. Tick at least one row first.")
    if len(entries) > MAX_ROWS:
        raise _fail(f"More than {MAX_ROWS:,} rows match. Narrow the filter and try again.")
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        raise _fail("Sign in first: a selection belongs to the person who made it.")
    RowPick.objects.filter(created_at__lt=timezone.now() - PICK_LIFE).delete()
    pick = RowPick.objects.create(
        token=secrets.token_urlsafe(24),
        action=action.key,
        action_label=action.label,
        screen=screen,
        user_id=str(user.pk),
        user_name=user.get_username(),
        columns=columns,
        rows=entries,
        **fields,
    )
    logger.info(
        "%s sent %s rows of %s to %s (pick %s)",
        pick.user_name,
        len(entries),
        source,
        action.key,
        pick.pk,
    )
    return pick


def host_url(action: Action, pick: RowPick) -> str:
    """The host's page with the pick's code: /tasks/new-from-findata/?pick=8f3a…"""
    return f"{action.url}{'&' if '?' in action.url else '?'}pick={pick.token}"


# ---------- for the host's page ----------


@dataclass(frozen=True)
class Pick:
    """What the host page gets from read_pick."""

    token: str
    company_key: str
    dataset: str  # table name, e.g. "sales" (as findata.reading uses it); "" for a workspace
    dataset_name: str  # what people see, e.g. "Sales"; "" for a workspace
    action: str  # "task"
    action_label: str  # "Create task"
    screen: str  # "browse", "follow_ups", "findings", "ws_table" or "ws_findings"
    user_name: str
    created_at: datetime
    columns: list  # [[name, label]] in the table's order
    # [{"key": {"invoice_no": "INV-101"}, "label": "INV-101",
    #   "values": {"customer": "Ravi", "amount": "5000.00", ...},   # dates and decimals as text
    #   "finding": None or {"id", "rule", "message", "details", "amount"}}]
    # A workspace's rows: {"key": None, "label": "37" (the row number), "values": {...},
    #   "finding": None or {"id": "a1b2…:37", "rule", "kind", "table", "message", "details",
    #   "amount"}}; a group finding's label is its key, e.g. "INV-9".
    rows: list
    source: str = "dataset"  # "dataset" or "workspace"
    workspace_id: int | None = None
    workspace_name: str = ""  # "Margin check"
    version_name: str = ""  # "v4" / "March"
    table: str = ""  # the workspace's table, e.g. "Result"; "" for rows of several tables
    source_url: str = ""  # where the rows live in FinData (Browse, or the workspace to view)

    @property
    def screen_label(self) -> str:
        """Where the rows were ticked: "Browse", "Follow-ups" or "Findings"."""
        return dict(RowPick.SCREEN_CHOICES).get(self.screen, self.screen)


def _own_pick(request, token: str) -> RowPick:
    """The pick, if this user made it in the current company less than a day ago."""
    try:
        company = current_company(request)
    except ImproperlyConfigured as error:
        logger.error("Row action pick %s: %s", str(token)[:12], error)
        raise RowActionError(str(error)) from error
    user = getattr(request, "user", None)
    user_id = str(user.pk) if user is not None and user.is_authenticated else ""
    pick = (
        RowPick.objects.select_related("dataset", "workspace")
        .filter(token=str(token or "")[:40])
        .first()
        if token
        else None
    )
    if (
        pick is None
        or company is None
        or pick.company_key != company.key
        or not user_id
        or pick.user_id != user_id
        or pick.created_at < timezone.now() - PICK_LIFE
    ):
        logger.warning(
            "Row action pick %s refused for user %r in %s",
            str(token)[:12],
            user_id,
            company.key if company else None,
        )
        raise RowActionError(NOT_YOURS)
    return pick


def read_pick(request, token: str) -> Pick:
    """The rows the user ticked, for the host's page. Raises RowActionError."""
    pick = _own_pick(request, token)
    common = {
        "token": pick.token,
        "company_key": pick.company_key,
        "action": pick.action,
        "action_label": pick.action_label,
        "screen": pick.screen,
        "user_name": pick.user_name,
        "created_at": pick.created_at,
        "columns": [list(column) for column in pick.columns],
        "rows": [dict(row) for row in pick.rows],
    }
    if pick.dataset is not None:
        return Pick(
            **common,
            dataset=pick.dataset.table_name,
            dataset_name=pick.dataset.name,
            source_url=reverse("findata:data", args=[pick.dataset.pk]),
        )
    if pick.workspace is None:  # its workspace was deleted: the pick went with it (CASCADE)
        raise _fail(NOT_YOURS)
    from .transform_workspaces import open_url

    return Pick(
        **common,
        dataset="",
        dataset_name="",
        source="workspace",
        workspace_id=pick.workspace.pk,
        workspace_name=pick.workspace.name,
        version_name=pick.version_name,
        table=pick.table,
        source_url=open_url(pick.workspace, view=True),
    )


def record_result(request, token: str, ref: str, link: str = "", labels=None) -> int:
    """Tell FinData what the action made, e.g. ref "Task #45", link "/tasks/45/". The pick's
    rows then show 📌 Task #45; with `labels` (rows' "label"), only those rows do, e.g. one
    approval per row. Returns how many rows got the badge. Raises RowActionError (also for a
    workspace's pick: its rows have no lasting key to hang a badge on)."""
    pick = _own_pick(request, token)
    if pick.dataset_id is None:
        raise _fail("Rows of a workspace get no badges: they change on every re-run.")
    ref, link = str(ref or "").strip(), str(link or "").strip()
    if not ref or len(ref) > REF_MAX:
        raise _fail(f"The result needs a short name (at most {REF_MAX} characters), e.g. Task #45.")
    if link and (len(link) > LINK_MAX or not _safe_link(link)):
        raise _fail("The result's link must be a path like /tasks/45/ or a web address.")
    picked = {_stored(row["label"]) for row in pick.rows if row.get("label")}
    if labels is not None:
        picked &= {_stored(str(label)) for label in labels}
        if not picked:
            raise _fail("None of those rows are in this selection.")
    labels = sorted(picked)
    with transaction.atomic():
        RowActionMark.objects.bulk_create(
            [
                RowActionMark(
                    company_key=pick.company_key,
                    dataset=pick.dataset,
                    row_label=label,
                    action=pick.action,
                    action_label=pick.action_label,
                    ref=ref,
                    link=link,
                    pick=pick,
                    created_by=pick.user_name,
                )
                for label in labels
            ],
            ignore_conflicts=True,  # the same result told twice
        )
    logger.info("Pick %s became %s (%s rows)", pick.pk, ref, len(labels))
    return len(labels)


def remove_result(ref: str, action: str, company_key: str) -> int:
    """Take a result's badges away, e.g. the task was cancelled. Returns how many went."""
    removed, _ = RowActionMark.objects.filter(
        company_key=company_key, action=action, ref=str(ref or "").strip()
    ).delete()
    logger.info("Badges of %s (%s, %s) removed: %s", ref, action, company_key, removed)
    return removed
