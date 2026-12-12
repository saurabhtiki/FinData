"""Run a rule and keep its findings.

The rule's SQL returns one row per broken row:
    row_key  (required) the row's key: write _row_key AS row_key
    message  (optional) what is wrong, e.g. 'Cash balance is -500'
    amount   (optional) a number to sort by, e.g. the balance
    details  (optional) more text
    is_group (optional) TRUE when row_key is not a row (a group, a missing number, a pair):
             such a finding gets no copy of a row
A broken row becomes an open Finding. Seen again → updated (a cleared one opens again). Open
but no longer broken → cleared.
"""

import logging
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

import duckdb
from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from .. import conf, notify
from ..models import Dataset, Finding, Rule, RuleRun, Upload
from . import frames, sources
from .sources import ROW_KEY, RuleError
from .sqlguard import SqlRefused, lock, tables_read
from .sqlguard import run as run_guarded

logger = logging.getLogger(__name__)

OUTPUT_KEY = "row_key"
SAVED_FIELDS = [
    "message",
    "details",
    "amount",
    "row_data",
    "status",
    "last_seen",
    "cleared_at",
    "approval",
    "approval_note",
]


@dataclass
class Found:
    """What a rule's SQL found. `rows`: {row_key: {message, details, amount, row_data}}."""

    rows: dict[str, dict] = field(default_factory=dict)
    seconds: float = 0
    skipped_empty: int = 0  # broken rows with an empty key (can't be told apart)
    truncated: bool = False  # more rows than RULE_MAX_FINDINGS: the rest were left out
    rows_checked: int = 0


def text_of(value) -> str:
    """A cell as the user should read it (dates as dd-mm-yyyy)."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, datetime):
        return value.strftime("%d-%m-%Y %H:%M")
    if isinstance(value, date):
        return value.strftime("%d-%m-%Y")
    if isinstance(value, float):
        return f"{value:.10g}"
    return str(value)


def _amount(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float | Decimal):
        return None
    return float(value)


def load(dataset: Dataset, sql: str = "") -> sources.RuleData:
    """The rows a rule reads: the checked table, and only the other tables the SQL names (one
    big table the rule never reads must not stop it). A dataset's links are always loaded."""
    if isinstance(dataset, frames.FrameTarget):
        return frames.load(dataset, tables_read(sql))
    return sources.load(dataset, [sql])


def find(
    dataset: Dataset, sql: str, settings: dict | None = None, data: sources.RuleData | None = None
) -> Found:
    """Run the SQL on the dataset's saved rows. Raises SqlRefused or RuleError (messages for
    the user). Used by saved rules and by the preview while a rule is being written.
    `data`: rows already loaded (see run_rules); left open for the next rule."""
    own_data = data is None
    if own_data:
        data = load(dataset, sql)
    try:
        result = run_guarded(
            data.connection, sql, data.sources, settings or {}, conf.get("RULE_RUN_SECONDS")
        )
        names = [column.lower() for column in result.columns]
        if OUTPUT_KEY not in names:
            raise RuleError(
                "The SQL must return a column called row_key, e.g. _row_key AS row_key, "
                "so each broken row can be told apart."
            )
        position = {name: names.index(name) for name in names}
        found = Found(seconds=result.seconds, rows_checked=data.row_count)
        groups = set()  # keys that are not rows
        limit = conf.get("RULE_MAX_FINDINGS")
        for row in result.rows:
            key = text_of(row[position[OUTPUT_KEY]]).strip()[:500]
            if not key:
                found.skipped_empty += 1
                continue
            if key not in found.rows and len(found.rows) >= limit:
                found.truncated = True
                break
            found.rows[key] = {
                "message": text_of(row[position["message"]])[:2000]
                if "message" in position
                else "",
                "details": text_of(row[position["details"]])[:4000]
                if "details" in position
                else "",
                "amount": _amount(row[position["amount"]]) if "amount" in position else None,
                "row_data": {},
            }
            if "is_group" in position and _is_yes(row[position["is_group"]]):
                groups.add(key)
        _add_row_copies(data, found, groups)
        return found
    finally:
        if own_data:
            data.connection.close()


def _is_yes(value) -> bool:
    """TRUE, 1 or 'true' / 'yes' / '1' (AI-written SQL returns any of them); not NULL or 0."""
    if isinstance(value, str):
        return value.strip().casefold() in ("true", "yes", "1", "t", "y")
    return bool(value) if value is not None else False


def row_order(key: str) -> tuple:
    """Sort keys as people read them: row "2" before row "10", then text keys A to Z."""
    return (0, int(key), "") if key.isdigit() else (1, 0, key)


