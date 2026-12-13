"""Screen edits (Phase 13): add, change and delete rows on the Data screen.

Edits wait in a draft until the user presses "Review & save". A draft is an Upload (source
"screen", mode "Screen edits", status "draft") of one person for one dataset, with a small table
next to the dataset, e.g. co_acme._edits_31, one line per row touched:

    action  key                 cells
    change  {"code": "C001"}    {"city": "Mumbai"}        only the cells that were changed
    add     {"code": "C900"}    {"name": "New Co", ...}
    delete  {"code": "C005"}    {}

Review builds the upload's stage table from the saved rows plus these cells, and a table of the
keys to delete (_drop_31). From there it is an ordinary upload: the same checks, counts, preview,
Confirm (change log) and Undo. Mode "Screen edits" deletes only the rows in _drop_31.

Row ID as the key: rows are found by {"row_id": 57}. A new row has no number yet, so in the
draft it gets a stand-in below zero ({"row_id": -1}, -2, …); review blanks it, and Confirm gives
the row its real number.
"""

import json
import logging
import re
from datetime import date, datetime
from decimal import Decimal

from django.db import DataError, connection, transaction
from psycopg import sql

from . import browse
from . import upload as uploads
from .models import ROW_ID, Dataset, DatasetColumn, Upload
from .schema_builder import AS_OF, _run, ensure_case_rules

logger = logging.getLogger(__name__)

ADD, CHANGE, DELETE = "add", "change", "delete"
MAX_TICKED = 10_000  # rows one bulk action may touch ("Tick all 240 rows that match")
SHOWN_USES = 5  # "can't be deleted" lines listed at once
ROWS_IN_TEXT = re.compile(r"rows ((?:\d+, )*\d+)")  # "is in rows 3, 7" (upload._row_list)


class EditRefused(Exception):
    """An edit that can't go into the draft. The message is shown to the user."""

    def __init__(self, text: str):
        super().__init__(text)
        self.text = text


# ---------- keys and values ----------


def _loaded(value):
    """jsonb read with a plain cursor comes back as text."""
    return json.loads(value) if isinstance(value, str) else value


def _jsonable(value):
    """A cell for the draft's JSON: exact numbers as text (12.50 stays 12.50), dates as text."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    return value


def _same_text(value) -> str:
    """One key value compared the way the database compares keys (ignoring capitals)."""
    if isinstance(value, int | float | Decimal) and not isinstance(value, bool):
        return format(Decimal(str(value)).normalize(), "f")
    return str(value).lower()


def key_match(key: dict) -> str:
    """The draft's lookup text of a key: c001 and C001 are the same row."""
    return json.dumps(
        {name: None if value is None else _same_text(value) for name, value in key.items()},
        sort_keys=True,
    )


def key_names(dataset: Dataset) -> list[str]:
    names = [column.name for column in dataset.key_columns()]
    return ([AS_OF] if dataset.is_snapshot else []) + names


def key_of(dataset: Dataset, cells: dict) -> dict:
    """The key part of a whole row, as browse.row_key gives it."""
    return {name: browse._plain(cells.get(name)) for name in key_names(dataset)}


def saved_row(dataset: Dataset, key: dict, lock: bool = False):
    """The saved row with this key (capitals ignored), or None. `lock`: held until the
    transaction ends, so its ctid stays the same (inside transaction.atomic only)."""
    by_name = {column.name: column for column in dataset.columns.all()}
    filters = {}
    for name, value in key.items():
        column = by_name.get(name)
        if name == AS_OF or (name == ROW_ID and dataset.has_row_id):
            filters[name] = value
        elif column is not None and column.data_type == DatasetColumn.TEXT:
            filters[f"{browse.attr(column)}__iexact"] = value
        elif column is not None:
            filters[browse.attr(column)] = value
    found = browse.rows(dataset).filter(**filters)
    return (found.select_for_update() if lock else found).first()


def used_by(dataset: Dataset, keys: list[dict]) -> list[str]:
    """Why these rows can't be deleted: other datasets still link to them, e.g.
    "“C001” can't be deleted: 14 row(s) in Sales use it." [] = they can."""
    key_columns = dataset.own_key_columns()
    if len(key_columns) != 1 or dataset.is_snapshot or not keys:
        return []
    name = key_columns[0].name
    wanted = [key[name] for key in keys if key.get(name) is not None]
    found = []
    for link in dataset.linked_from.select_related("dataset"):
        other = link.dataset
        for shown, uses in _run(
            sql.SQL(
                "SELECT o.{link}::text, count(*) FROM {other} o WHERE o.{link} = ANY(%s) "
                "GROUP BY 1 ORDER BY 1 LIMIT %s"
            ).format(
                link=sql.Identifier(link.name),
                other=sql.Identifier(other.schema, other.table_name),
            ),
            (wanted, SHOWN_USES),
        ):
            found.append(f"“{shown}” can't be deleted: {uses:,} row(s) in {other.name} use it.")
    return found


