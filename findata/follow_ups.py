"""Follow-up columns on periodic reports (Phase 34).

A periodic report, e.g. Receivables, may have columns people type on screen: Remarks, Expected
date, Expected amount. Uploads never fill or wipe them. Each row is allotted to a person, who
sees and edits only their own rows on the latest As-of date; managers see and allot all.

Example, matched on Party + Bill no:
    12-12  INV-102 ABC   Ravi types: Expected date 20-12, Remarks "waiting for GST credit"
    13-12  the new list is uploaded: INV-102 ABC takes 20-12 and the remark (carry_over)
           two rows "INV-7 XYZ" on both dates: copied 1st -> 1st, 2nd -> 2nd (Row ID order)
           two rows "INV-9 XYZ" on 12-12, three on 13-12: left blank, marked "Please re-check"

Allotting: rules (a saved filter -> a person, top to bottom, the first match wins) run on the
latest date after every upload and whenever a rule changes. A row allotted by hand keeps its
person (rules leave it alone) and carries it to the next dates.

The host says who the people are and who manages, through two optional hooks:
    FOLLOW_UP_PEOPLE(request) -> [("12", "Ravi"), ...]   default: active Django users
    FOLLOW_UP_MANAGER(request) -> bool                   default: staff users
A person's id is their Django user id (FinData runs inside the host with one login).
"""

import logging
from dataclasses import dataclass
from datetime import date

from django.contrib.auth import get_user_model
from django.db import transaction
from psycopg import sql

from findata.core.loading import UploadRejected

from . import browse, edit_forms, edits
from .company import _hook
from .models import (
    ALLOTTED_TO,
    OWNER,
    OWNER_BY_HAND,
    RECHECK,
    ROW_ID,
    AllotRule,
    Dataset,
    DatasetColumn,
    FollowUpLog,
)
from .schema_builder import AS_OF, _run, match_expr, table_exists
from .upload import CHANGES, LOCK_SPACE, display

logger = logging.getLogger(__name__)

ALLOTTED_LABEL = "Allotted to"
MAX_TEXT = 2000  # a typed remark
MAX_RULES = 50


class FollowUpRefused(Exception):
    """Shown to the user as it is, e.g. "This row is allotted to Priya, not to you." """

    def __init__(self, text: str):
        super().__init__(text)
        self.text = text


# ---------- people (host hooks) ----------


def _default_people() -> list[tuple[str, str]]:
    users = get_user_model().objects.filter(is_active=True).order_by("username")
    return [(str(user.pk), user.get_full_name() or user.get_username()) for user in users]


def people(request) -> list[tuple[str, str]]:
    """Who rows can be allotted to: [("12", "Ravi"), ...]. A failing hook falls back to the
    active users, so the page still opens."""
    hook = _hook("FOLLOW_UP_PEOPLE")
    if hook is None:
        return _default_people()
    try:
        return [(str(person_id), str(name)) for person_id, name in hook(request)]
    except Exception:  # the host's own code: the page must still open
        logger.exception("FINDATA FOLLOW_UP_PEOPLE hook failed; using the active users")
        return _default_people()


def is_manager(request) -> bool:
    """Managers see every row, allot rows and keep the rules. A failing hook means "no"."""
    hook = _hook("FOLLOW_UP_MANAGER")
    if hook is None:
        return bool(getattr(request.user, "is_staff", False))
    try:
        return bool(hook(request))
    except Exception:  # the host's own code: the safe answer
        logger.exception("FINDATA FOLLOW_UP_MANAGER hook failed; treating the user as no manager")
        return False


def me(request) -> str:
    """The signed-in person's id, as allotted rows store it ("" when not signed in)."""
    user = getattr(request, "user", None)
    return str(user.pk) if user is not None and user.is_authenticated else ""


def user_name(request) -> str:
    user = getattr(request, "user", None)
    return user.get_username() if user is not None and user.is_authenticated else ""


# ---------- reading ----------