def _add_row_copies(data, found: Found, groups: set[str] = frozenset()) -> None:
    """A copy of each broken row (all its own columns), so a finding still shows the row.
    `groups`: keys that are not rows (e.g. missing number "3" must not copy row 3)."""
    wanted = [key for key in found.rows if key not in groups]
    if not wanted:
        return
    cursor = data.connection.execute(
        f"SELECT * FROM ({data.plain_select}) WHERE {ROW_KEY} IN (SELECT unnest(?))",
        [wanted],
    )
    columns = [column[0] for column in cursor.description]
    key_at = columns.index(ROW_KEY)
    for row in cursor.fetchall():
        found.rows[row[key_at]]["row_data"] = {
            name: text_of(value)
            for name, value in zip(columns, row, strict=True)
            if name != ROW_KEY
        }


def save_findings(rule: Rule, found: Found) -> tuple[int, int]:
    """Bring the rule's findings up to date. Returns (newly opened, cleared)."""
    now = timezone.now()
    opened = cleared = 0
    with transaction.atomic():
        # One run of a rule at a time: two uploads may finish together.
        Rule.objects.select_for_update().filter(pk=rule.pk).first()
        # Locked: a send or an approval decision must not be overwritten by this run's copy
        existing = {
            item.row_key: item for item in Finding.objects.select_for_update().filter(rule=rule)
        }
        added, changed = [], []
        for key, values in found.rows.items():
            item = existing.get(key)
            if item is None:
                added.append(Finding(rule=rule, row_key=key, last_seen=now, **values))
                opened += 1
                continue
            for name, value in values.items():
                setattr(item, name, value)
            item.last_seen = now
            if item.status == Finding.CLEARED:
                item.status, item.cleared_at = Finding.OPEN, None
                opened += 1
                if item.approval:
                    drop_approval(item, "the row was fixed and broke again")
            elif item.approval == Finding.APPROVED and item.row_data != item.approved_row:
                drop_approval(item, "the row changed")
                opened += 1  # back in the counts: a new error to tell about
            changed.append(item)
        if not found.truncated:  # a cut-short list can't say what is fixed
            for key, item in existing.items():
                if key not in found.rows and item.status == Finding.OPEN:
                    item.status, item.cleared_at = Finding.CLEARED, now
                    changed.append(item)
                    cleared += 1
        Finding.objects.bulk_create(added, batch_size=1000, ignore_conflicts=True)
        Finding.objects.bulk_update(changed, SAVED_FIELDS, batch_size=1000)
    return opened, cleared


def drop_approval(item: Finding, why: str) -> None:
    """The approval no longer fits the row: back to open, with a note. Caller saves."""
    if item.approval == Finding.WAITING:  # the host's request stays open; its decision won't count
        logger.warning(
            "Waiting approval %s of finding %s dropped: %s", item.approval_link, item.pk, why
        )
    else:
        logger.info("Approval of finding %s dropped: %s", item.pk, why)
    item.approval, item.approval_note = "", f"Approval dropped: {why}."


def _note(found: Found) -> str:
    notes = []
    if found.skipped_empty:
        notes.append(
            f"{found.skipped_empty:,} broken row(s) had an empty key and were not saved. "
            "Check the dataset's key columns for blanks."
        )
    if found.truncated:
        notes.append(
            f"More than {conf.get('RULE_MAX_FINDINGS'):,} rows found: only the first were "
            "kept. Make the rule stricter."
        )
    return " ".join(notes)


def run_rule(
    rule: Rule,
    trigger: str = RuleRun.MANUAL,
    upload: Upload | None = None,
    data: sources.RuleData | RuleError | None = None,
) -> RuleRun:
    """Run a saved rule (no AI) and update its findings. A rule that can't run is recorded as
    failed with the reason; nothing is raised for a bad rule. `data`: the dataset's rows
    already loaded (or why they could not be), shared by the rules of one dataset."""
    run = RuleRun(rule=rule, trigger=trigger, upload=upload)
    try:
        if isinstance(data, RuleError):
            raise data
        found = find(rule.dataset, rule.sql, rule.settings, data)
    except (SqlRefused, RuleError) as error:
        logger.warning("Rule %s (%s) could not run: %s", rule.pk, rule.name, error)
        run.ok, run.message = False, str(error)
        rule.last_status = Rule.FAILED
    else:
        run.opened, run.cleared = save_findings(rule, found)
        run.found, run.seconds, run.message = len(found.rows), found.seconds, _note(found)
        rule.last_status = Rule.FOUND if found.rows else Rule.OK
    rule.last_message = run.message
    rule.last_run_at = timezone.now()
    run.save()
    rule.save(update_fields=["last_status", "last_message", "last_run_at"])
    return run