# ---------- the draft ----------


def draft_of(dataset: Dataset, user: str) -> Upload | None:
    """This person's unsaved screen edits of the dataset (being edited or under review)."""
    return (
        Upload.objects.filter(
            dataset=dataset,
            source_kind=Upload.SCREEN,
            user=user,
            status__in=[Upload.DRAFT, Upload.PREVIEW],
        )
        .order_by("-id")
        .first()
    )


def _edits(draft: Upload) -> sql.Identifier:
    return sql.Identifier(draft.dataset.schema, draft.edits_table)


def start_draft(dataset: Dataset, user: str) -> Upload:
    draft = draft_of(dataset, user)
    if draft is not None:
        return _editable(draft)
    with transaction.atomic():
        # two requests at once (a double click) must not start two drafts
        Dataset.objects.select_for_update().get(pk=dataset.pk)
        draft = draft_of(dataset, user)
        if draft is not None:
            return _editable(draft)
        draft = Upload.objects.create(
            dataset=dataset,
            user=user,
            file_name="Screen edits",
            source_kind=Upload.SCREEN,
            mode=Upload.EDITS,
            status=Upload.DRAFT,
        )
        _run(
            sql.SQL(
                "CREATE TABLE {} (_seq bigserial PRIMARY KEY, action text NOT NULL, "
                "match text NOT NULL UNIQUE, key jsonb NOT NULL, cells jsonb NOT NULL DEFAULT '{{}}')"
            ).format(_edits(draft))
        )
    logger.info("%s started screen edits of %s (upload %s)", user, dataset.name, draft.id)
    return draft


def _editable(draft: Upload) -> Upload:
    """An edit while the review is open sends the draft back to editing (the preview is old)."""
    if draft.status == Upload.PREVIEW:
        back_to_editing(draft)
    return draft


def back_to_editing(draft: Upload) -> None:
    uploads.drop_work_tables(draft)
    draft.status = Upload.DRAFT
    draft.save(update_fields=["status"])


def _save(draft: Upload, entries: list[tuple[str, dict, dict]]) -> None:
    """Put (action, key, cells) lines into the draft. A change of a row already changed (or
    added) adds its cells to the earlier ones; a change of a row marked to delete leaves it
    marked (e.g. "Set a column" on every matching row); a delete or an add replaces the line."""
    if not entries:
        return
    _editable(draft)
    query = sql.SQL(
        "INSERT INTO {edits} AS e (action, match, key, cells) VALUES (%s, %s, %s::jsonb, %s::jsonb) "
        "ON CONFLICT (match) DO UPDATE SET "
        "action = CASE WHEN EXCLUDED.action = 'change' THEN e.action ELSE EXCLUDED.action END, "
        "cells = CASE WHEN EXCLUDED.action <> 'change' THEN EXCLUDED.cells "
        "WHEN e.action = 'delete' THEN e.cells ELSE e.cells || EXCLUDED.cells END, "
        "key = CASE WHEN EXCLUDED.action = 'change' THEN e.key ELSE EXCLUDED.key END"
    ).format(edits=_edits(draft))
    connection.ensure_connection()
    text = query.as_string(connection.connection)
    rows = [
        (
            action,
            key_match(key),
            json.dumps({name: _jsonable(value) for name, value in key.items()}),
            json.dumps({name: _jsonable(value) for name, value in cells.items()}),
        )
        for action, key, cells in entries
    ]
    with connection.cursor() as cursor:
        cursor.executemany(text, rows)


def add_row(draft: Upload, cells: dict) -> None:
    """A new row; `cells` holds every column (key included), already converted."""
    dataset = draft.dataset
    key = key_of(dataset, cells)
    if dataset.keyed_by_row_id:  # no number yet: a stand-in below zero, unique in the draft
        with transaction.atomic():
            # two adds at once (two tabs) must not get the same stand-in
            Upload.objects.select_for_update().get(pk=draft.pk)
            key[ROW_ID] = _next_stand_in(draft)
            _save(
                draft,
                [(ADD, key, {name: value for name, value in cells.items() if name not in key})],
            )
        logger.info("Screen edits %s: new row %s added", draft.id, key)
        return
    found = saved_row(dataset, key)
    if found is not None:
        shown = _key_text(dataset, browse.row_key(dataset, found))
        raise EditRefused(f"{shown} already exists: use Edit instead.")
    names = set(key)
    _save(draft, [(ADD, key, {name: value for name, value in cells.items() if name not in names})])
    logger.info("Screen edits %s: row %s added", draft.id, key)