def _table(dataset: Dataset) -> sql.Identifier:
    return sql.Identifier(dataset.schema, dataset.table_name)


def _lock(dataset: Dataset) -> None:
    """Wait for an upload of this report to finish (the lock Confirm takes), so a save never
    lands on a date that is no longer the latest while the next date is carried over."""
    _run(sql.SQL("SELECT pg_advisory_xact_lock(%s, %s)"), (LOCK_SPACE, dataset.id))


def latest_date(dataset: Dataset) -> date | None:
    """The newest As-of date with rows: the only date people can edit."""
    if not table_exists(dataset.schema, dataset.table_name):
        return None
    return _run(sql.SQL("SELECT max({}) FROM {}").format(sql.Identifier(AS_OF), _table(dataset)))[
        0
    ][0]


def rows_on(dataset: Dataset, day: date | None):
    """The rows of one date (none without a date), with the follow-up system fields."""
    found = browse.rows(dataset)
    return found.filter(**{AS_OF: day}) if day else found.none()


def my_rows(dataset: Dataset, day: date | None, person_id: str):
    return rows_on(dataset, day).filter(_owner=person_id)


def counts(dataset: Dataset, person_id: str = "") -> dict[str, int]:
    """{"rows", "mine", "not_allotted", "recheck"} on the latest date."""
    day = latest_date(dataset)
    rows = rows_on(dataset, day)
    return {
        "day": day,
        "rows": rows.count(),
        "mine": rows.filter(_owner=person_id).count() if person_id else 0,
        "not_allotted": rows.filter(_owner__isnull=True).count(),
        "recheck": rows.filter(_recheck=True).count(),
    }


def datasets_for(company_key: str, person_id: str, manager: bool) -> list[dict]:
    """The company's reports with follow-ups, for "My follow-ups": [{"dataset", "day",
    "rows", "mine", "not_allotted", "recheck"}]. A person sees only reports with rows of theirs."""
    found = []
    for dataset in Dataset.objects.filter(
        company_key=company_key, kind=Dataset.SNAPSHOT
    ).prefetch_related("columns"):
        if not dataset.has_follow_ups:
            continue
        numbers = counts(dataset, person_id)
        if manager or numbers["mine"]:
            found.append({"dataset": dataset, **numbers})
    return found


# ---------- after an upload: carry yesterday's values over, then allot ----------


def after_upload(dataset: Dataset, upload_id: int) -> None:
    """Runs inside the upload's Confirm: for each date it brought, rows new on that date take
    the follow-up values of the same rows the day before (or of the same date's old rows when
    that date was uploaded again); then the rules allot the latest date."""
    if not dataset.has_follow_ups:
        return
    days = [
        day
        for (day,) in _run(
            sql.SQL("SELECT DISTINCT {} FROM {} WHERE _batch_id = %s").format(
                sql.Identifier(AS_OF), _table(dataset)
            ),
            (upload_id,),
        )
    ]
    for day in sorted(days):
        removed, earlier = _sources(dataset, upload_id, day)
        if removed is not None:  # the date was uploaded again: its own old rows first
            carry_over(dataset, upload_id, day, removed)
        if earlier is not None:  # rows that date never had take the date before's values
            carry_over(dataset, upload_id, day, earlier, skip=removed)
    latest = latest_date(dataset)
    if latest in days:
        apply_rules(dataset, latest)


def _value_names(dataset: Dataset) -> list[str]:
    return [column.name for column in dataset.follow_up_columns()]


def _fresh(dataset: Dataset, alias: str) -> sql.Composable:
    """A row with nothing typed and nobody allotted: only these take yesterday's values."""
    names = [*_value_names(dataset), ALLOTTED_TO, OWNER]
    blanks = [sql.SQL("{} IS NULL").format(sql.Identifier(alias, name)) for name in names]
    blanks.append(sql.SQL("NOT COALESCE({}, false)").format(sql.Identifier(alias, OWNER_BY_HAND)))
    return sql.SQL(" AND ").join(blanks)