def rules_to_run_after_change(dataset: Dataset) -> list[Rule]:
    """Active rules of this dataset set to run by themselves (and rules of datasets linked
    to it, which can read its columns, and rules that read it by name, e.g. Missing match)."""
    own = Q(dataset=dataset)
    linked = Q(dataset__columns__references=dataset)  # e.g. Sales rules read Customers' columns
    named = Q(company_key=dataset.company_key, sql__icontains=dataset.name)
    rules = Rule.objects.filter(own | linked | named, active=True, auto_run=True).distinct()
    linking = set(  # datasets with a column linked to this one: one query, not one per rule
        Dataset.objects.filter(columns__references=dataset).values_list("pk", flat=True)
    )
    wanted = dataset.name.casefold()
    found = []
    with duckdb.connect(":memory:") as duck:  # one DuckDB to read every rule's SQL
        lock(duck)
        for rule in rules:
            # a name only in a message or a column (e.g. 'Sales tax') is not a read
            if (
                rule.dataset_id == dataset.pk
                or rule.dataset_id in linking
                or wanted in tables_read(rule.sql, duck)
            ):
                found.append(rule)
    return found


def run_rules(rules, trigger: str = RuleRun.MANUAL, upload: Upload | None = None) -> list[RuleRun]:
    """Run rules, reading each dataset's rows once for all its rules (not once per rule).
    A rule that breaks is logged and the others still run."""
    by_dataset: dict[int, list[Rule]] = {}
    for rule in rules:
        by_dataset.setdefault(rule.dataset_id, []).append(rule)
    runs = []
    for group in by_dataset.values():
        try:  # with the other datasets any of these rules reads by name, loaded once too
            data = sources.load(group[0].dataset, [rule.sql for rule in group])
        except sources.MainDataError as error:  # the dataset itself: no rule of it can run
            logger.info("Rules of %s can't run: %s", group[0].dataset.name, error)
            data = error
        except RuleError as error:
            logger.info("Rules of %s can't run together: %s", group[0].dataset.name, error)
            # one rule's other data (e.g. too big) must not stop the rest: each loads its own
            data = error if len(group) == 1 else None
        try:
            for rule in group:
                try:
                    runs.append(run_rule(rule, trigger, upload, data))
                except Exception:  # one broken rule must not stop the others
                    logger.exception("Rule %s (%s) failed", rule.pk, rule.name)
        finally:
            if isinstance(data, sources.RuleData):
                data.connection.close()
    return runs


def run_after_change(dataset: Dataset, upload: Upload) -> list[RuleRun]:
    """After an upload, screen edit, undo or date removal is saved: re-run the rules that
    read this dataset. The data is already saved, so a rule that breaks is only logged."""
    try:
        runs = run_rules(rules_to_run_after_change(dataset), RuleRun.AFTER_LOAD, upload)
    except Exception:  # the saved upload must not fail because of the rules
        logger.exception("Rules failed after upload %s", upload.pk)
        return []
    if runs:
        logger.info("Upload %s of %s re-ran %s rule(s)", upload.pk, dataset.name, len(runs))
        notify.errors_found(upload, runs)  # host hook: new errors only, after commit
    return runs


def change_summary(upload: Upload, since: datetime) -> str:
    """One line for the message after a save, e.g. 'Rules re-checked: 2 new errors, 1 fixed.'
    Only runs from `since` on count: an undo re-runs rules for the same upload again."""
    runs = RuleRun.objects.filter(upload=upload, started_at__gte=since).select_related("rule")
    if not runs:
        return ""
    new = {Rule.ERROR: 0, Rule.FLAG: 0}
    for run in runs:
        new[run.rule.kind] += run.opened
    failed = sum(1 for run in runs if not run.ok)
    cleared = sum(run.cleared for run in runs)
    parts = [
        f"{count:,} new {kind}{'' if count == 1 else 's'}"
        for kind, count in ((Rule.ERROR, new[Rule.ERROR]), (Rule.FLAG, new[Rule.FLAG]))
        if count
    ]
    text = f"Rules re-checked: {' and '.join(parts) if parts else 'nothing new'}"
    if cleared:
        text += f", {cleared:,} fixed"
    if failed:
        text += f", {failed} rule{'' if failed == 1 else 's'} could not run"
    return text + "."


def open_counts(dataset: Dataset) -> dict:
    """Open findings of the dataset's active rules: {"error": 3, "flag": 5}."""
    counts = {Rule.ERROR: 0, Rule.FLAG: 0}
    rows = (
        Finding.objects.filter(rule__dataset=dataset, rule__active=True, status=Finding.OPEN)
        .exclude(approval=Finding.APPROVED)
        .values("rule__kind")
        .annotate(total=Count("id"))
    )
    for row in rows:
        counts[row["rule__kind"]] = row["total"]
    return counts