def _next_stand_in(draft: Upload) -> int:
    """-1, -2, … for new rows of a table keyed by Row ID (never reused within a draft)."""
    _editable(draft)
    return _run(
        sql.SQL("SELECT least(coalesce(min((key->>%s)::bigint), 0), 0) - 1 FROM {}").format(
            _edits(draft)
        ),
        (ROW_ID,),
    )[0][0]


def is_new_row(key: dict) -> bool:
    """A row added in the draft of a table keyed by Row ID (its stand-in number is below 0)."""
    value = key.get(ROW_ID)
    return isinstance(value, int) and value < 0


def change_row(draft: Upload, key: dict, cells: dict) -> None:
    """Only the cells that changed, e.g. {"city": "Mumbai"}."""
    if cells:
        _save(draft, [(CHANGE, key, cells)])


def change_key(draft: Upload, old_key: dict, cells: dict) -> None:
    """A row whose key changes (A100 → A101): delete A100 + add A101 with the row's cells."""
    dataset = draft.dataset
    new_key = key_of(dataset, cells)
    if saved_row(dataset, new_key) is not None:
        raise EditRefused(
            f"{_key_text(dataset, new_key)} already exists, so the key can't be changed to it."
        )
    uses = used_by(dataset, [old_key])
    if uses:
        raise EditRefused(uses[0].replace("can't be deleted", "can't get a new key"))
    names = set(new_key)
    _save(
        draft,
        [
            (DELETE, old_key, {}),
            (ADD, new_key, {name: value for name, value in cells.items() if name not in names}),
        ],
    )
    logger.info("Screen edits %s: key %s changed to %s", draft.id, old_key, new_key)


def delete_rows(draft: Upload, keys: list[dict]) -> None:
    uses = used_by(draft.dataset, keys)
    if uses:
        more = f" (and {len(uses) - 3} more)" if len(uses) > 3 else ""
        raise EditRefused(" ".join(uses[:3]) + more + " Remove those rows first.")
    _save(draft, [(DELETE, key, {}) for key in keys])
    logger.info("Screen edits %s: %s row(s) marked to delete", draft.id, len(keys))


def set_column(draft: Upload, keys: list[dict], column: DatasetColumn, value) -> None:
    _save(draft, [(CHANGE, key, {column.name: value}) for key in keys])
    logger.info("Screen edits %s: %s set on %s row(s)", draft.id, column.name, len(keys))


def forget(draft: Upload, key: dict) -> None:
    """Take one row's edit out of the draft ("Undo this edit", "Remove from draft")."""
    _editable(draft)
    _run(sql.SQL("DELETE FROM {} WHERE match = %s").format(_edits(draft)), (key_match(key),))


def discard(draft: Upload) -> None:
    uploads.cancel(draft)
    logger.info("Screen edits %s of %s discarded", draft.id, draft.dataset.name)


def counts(draft: Upload) -> dict[str, int]:
    """{"add": 1, "change": 3, "delete": 2} (missing actions are 0)."""
    found = dict.fromkeys((ADD, CHANGE, DELETE), 0)
    for action, rows in _run(
        sql.SQL("SELECT action, count(*) FROM {} GROUP BY 1").format(_edits(draft))
    ):
        found[action] = rows
    return found


def entries(draft: Upload, keys: list[dict]) -> dict[str, tuple[str, dict]]:
    """The draft lines of the rows on one page: {key_match: (action, cells)}."""
    matches = [key_match(key) for key in keys]
    if not matches:
        return {}
    return {
        match: (action, _loaded(cells))
        for match, action, cells in _run(
            sql.SQL("SELECT match, action, cells FROM {} WHERE match = ANY(%s)").format(
                _edits(draft)
            ),
            (matches,),
        )
    }


def _key_text(dataset: Dataset, key: dict) -> str:
    """e.g. C001, or C001 (31-03-2026) in a periodic report."""
    if is_new_row(key):
        return f"New row {-key[ROW_ID]}"
    text = browse.key_text(dataset, key)
    if dataset.is_snapshot and key.get(AS_OF):
        text += f" ({date.fromisoformat(str(key[AS_OF])[:10]):%d-%m-%Y})"
    return text