def _sources(dataset: Dataset, upload_id: int, day: date) -> tuple:
    """Where the values come from: (the same date's rows this upload removed, when that date
    was uploaded again; the nearest earlier date). Each is (SELECT, parameters) or None."""
    removed_source = earlier = None
    changes = sql.Identifier(dataset.schema, CHANGES)
    removed = sql.SQL(
        "SELECT r.* FROM {c} c CROSS JOIN LATERAL jsonb_populate_record(NULL::{t}, c.old) r "
        "WHERE c.upload_id = %s AND c.action = 'deleted' AND r.{as_of} = %s"
    ).format(c=changes, t=_table(dataset), as_of=sql.Identifier(AS_OF))
    if (
        table_exists(dataset.schema, CHANGES)
        and _run(sql.SQL("SELECT EXISTS ({})").format(removed), (upload_id, day))[0][0]
    ):
        removed_source = (removed, [upload_id, day])
    before = _run(
        sql.SQL("SELECT max({0}) FROM {1} WHERE {0} < %s").format(
            sql.Identifier(AS_OF), _table(dataset)
        ),
        (day,),
    )[0][0]
    if before is not None:
        earlier = (
            sql.SQL("SELECT * FROM {} WHERE {} = %s").format(
                _table(dataset), sql.Identifier(AS_OF)
            ),
            [before],
        )
    return removed_source, earlier


def _added_by(dataset: Dataset, alias: str) -> sql.Composable:
    """True for a row the upload (its id is the parameter) added: a changed row keeps what
    people typed, even when they cleared it on purpose."""
    names = [AS_OF] + [column.name for column in dataset.key_columns()]
    return sql.SQL(
        "EXISTS (SELECT 1 FROM {c} c CROSS JOIN LATERAL jsonb_populate_record(NULL::{t}, c.key) r "
        "WHERE c.upload_id = %s AND c.action = 'added' AND {same})"
    ).format(
        c=sql.Identifier(dataset.schema, CHANGES),
        t=_table(dataset),
        same=sql.SQL(" AND ").join(
            sql.SQL("r.{0} = {1}.{0}").format(sql.Identifier(name), sql.Identifier(alias))
            for name in names
        ),
    )


