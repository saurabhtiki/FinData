"""Run a rule and keep its findings.

The rule's SQL returns one row per broken row:
    row_key  (required) the row's key: write _row_key AS row_key
    message  (optional) what is wrong, e.g. 'Cash balance is -500'
    amount   (optional) a number to sort by, e.g. the balance
    details  (optional) more text
A broken row becomes an open Finding. Seen again → updated (a cleared one opens again). Open
but no longer broken → cleared. A waived one stays waived.
"""

import logging
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from .. import conf
from ..models import Dataset, Finding, Rule, RuleRun, Upload
from . import sources
from .sources import ROW_KEY, RuleError
from .sqlguard import SqlRefused
from .sqlguard import run as run_guarded

logger = logging.getLogger(__name__)

OUTPUT_KEY = "row_key"
SAVED_FIELDS = ["message", "details", "amount", "row_data", "status", "last_seen", "cleared_at"]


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


def find(dataset: Dataset, sql: str, settings: dict | None = None) -> Found:
    """Run the SQL on the dataset's saved rows. Raises SqlRefused or RuleError (messages for
    the user). Used by saved rules and by the preview while a rule is being written."""
    data = sources.load(dataset)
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
        _add_row_copies(data, found)
        return found
    finally:
        data.connection.close()


def _add_row_copies(data, found: Found) -> None:
    """A copy of each broken row (all its own columns), so a finding still shows the row."""
    if not found.rows:
        return
    cursor = data.connection.execute(
        f"SELECT * FROM ({data.plain_select}) WHERE {ROW_KEY} IN (SELECT unnest(?))",
        [list(found.rows)],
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
        existing = {item.row_key: item for item in Finding.objects.filter(rule=rule)}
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


def run_rule(rule: Rule, trigger: str = RuleRun.MANUAL, upload: Upload | None = None) -> RuleRun:
    """Run a saved rule (no AI) and update its findings. A rule that can't run is recorded as
    failed with the reason; nothing is raised for a bad rule."""
    run = RuleRun(rule=rule, trigger=trigger, upload=upload)
    try:
        found = find(rule.dataset, rule.sql, rule.settings)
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
    to it, which can read its columns)."""
    own = Q(dataset=dataset)
    linked = Q(dataset__columns__references=dataset)  # e.g. Sales rules read Customers' columns
    rules = Rule.objects.filter(own | linked, active=True, auto_run=True)
    return list(rules.distinct())


def open_counts(dataset: Dataset) -> dict:
    """Open findings of the dataset's active rules: {"error": 3, "flag": 5}."""
    counts = {Rule.ERROR: 0, Rule.FLAG: 0}
    rows = (
        Finding.objects.filter(rule__dataset=dataset, rule__active=True, status=Finding.OPEN)
        .values("rule__kind")
        .annotate(total=Count("id"))
    )
    for row in rows:
        counts[row["rule__kind"]] = row["total"]
    return counts