# ---------- review: from the draft to an ordinary upload ----------


def _drop_removed_columns(draft: Upload) -> list[str]:
    """Edits of columns removed from the dataset since: dropped, with a note each, e.g.
    "Region no longer exists: 2 edits dropped." Change lines left with no cells go too."""
    edits = _edits(draft)
    names = {column.name for column in draft.dataset.columns.all()} | {AS_OF}
    notes = []
    for (name,) in _run(sql.SQL("SELECT DISTINCT jsonb_object_keys(cells) FROM {}").format(edits)):
        if name in names:
            continue
        dropped = _run(sql.SQL("SELECT count(*) FROM {} WHERE cells ? %s").format(edits), (name,))[
            0
        ][0]
        _run(sql.SQL("UPDATE {} SET cells = cells - %s").format(edits), (name,))
        notes.append(
            f"{name} no longer exists: {dropped} edit{'s' if dropped != 1 else ''} dropped."
        )
        logger.warning(
            "Screen edits %s: column %s is gone, %s edit(s) dropped", draft.id, name, dropped
        )
    if notes:
        _run(sql.SQL("DELETE FROM {} WHERE action = 'change' AND cells = '{{}}'").format(edits))
    return notes


def _gone_or_taken(draft: Upload, plan: uploads.Plan) -> list[dict]:
    """Rows changed or deleted here that no longer exist, and rows added here that someone else
    added meanwhile. Each problem carries the draft key, for "Remove from draft"."""
    edits, target = _edits(draft), plan.target
    exists = sql.SQL("EXISTS (SELECT 1 FROM {} t WHERE {})").format(
        target, uploads._match(plan.keys, "k", "t")
    )
    found = []
    for seq, action, key in _run(
        sql.SQL(
            "SELECT e._seq, e.action, e.key FROM {edits} e "
            "CROSS JOIN LATERAL jsonb_populate_record(NULL::{target}, e.key) k "
            "WHERE (e.action IN ('change', 'delete') AND NOT {exists}) "
            "OR (e.action = 'add' AND {exists}) ORDER BY 1 LIMIT %s"
        ).format(edits=edits, target=target, exists=exists),
        (uploads.MAX_PROBLEMS,),
    ):
        key = _loaded(key)
        shown = _key_text(draft.dataset, key)
        if action == ADD:
            text = f"{shown} was added by someone else meanwhile: your new row was not used."
        else:
            text = f"{shown} no longer exists: your change was not used."
        found.append({**uploads.problem(text, None, shown), "edit_key": browse.key_json(key)})
    return found


def _named(draft: Upload, problems: list[dict]) -> list[dict]:
    """The checks count rows by the draft's line numbers; the user knows rows by their key:
    "Email “a@b” is in rows 12, 15" → "… is in rows C001, C007", with "Remove from draft"."""
    keys = {
        seq: _loaded(key)
        for seq, key in _run(sql.SQL("SELECT _seq, key FROM {}").format(_edits(draft)))
    }

    def shown(seq: int) -> str:
        return _key_text(draft.dataset, keys[seq]) if seq in keys else str(seq)

    named = []
    for item in problems:
        seq = item.get("row")
        if seq in keys:
            item = {**item, "key": shown(seq), "edit_key": browse.key_json(keys[seq])}
        text = ROWS_IN_TEXT.sub(
            lambda found: "rows " + ", ".join(shown(int(n)) for n in found.group(1).split(", ")),
            item["text"],
        )
        named.append({**item, "row": None, "text": text})
    return named


def review(draft: Upload) -> list[str]:
    """Build the stage and preview tables from the draft; the draft goes to "preview".
    Returns notes to show (edits of removed columns). Raises UploadProblems."""
    try:
        return _review(draft)
    except DataError as error:  # e.g. "abc" typed when Qty was Text; Qty is now a number
        logger.warning("Screen edits %s don't fit the columns any more: %s", draft.id, error)
        detail = str(error).splitlines()[0]
        raise uploads.UploadProblems(
            [
                uploads.problem(
                    f"Some edits no longer fit their column ({detail}): the dataset's definition "
                    "changed since. Undo those edits on the Data screen, or Discard all edits."
                )
            ]
        ) from error