def carry_over(dataset: Dataset, upload_id: int, day: date, source, skip=None) -> None:
    """Copy one source's follow-up values onto the rows of `day` this upload added. `skip`:
    leave rows that match a row of that source (they were on this date before, and a blank
    there was meant)."""
    match = dataset.match_columns()
    if not match:
        return
    source_sql, source_params = source
    order_names = [ROW_ID] if dataset.has_row_id else [c.name for c in dataset.own_key_columns()]
    names = _value_names(dataset)
    m = [sql.Identifier(f"m{index}") for index in range(len(match))]

    def numbered(alias: str) -> sql.Composable:
        """match values m0, m1… plus rn (place among look-alikes) and cnt (how many)."""
        exprs = [match_expr(column, alias) for column in match]
        partition = sql.SQL(", ").join(exprs)
        order = sql.SQL(", ").join(sql.Identifier(alias, name) for name in order_names)
        return sql.SQL(
            "{cols}, row_number() OVER (PARTITION BY {p} ORDER BY {o}) AS rn, "
            "count(*) OVER (PARTITION BY {p}) AS cnt"
        ).format(
            cols=sql.SQL(", ").join(
                sql.SQL("{} AS {}").format(expr, alias_name)
                for expr, alias_name in zip(exprs, m, strict=True)
            ),
            p=partition,
            o=order,
        )

    carried = [*names, OWNER, ALLOTTED_TO, OWNER_BY_HAND]
    ctes = sql.SQL(
        "WITH s AS (SELECT {s_cols}, {s_vals} FROM ({source}) src), "
        "t AS (SELECT tt.ctid AS tid, {t_cols} FROM {table} tt WHERE tt.{as_of} = %s) "
    ).format(
        s_cols=numbered("src"),
        s_vals=sql.SQL(", ").join(sql.Identifier("src", name) for name in carried),
        source=source_sql,
        t_cols=numbered("tt"),
        table=_table(dataset),
        as_of=sql.Identifier(AS_OF),
    )
    same_group = sql.SQL(" AND ").join(
        sql.SQL("t.{0} IS NOT DISTINCT FROM s.{0}").format(name) for name in m
    )
    fresh = _fresh(dataset, "x")
    scope = sql.SQL("x.ctid = t.tid AND x.{} = %s AND {} AND {}").format(
        sql.Identifier(AS_OF), _added_by(dataset, "x"), fresh
    )
    scope_params = [day, upload_id]
    if skip is not None:
        seen = sql.SQL(" AND ").join(
            sql.SQL("{} IS NOT DISTINCT FROM {}").format(
                match_expr(column, "e"), match_expr(column, "x")
            )
            for column in match
        )
        scope += sql.SQL(" AND NOT EXISTS (SELECT 1 FROM ({}) e WHERE {})").format(skip[0], seen)
        scope_params += skip[1]
    params = [*source_params, day]
    by_hand = sql.SQL("COALESCE(s.{}, false)").format(sql.Identifier(OWNER_BY_HAND))
    sets = [sql.SQL("{0} = s.{0}").format(sql.Identifier(name)) for name in names]
    sets += [
        sql.SQL("{0} = CASE WHEN {1} THEN s.{0} END").format(sql.Identifier(name), by_hand)
        for name in (OWNER, ALLOTTED_TO)
    ]
    sets.append(sql.SQL("{} = CASE WHEN {} THEN true END").format(
        sql.Identifier(OWNER_BY_HAND), by_hand
    ))  # fmt: skip
    sets.append(sql.SQL("{} = NULL").format(sql.Identifier(RECHECK)))
    _run(
        ctes
        + sql.SQL(
            "UPDATE {table} x SET {sets} FROM t JOIN s ON {same} AND t.rn = s.rn "
            "AND t.cnt = s.cnt WHERE {scope}"
        ).format(
            table=_table(dataset), sets=sql.SQL(", ").join(sets), same=same_group, scope=scope
        ),
        (*params, *scope_params),
    )
    had_values = sql.SQL(" OR ").join(
        [sql.SQL("s.{} IS NOT NULL").format(sql.Identifier(name)) for name in names] + [by_hand]
    )
    _run(
        ctes
        + sql.SQL(
            "UPDATE {table} x SET {recheck} = true FROM t WHERE {scope} AND EXISTS "
            "(SELECT 1 FROM s WHERE {same} AND s.cnt <> t.cnt AND ({had}))"
        ).format(
            table=_table(dataset),
            recheck=sql.Identifier(RECHECK),
            scope=scope,
            same=same_group,
            had=had_values,
        ),
        (*params, *scope_params),
    )
    logger.info("Follow-ups of %s carried over to %s", dataset.name, day)


# ---------- allot rules ----------


def rule_where(dataset: Dataset, filters: list) -> tuple[sql.Composable, list]:
    """A rule's filters as a WHERE (Phase 30's filters). Raises UploadRejected with a plain
    message, e.g. a column that is gone."""
    from .transform_company import _filter_columns, _filter_where  # they import upload, as we do

    data = {column.name for column in dataset.data_columns()}
    usable = {
        label.casefold()
        for label, (stored, _) in _filter_columns(dataset).items()
        if stored in data
    }
    for item in filters:
        wanted = str(item.get("column", ""))
        if wanted.casefold() not in usable:
            logger.info("Allot rule refused on %s: column %s", dataset.name, wanted[:40])
            raise UploadRejected(
                f"A rule can filter only on the report's own columns: “{wanted}” isn't one "
                "(follow-up columns and Allotted to can't be used)."
            )
    where = _filter_where(dataset, filters)
    if where is None:
        raise UploadRejected("Add at least one filter line, e.g. Area is one of Pune.")
    return where


def rule_problem(rule: AllotRule) -> str:
    """Why a saved rule can't run now ("" = it can)."""
    try:
        rule_where(rule.dataset, rule.filters)
    except UploadRejected as error:
        return str(error)
    return ""


def apply_rules(dataset: Dataset, day: date | None = None) -> int:
    """Allot the rows of `day` (default: the latest date) that nobody allotted by hand, by the
    rules, top to bottom; a row no rule takes is "not allotted". Returns the rows changed."""
    day = day or latest_date(dataset)
    if day is None or not dataset.has_follow_ups:
        return 0
    whens = []
    for rule in dataset.allot_rules.all():
        try:
            condition, params = rule_where(dataset, rule.filters)
        except UploadRejected as error:
            logger.warning("Allot rule %s of %s skipped: %s", rule.id, dataset.name, error)
            continue
        whens.append((condition, params, rule))
    owner_case, owner_params = _case(whens, lambda rule: rule.person_id)
    name_case, name_params = _case(whens, lambda rule: rule.person_name)
    changed = _run(
        sql.SQL(
            "WITH done AS (UPDATE {t} SET {owner} = {owner_case}, {allotted} = {name_case} "
            "WHERE {as_of} = %s AND NOT COALESCE({by_hand}, false) "
            "AND ({owner} IS DISTINCT FROM {owner_case} OR {allotted} IS DISTINCT FROM {name_case}) "
            "RETURNING 1) SELECT count(*) FROM done"
        ).format(
            t=_table(dataset),
            owner=sql.Identifier(OWNER),
            allotted=sql.Identifier(ALLOTTED_TO),
            owner_case=owner_case,
            name_case=name_case,
            as_of=sql.Identifier(AS_OF),
            by_hand=sql.Identifier(OWNER_BY_HAND),
        ),
        (*owner_params, *name_params, day, *owner_params, *name_params),
    )[0][0]
    logger.info("Allot rules of %s on %s: %s row(s) changed", dataset.name, day, changed)
    return changed


def _case(whens: list, value_of) -> tuple[sql.Composable, list]:
    """CASE WHEN rule 1 THEN its value WHEN rule 2 … ELSE NULL END, with its parameters."""
    if not whens:
        return sql.SQL("NULL::text"), []
    parts, params = [], []
    for condition, condition_params, rule in whens:
        parts.append(sql.SQL("WHEN {} THEN %s").format(condition))
        params.extend([*condition_params, value_of(rule)])
    return sql.SQL("(CASE {} END)").format(sql.SQL(" ").join(parts)), params


def save_rule(dataset: Dataset, filters: list, person: tuple[str, str], user: str) -> AllotRule:
    """A new rule at the bottom of the list; the latest date is allotted again at once."""
    rule_where(dataset, filters)  # refuses a rule that can't run
    if dataset.allot_rules.count() >= MAX_RULES:
        raise UploadRejected(f"A report can have at most {MAX_RULES} allot rules.")
    last = dataset.allot_rules.order_by("-position").values_list("position", flat=True).first()
    with transaction.atomic():
        _lock(dataset)
        rule = AllotRule.objects.create(
            dataset=dataset,
            position=(last or 0) + 1,
            filters=filters,
            person_id=person[0],
            person_name=person[1],
            created_by=user,
        )
        apply_rules(dataset)
    logger.info("%s added allot rule %s to %s", user, rule.id, dataset.name)
    return rule


def delete_rule(rule: AllotRule, user: str) -> None:
    dataset, rule_id = rule.dataset, rule.id
    with transaction.atomic():
        _lock(dataset)
        rule.delete()
        apply_rules(dataset)
    logger.info("%s deleted allot rule %s of %s", user, rule_id, dataset.name)