def _review(draft: Upload) -> list[str]:
    dataset = Dataset.objects.get(pk=draft.dataset_id)
    draft.dataset = dataset
    notes = _drop_removed_columns(draft)
    if not any(counts(draft).values()):
        raise uploads.UploadProblems([uploads.problem("There are no edits to save.")])
    mapping = {column.name: column.name for column in dataset.columns.all()}
    plan = uploads.plan_for(dataset, mapping)
    edits, target, stage = _edits(draft), plan.target, plan.stage(draft)
    problems = _gone_or_taken(draft, plan)
    if problems:
        raise uploads.UploadProblems(problems)
    columns = plan.stage_columns  # with row_id when Row ID is the key
    names = sql.SQL(", ").join(sql.Identifier(column.name) for column in columns)
    r_names = sql.SQL(", ").join(sql.Identifier("r", column.name) for column in columns)
    with transaction.atomic():
        uploads._lock(dataset)
        look_alikes = ensure_case_rules(plan.state)
        if look_alikes:
            raise uploads.UploadProblems([uploads.problem(text) for text in look_alikes])
        uploads._ensure_changes_table(dataset)
        uploads.drop_work_tables(draft)
        draft.mode = Upload.EDITS
        _run(
            sql.SQL("CREATE UNLOGGED TABLE {} (_row_no bigint NOT NULL, {})").format(
                stage,
                sql.SQL(", ").join(
                    sql.SQL("{} {}").format(sql.Identifier(column.name), sql.SQL(column.pg_type))
                    for column in columns
                ),
            )
        )
        _run(  # changed rows: the saved row with the draft's cells on top
            sql.SQL(
                "INSERT INTO {stage} (_row_no, {names}) SELECT e._seq, {r_names} FROM {edits} e "
                "CROSS JOIN LATERAL jsonb_populate_record(NULL::{target}, e.key) k "
                "JOIN {target} t ON {match} "
                "CROSS JOIN LATERAL jsonb_populate_record(t, e.cells) r WHERE e.action = 'change'"
            ).format(
                stage=stage,
                names=names,
                r_names=r_names,
                edits=edits,
                target=target,
                match=uploads._match(plan.keys, "k", "t"),
            )
        )
        _run(  # new rows
            sql.SQL(
                "INSERT INTO {stage} (_row_no, {names}) SELECT e._seq, {r_names} FROM {edits} e "
                "CROSS JOIN LATERAL jsonb_populate_record(NULL::{target}, e.key || e.cells) r "
                "WHERE e.action = 'add'"
            ).format(stage=stage, names=names, r_names=r_names, edits=edits, target=target)
        )
        if plan.by_row_id:  # new rows: the stand-in numbers go, Confirm gives real ones
            _run(
                sql.SQL("UPDATE {} SET {} = NULL WHERE {} < 0").format(
                    stage, sql.Identifier(ROW_ID), sql.Identifier(ROW_ID)
                )
            )
        _run(  # the keys to delete
            sql.SQL(
                "CREATE UNLOGGED TABLE {drop} AS SELECT {k_keys} FROM {edits} e "
                "CROSS JOIN LATERAL jsonb_populate_record(NULL::{target}, e.key) k "
                "WHERE e.action = 'delete'"
            ).format(
                drop=uploads._ident(dataset, draft.deletes_table),
                k_keys=sql.SQL(", ").join(sql.Identifier("k", column.name) for column in plan.keys),
                edits=edits,
                target=target,
            )
        )
        problems = uploads._check(draft, plan, Upload.EDITS, cells_ok=True)
        if problems:
            raise uploads.UploadProblems(_named(draft, problems[: uploads.MAX_PROBLEMS]))
        uploads._count(draft, plan, Upload.EDITS)
        uploads._build_preview(draft, plan, Upload.EDITS)
        previous = uploads.latest_done(dataset)
        draft.mapping = mapping
        draft.problems = []
        draft.status = Upload.PREVIEW
        draft.base_upload_id = previous.id if previous else None
        draft.definition_at = dataset.updated_at
        draft.save()
    logger.info(
        "Screen edits %s of %s under review: %s new, %s changed, %s deleted",
        draft.id, dataset.name, draft.added, draft.changed, draft.deleted,
    )  # fmt: skip
    return notes


def overwrite_warning(dataset: Dataset) -> str:
    """Decision 10: a dataset usually filled by Full refresh or a recipe may lose these edits."""
    previous = (
        Upload.objects.filter(dataset=dataset, status=Upload.DONE)
        .exclude(source_kind=Upload.SCREEN)
        .order_by("-confirmed_at", "-id")
        .first()
    )
    if previous is None:
        return ""
    if previous.recipe_used:
        return "This dataset is filled by a recipe. The next recipe run may undo edits made here."
    if previous.mode == Upload.FULL_REFRESH:
        return "This dataset is filled by Full refresh. The next Full refresh may undo edits made here."
    return ""