def move_rule(rule: AllotRule, step: int, user: str) -> None:
    """Up (-1) or down (+1) one place: which rule wins when a row matches two."""
    rules = list(rule.dataset.allot_rules.all())
    index = next(i for i, item in enumerate(rules) if item.pk == rule.pk)
    other = index + step
    if not 0 <= other < len(rules):
        return
    rules[index], rules[other] = rules[other], rules[index]
    with transaction.atomic():
        _lock(rule.dataset)
        for position, item in enumerate(rules, start=1):
            if item.position != position:
                AllotRule.objects.filter(pk=item.pk).update(position=position)
        apply_rules(rule.dataset)
    logger.info("%s moved allot rule %s of %s", user, rule.id, rule.dataset.name)


# ---------- allot by hand ----------


def allot(dataset: Dataset, keys: list[dict], person: tuple[str, str] | None, user: str) -> int:
    """Allot these rows of the latest date to `person` by hand (they keep that person over the
    rules, also on the next dates). person None: back to the rules. Returns the rows changed."""
    done = 0
    with transaction.atomic():
        _lock(dataset)
        day = latest_date(dataset)
        if day is None:
            raise FollowUpRefused("Nothing is loaded yet.")
        for key in keys:
            if str(key.get(AS_OF)) != day.isoformat():
                raise FollowUpRefused(
                    "Only the latest date's rows can be allotted. Reload the page."
                )
            row = edits.saved_row(dataset, key, lock=True)
            if row is None:
                continue
            old = row.allotted_to or ""
            new = person[1] if person else ""
            _run(
                sql.SQL(
                    "UPDATE {} SET {} = %s, {} = %s, {} = %s WHERE ctid = %s::tid"
                ).format(
                    _table(dataset),
                    sql.Identifier(OWNER),
                    sql.Identifier(ALLOTTED_TO),
                    sql.Identifier(OWNER_BY_HAND),
                ),
                (person[0] if person else None, person[1] if person else None,
                 True if person else None, row._rowid),
            )  # fmt: skip
            done += 1
            if old != new or person is None:
                _log(dataset, row, ALLOTTED_LABEL, old, new or "(by the rules)", user)
        if person is None:
            apply_rules(dataset, day)
    logger.info("%s allotted %s row(s) of %s to %s", user, done, dataset.name, person)
    return done


# ---------- typing the values ----------


@dataclass
class Typed:
    """What a person typed on one row: values by column name, and errors by column name."""

    values: dict
    errors: dict


def read_row(dataset: Dataset, post, prefix: str = "fu_") -> Typed:
    """The follow-up inputs of one row, converted (1,500.50 → 1500.50, a pick-list choice in
    its own spelling)."""
    found, errors = {}, {}
    for column in dataset.follow_up_columns():
        text = (post.get(prefix + column.name) or "").strip()
        if column.choices and text:
            choice = next((c for c in column.choices if c.casefold() == text.casefold()), None)
            if choice is None:
                errors[column.name] = f"Pick one of: {', '.join(column.choices)}."
                continue
            found[column.name] = choice
            continue
        if column.data_type == DatasetColumn.TEXT and len(text) > MAX_TEXT:
            errors[column.name] = f"At most {MAX_TEXT:,} characters."
            continue
        value, error = edit_forms.read_one(column, text)
        if error:
            errors[column.name] = error
        else:
            found[column.name] = value
    return Typed(found, errors)


def can_edit_row(row, person_id: str, manager: bool) -> bool:
    return manager or (bool(person_id) and row._owner == person_id)


def save_row(dataset: Dataset, key: dict, typed: dict, person_id: str, manager: bool, user: str):
    """Save one row's follow-up values at once, logging each change (old → new). Only the
    latest date; a person only their own rows (managers any). Returns the changed labels."""
    columns = dataset.follow_up_columns()
    with transaction.atomic():
        _lock(dataset)
        day = latest_date(dataset)
        if day is None or str(key.get(AS_OF)) != day.isoformat():
            raise FollowUpRefused(
                "Only the latest date can be changed: a newer list was uploaded. Reload the page."
            )
        row = edits.saved_row(dataset, key, lock=True)
        if row is None:
            raise FollowUpRefused("This row is no longer in the list. Reload the page.")
        if not can_edit_row(row, person_id, manager):
            who = row.allotted_to or "nobody yet"
            raise FollowUpRefused(f"This row is allotted to {who}, not to you.")
        changed = []
        for column in columns:
            if column.name not in typed:
                continue
            old = getattr(row, browse.attr(column))
            new = typed[column.name]
            if values_equal(old, new):
                continue
            changed.append((column, old, new))
        if not changed:
            return []
        sets = [sql.SQL("{} = %s").format(sql.Identifier(c.name)) for c, _, _ in changed]
        sets.append(sql.SQL("{} = NULL").format(sql.Identifier(RECHECK)))
        _run(
            sql.SQL("UPDATE {} SET {}, _updated_at = now() WHERE ctid = %s::tid").format(
                _table(dataset), sql.SQL(", ").join(sets)
            ),
            (*[new for _, _, new in changed], row._rowid),
        )
        for column, old, new in changed:
            _log(dataset, row, column.label, _shown(column, old), _shown(column, new), user)
    logger.info("%s saved %s follow-up value(s) on %s", user, len(changed), dataset.name)
    return [column.label for column, _, _ in changed]


def mark_checked(dataset: Dataset, key: dict, person_id: str, manager: bool) -> None:
    """ "Looks right": take the Please re-check mark off without changing a value."""
    with transaction.atomic():
        _lock(dataset)
        row = edits.saved_row(dataset, key, lock=True)
        if row is None or not can_edit_row(row, person_id, manager):
            raise FollowUpRefused("This row can't be changed by you now. Reload the page.")
        _run(
            sql.SQL("UPDATE {} SET {} = NULL WHERE ctid = %s::tid").format(
                _table(dataset), sql.Identifier(RECHECK)
            ),
            (row._rowid,),
        )


def values_equal(old, new) -> bool:
    if old in (None, "") and new in (None, ""):
        return True
    return old == new


def _shown(column: DatasetColumn, value) -> str:
    return display(value) if value not in (None, "") else ""


# ---------- history ----------


def match_text(dataset: Dataset, row) -> str:
    """The row's match values, the same on every date: "abc traders + inv-102"."""
    return _match_text([getattr(row, browse.attr(c)) for c in dataset.match_columns()])


def _match_text(found: list) -> str:
    parts = []
    for value in found:
        value = browse._plain(value)
        parts.append(str(value).casefold() if value is not None else "")
    return " + ".join(parts)[:500]


def _log(dataset: Dataset, row, label: str, old: str, new: str, user: str) -> None:
    FollowUpLog.objects.create(
        dataset=dataset,
        as_of=getattr(row, AS_OF),
        row_key=match_text(dataset, row),
        column=label,
        old=old,
        new=new,
        by=user,
    )


def history(dataset: Dataset, row) -> list[FollowUpLog]:
    """Every change to this row's follow-ups, over all dates (newest first, at most 200)."""
    return list(dataset.follow_up_log.filter(row_key=match_text(dataset, row))[:200])


def typed_since(upload) -> int:
    """Rows this upload added on which someone typed follow-up values since: an undo removes
    them (the history keeps what was typed). Values only carried over don't count."""
    dataset = upload.dataset
    if not dataset.has_follow_ups or not upload.added or upload.confirmed_at is None:
        return 0
    typed = set(
        dataset.follow_up_log.filter(at__gt=upload.confirmed_at)
        .exclude(column=ALLOTTED_LABEL)
        .values_list("as_of", "row_key")
    )
    if not typed or not table_exists(dataset.schema, CHANGES):
        return 0
    match = [column.name for column in dataset.match_columns()]
    added = _run(
        sql.SQL("SELECT t.{as_of}, {cols} FROM {t} t WHERE {added}").format(
            as_of=sql.Identifier(AS_OF),
            cols=sql.SQL(", ").join(sql.Identifier("t", name) for name in match),
            t=_table(dataset),
            added=_added_by(dataset, "t"),
        ),
        (upload.id,),
    )
    return sum(1 for day, *found in added if (day, _match_text(found)) in typed)
