"""Follow-up screens (Phase 34, 36): "My follow-ups" (the reports with rows for me), a report's
follow-up rows (type the values; Save per row or Save all; tick rows and Set a column) and the
Allot page (managers only: filter the table, tick, allot to a person, or save the table's filter
as a rule). See follow_ups.py."""

import hashlib
import json
import logging

from django.contrib import messages
from django.http import Http404, HttpResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from django_datatable.datatable import table_response

from findata.core.loading import UploadRejected

from . import access, actions, browse, edit_forms, edits, follow_ups
from .browse_views import page_context, row_action_menu
from .models import ALLOTTED_TO, AllotRule, Dataset, DatasetColumn, RowPick
from .views import _own_dataset, _page, company_required

logger = logging.getLogger(__name__)

MINE, ALL, NOT_ALLOTTED, RECHECK = "mine", "all", "not_allotted", "recheck"
SHOWS = {
    MINE: ("Mine", "Rows allotted to you"),
    ALL: ("All", "Every row of the latest date"),
    NOT_ALLOTTED: ("Not allotted", "Rows no rule took and nobody allotted"),
    RECHECK: (
        "Please re-check",
        (
            "Rows whose values couldn't be carried over safely from the last date: type them "
            "again, or press Looks right"
        ),
    ),
}
MAX_SAVE_ALL = 500  # rows one Save all may send


def _back_query(request) -> str:
    """The page's own filters sent back by a form: only a query string ("?show=all&…")."""
    back = request.POST.get("back", "")
    return back if back.startswith("?") else ""


def _report(request, pk: int) -> Dataset:
    dataset = _own_dataset(request, pk)
    if not dataset.has_follow_ups:
        logger.warning("Follow-ups of %s asked for, but it has none", dataset.name)
        raise Http404("This dataset has no follow-up columns.")
    return dataset


def _not_allowed(request):
    logger.warning("%s may not allot follow-up rows", request.user)
    return _page(
        request,
        "findata/message.html",
        {
            "title": "Not allowed",
            "text": "Only managers can allot rows and keep the allot rules. Ask your "
            "administrator if you need it.",
        },
        status=403,
    )


# ---------- My follow-ups ----------


@require_GET
@company_required()
def home(request):
    manager = follow_ups.is_manager(request)
    company = request.findata_company
    context = {
        "company": company,
        "manager": manager,
        "reports": [
            report
            for report in follow_ups.datasets_for(
                company.key, follow_ups.me(request), manager, follow_ups.user_name(request)
            )
            if access.can_view(request, access.DATASET, report["dataset"].pk)
        ],
    }
    return _page(request, "findata/follow_ups_home.html", context)


# ---------- a report's rows ----------


def _inputs(columns, row=None, posted=None, errors=None) -> list[dict]:
    """The follow-up inputs of one row: saved values, or what was typed (with its errors)."""
    found = []
    for column in columns:
        if posted is not None:
            value = posted.get("fu_" + column.name, "")
        else:
            value = edit_forms.input_value(column, getattr(row, browse.attr(column)))
        item = edit_forms.field(column, value, (errors or {}).get(column.name, ""), prefix="fu_")
        item["attr"] = browse.attr(column)
        item["choices"] = column.choices or []
        if column.choices:
            item["input_type"] = "choice"
        found.append(item)
    return found


def _decorate(dataset: Dataset, rows, person: str, edit_all: bool) -> None:
    """What the row template needs (templates can't read names that start with _)."""
    data = dataset.data_columns()
    inputs = dataset.follow_up_columns()
    for row in rows:
        key = browse.row_key(dataset, row)
        row.key_json = browse.key_json(key)
        row.dom_id = "fu-" + hashlib.md5(row.key_json.encode()).hexdigest()[:12]
        row.cells = [
            {
                "name": browse.attr(column),
                "text": browse.shown(column, browse._plain(getattr(row, browse.attr(column)))),
                "right": column.data_type in (DatasetColumn.INTEGER, DatasetColumn.DECIMAL),
            }
            for column in data
        ]
        row.inputs = _inputs(inputs, row)
        row.can_edit = follow_ups.can_edit_row(row, person, edit_all)
        row.allotted = getattr(row, ALLOTTED_TO) or ""
        row.by_hand = bool(row._owner_by_hand)
        row.recheck = bool(row._recheck)
    actions.mark_rows(dataset, rows)


def _shows(manager: bool, edit_all: bool) -> list[str]:
    if manager:
        return [MINE, ALL, NOT_ALLOTTED, RECHECK]
    if edit_all:  # the latest date's uploader: every row, but no allotting
        return [ALL, MINE, NOT_ALLOTTED, RECHECK]
    return [MINE, RECHECK]


def _rows_queryset(dataset: Dataset, day, show: str, person: str, edit_all: bool):
    queryset = follow_ups.rows_on(dataset, day)
    if not edit_all or show == MINE:
        queryset = queryset.filter(_owner=person)
    if show == NOT_ALLOTTED:
        queryset = queryset.filter(_owner__isnull=True)
    elif show == RECHECK:
        queryset = queryset.filter(_recheck=True)
    return queryset


def _pick_show(params, manager: bool, edit_all: bool) -> str:
    shows = _shows(manager, edit_all)
    show = params.get("show", "")
    return show if show in shows else (ALL if edit_all else MINE)


def _rows_table(request, params, dataset: Dataset):
    """(table, context) of the follow-up page. `params`: the request (the table remembers its
    filters) or a QueryDict (after Save all or Set a column: the page's own filters)."""
    manager = follow_ups.is_manager(request)
    edit_all = manager or follow_ups.is_uploader(request, dataset)
    person = follow_ups.me(request)
    day = follow_ups.latest_date(dataset)
    query = params.GET if params is request else params
    show = _pick_show(query, manager, edit_all)
    table = follow_ups.make_table(
        params,
        dataset,
        _rows_queryset(dataset, day, show, person, edit_all),
        base_url=reverse("findata:follow_ups", args=[dataset.id]),
        keep=("show",),
        default_per_page=25,
        column_toggle=True,
        scope=show,
    )
    context = page_context(request, dataset, "follow_ups")
    context.update(
        table=table,
        day=day,
        show=show,
        shows=[(key, *SHOWS[key]) for key in _shows(manager, edit_all)],
        manager=manager,
        edit_all=edit_all,
        uploader=edit_all and not manager,
        person=person,
        numbers=follow_ups.counts(dataset, person),
        set_fields=[
            {**field, "choices": field_column.choices or []}
            for field_column, field in (
                (column, edit_forms.field(column, prefix="set_"))
                for column in dataset.follow_up_columns()
            )
        ],
        max_ticked=edits.MAX_TICKED,
        **row_action_menu(request, dataset, RowPick.FOLLOW_UPS),
        back=table.url(add=[("page", table.page.number)]),  # Save all redraws this page
        empty_text=(
            "Nothing is loaded yet."
            if day is None
            else "No rows here."
            if edit_all
            else "No rows are allotted to you on this date."
        ),
    )
    return table, context


@require_GET
@company_required()
def rows(request, pk: int):
    dataset = _report(request, pk)
    table, context = _rows_table(request, request, dataset)
    if table.wants_csv:
        logger.info("%s downloaded the follow-ups of %s", request.user, dataset.name)
        return table.csv_response(filename=f"{dataset.table_name}_follow_ups.csv")
    _decorate(dataset, table.page, context["person"], context["edit_all"])
    return table_response(
        request,
        table,
        "findata/follow_ups.html",
        "findata/partials/follow_up_table.html",
        context,
    )


def _key(request, dataset: Dataset) -> dict:
    key = browse.read_key(dataset, request.POST.get("key") or request.GET.get("key", ""))
    if key is None:
        logger.warning("Follow-ups of %s: a row key that doesn't fit", dataset.name)
        raise Http404("That row's key isn't one of this dataset's keys.")
    return key


def _row_answer(request, dataset: Dataset, key: dict, note: str = "", error: str = "", typed=None):
    """The row again (htmx swaps it in), with a short note or error on it."""
    if not request.headers.get("HX-Request"):  # without JavaScript: back to the page
        (messages.error if error else messages.success)(request, error or note or "Saved.")
        return redirect("findata:follow_ups", dataset.id)
    row = edits.saved_row(dataset, key)
    if row is None:
        return HttpResponse(
            '<tr><td colspan="99" class="text-warning">This row is no longer in the list. '
            "Reload the page.</td></tr>"
        )
    _decorate(dataset, [row], follow_ups.me(request), follow_ups.edits_all(request, dataset))
    if typed is not None and typed.errors:
        row.inputs = _inputs(dataset.follow_up_columns(), posted=request.POST, errors=typed.errors)
        row.unsaved = True  # still counts for Save all and the leave warning
    return render(
        request,
        "findata/partials/follow_up_row.html",
        {"row": row, "dataset": dataset, "note": note, "error": error},
    )


@require_POST
@company_required()
def save(request, pk: int):
    dataset = _report(request, pk)
    key = _key(request, dataset)
    typed = follow_ups.read_row(dataset, request.POST)
    if typed.errors:
        logger.info("Follow-up save on %s refused: %s", dataset.name, typed.errors)
        return _row_answer(request, dataset, key, error="Fix the marked values.", typed=typed)
    try:
        changed = follow_ups.save_row(
            dataset,
            key,
            typed.values,
            follow_ups.me(request),
            follow_ups.edits_all(request, dataset),
            follow_ups.user_name(request),
        )
    except follow_ups.FollowUpRefused as error:
        logger.warning("Follow-up save on %s refused: %s", dataset.name, error.text)
        return _row_answer(request, dataset, key, error=error.text)
    note = f"Saved: {', '.join(changed)}" if changed else "Nothing changed."
    return _row_answer(request, dataset, key, note=note)


def _sent_rows(request, dataset: Dataset) -> list[tuple[dict, dict]]:
    """Save all's rows: [(key, the typed inputs by input name)] (bad ones are left out)."""
    try:
        sent = json.loads(request.POST.get("rows", "[]"))
    except ValueError:
        sent = None
    if not isinstance(sent, list):
        logger.warning("Save all on %s: rows that can't be read", dataset.name)
        raise UploadRejected("The rows sent can't be read. Reload the page and try again.")
    if len(sent) > MAX_SAVE_ALL:
        logger.warning("Save all on %s: %s rows sent, too many", dataset.name, len(sent))
        raise UploadRejected(
            f"At most {MAX_SAVE_ALL} rows can be saved at once. Save these in parts."
        )
    found = []
    for item in sent:
        if not isinstance(item, dict) or not isinstance(item.get("values"), dict):
            continue
        key = browse.read_key(dataset, str(item.get("key", "")))
        if key is not None:
            found.append((key, {str(k): str(v) for k, v in item["values"].items()}))
    return found


@require_POST
@company_required()
def save_all(request, pk: int):
    """Save every changed row at once: good rows are saved, rows with a mistake keep what was
    typed, marked red. Answers with the table again (htmx)."""
    dataset = _report(request, pk)
    person, user = follow_ups.me(request), follow_ups.user_name(request)
    edit_all = follow_ups.edits_all(request, dataset)
    try:
        sent = _sent_rows(request, dataset)
    except UploadRejected as error:  # logged where it is raised
        sent, problem = [], str(error)
    else:
        problem = "" if sent else "Nothing to save: type in a row first."
    typed_rows, refused, saved = {}, {}, {}
    good = []
    for key, values in sent:
        typed = follow_ups.read_row(dataset, values)
        name = browse.key_json(key)
        if typed.errors:
            typed_rows[name] = (values, typed.errors)
            refused[name] = "Fix the marked values."
        else:
            good.append((key, typed.values))
    if good:
        saved, not_saved = follow_ups.save_rows(dataset, good, person, edit_all, user)
        refused.update(not_saved)
        for key, values in sent:  # keep what was typed on a row that was refused
            name = browse.key_json(key)
            if name in not_saved:
                typed_rows[name] = (values, {})
    table, context = _rows_table(request, QueryDict(_back_query(request)[1:]), dataset)
    _decorate(dataset, table.page, person, edit_all)
    inputs = dataset.follow_up_columns()
    for row in table.page:
        if row.key_json in typed_rows:
            values, errors = typed_rows[row.key_json]
            row.inputs = _inputs(inputs, posted=values, errors=errors)
            row.error, row.unsaved = refused[row.key_json], True
        elif row.key_json in saved:
            row.note = "Saved" if saved[row.key_json] else "Nothing changed."
    done = sum(1 for labels in saved.values() if labels)
    parts = [f"Saved {done} row{'s' if done != 1 else ''}"] if sent else []
    if refused:
        parts.append(f"{len(refused)} need{'s' if len(refused) == 1 else ''} fixing")
    context.update(save_note=" · ".join(parts), save_problem=problem or bool(refused))
    if problem:
        context["save_note"] = problem
    logger.info("%s pressed Save all on %s: %s", user, dataset.name, context["save_note"])
    return render(request, "findata/partials/follow_up_table.html", context)


def _picked_rows(request, dataset: Dataset) -> list:
    """Set a column's rows: the ticked ones, or every row matching the page's filters."""
    if request.POST.get("all") == "1":
        params = QueryDict(_back_query(request)[1:])
        table = _rows_table(request, params, dataset)[0]
        found = list(table.ordered[: edits.MAX_TICKED + 1])
        if len(found) > edits.MAX_TICKED:
            raise UploadRejected(
                f"More than {edits.MAX_TICKED:,} rows match. Narrow the filter and try again."
            )
        return found
    keys = [browse.read_key(dataset, text) for text in request.POST.getlist("keys")]
    found = [edits.saved_row(dataset, key) for key in keys if key is not None]
    return [row for row in found if row is not None]


@require_POST
@company_required()
def set_column(request, pk: int):
    """One value in a follow-up column of every ticked row, saved at once (like Edit rows'
    Set a column, but without a draft)."""
    dataset = _report(request, pk)
    columns = {column.name: column for column in dataset.follow_up_columns()}
    column = columns.get(request.POST.get("column", ""))
    back = reverse("findata:follow_ups", args=[dataset.id]) + _back_query(request)
    try:
        if column is None:
            raise UploadRejected("Pick the column to set.")
        typed = follow_ups.read_row(dataset, {"fu_" + column.name: request.POST.get(
            "set_" + column.name, "")})  # fmt: skip
        if typed.errors:
            raise UploadRejected(f"{column.label}: {typed.errors[column.name]}")
        picked = _picked_rows(request, dataset)
        if not picked:
            raise UploadRejected("Tick the rows to change first.")
        done, skipped = follow_ups.set_column(
            dataset,
            picked,
            column,
            typed.values[column.name],
            follow_ups.me(request),
            follow_ups.edits_all(request, dataset),
            follow_ups.user_name(request),
        )
    except (UploadRejected, follow_ups.FollowUpRefused) as error:
        text = getattr(error, "text", None) or str(error)
        logger.warning("Set a column on %s refused: %s", dataset.name, text)
        messages.error(request, text)
        return redirect(back)
    shown = browse.shown(column, typed.values[column.name]) or "(blank)"
    text = f"{column.label} set to {shown} on {done:,} row{'s' if done != 1 else ''}."
    if skipped:
        text += f" {skipped:,} skipped: not yours, or changed meanwhile."
    messages.success(request, text)
    return redirect(back)


@require_POST
@company_required()
def looks_right(request, pk: int):
    dataset = _report(request, pk)
    key = _key(request, dataset)
    try:
        follow_ups.mark_checked(
            dataset, key, follow_ups.me(request), follow_ups.edits_all(request, dataset)
        )
    except follow_ups.FollowUpRefused as error:
        logger.warning("Looks right on %s refused: %s", dataset.name, error.text)
        return _row_answer(request, dataset, key, error=error.text)
    return _row_answer(request, dataset, key, note="Marked as checked.")


@require_GET
@company_required()
def history(request, pk: int):
    dataset = _report(request, pk)
    key = browse.read_key(dataset, request.GET.get("key", ""))
    row = edits.saved_row(dataset, key) if key else None
    if row is None:
        logger.warning("Follow-up history of %s: the row is gone", dataset.name)
        raise Http404("That row is no longer in the list.")
    if not follow_ups.can_edit_row(
        row, follow_ups.me(request), follow_ups.edits_all(request, dataset)
    ):
        logger.warning("%s asked for another person's follow-up history", request.user)
        raise Http404("That row isn't yours.")
    context = {
        "dataset": dataset,
        "key_text": browse.key_text(dataset, key),
        "match": " + ".join(column.label for column in dataset.match_columns()),
        "events": follow_ups.history(dataset, row),
    }
    return render(request, "findata/partials/follow_up_history.html", context)


# ---------- Allot (managers) ----------


def _allot_table(params, dataset: Dataset):
    return follow_ups.make_table(
        params,
        dataset,
        follow_ups.rows_on(dataset, follow_ups.latest_date(dataset)),
        table_id="findata-allot",
        base_url=reverse("findata:follow_up_allot", args=[dataset.id]),
        default_per_page=50,
        push_url=True,
    )


def _person(request, picked: str, dataset_id: int) -> tuple[str, str] | None:
    people = follow_ups.people(request, dataset_id)
    return next(((pid, name) for pid, name in people if pid == picked), None)


def _allotted_column(dataset: Dataset) -> str:
    return next(
        browse.attr(c)
        for c in dataset.follow_up_columns(with_allotted=True)
        if c.name == ALLOTTED_TO
    )


@require_http_methods(["GET", "POST"])
@company_required()
def allot_page(request, pk: int):
    dataset = _report(request, pk)
    if not follow_ups.is_manager(request):
        return _not_allowed(request)
    if request.method == "POST":
        return _allot_post(request, dataset)
    follow_ups.convert_old_rules(dataset)
    table = _allot_table(request.GET, dataset)
    _decorate(dataset, table.page, follow_ups.me(request), True)
    context = page_context(request, dataset, "follow_ups")
    context.update(
        table=table,
        day=follow_ups.latest_date(dataset),
        people=follow_ups.people(request, dataset.pk),
        rule_problem=follow_ups.filter_problem(dataset, table),
        filter_words=follow_ups.filter_words(table),
        not_allotted_url="?" + f"af={_allotted_column(dataset)}:blank",
        rules=[
            {
                "rule": rule,
                "words": follow_ups.rule_words(rule),
                "problem": follow_ups.rule_problem(rule),
                "old": not rule.table_filter,
            }
            for rule in dataset.allot_rules.all()
        ],
        numbers=follow_ups.counts(dataset),
        max_ticked=edits.MAX_TICKED,
        empty_text="Nothing is loaded yet.",
    )
    return table_response(
        request, table, "findata/follow_up_allot.html", "findata/partials/allot_table.html", context
    )


def _allot_post(request, dataset: Dataset):
    filters = request.POST.get("filters", "")
    back = reverse("findata:follow_up_allot", args=[dataset.id])
    back_to = f"{back}?{filters}" if filters else back
    action = request.POST.get("action", "")
    user = follow_ups.user_name(request)
    picked = request.POST.get("person", "")
    person = _person(request, picked, dataset.pk) if picked else None
    table = _allot_table(QueryDict(filters), dataset)
    try:
        if action != "rules" and person is None:
            raise UploadRejected("Pick the person to allot to.")
        if action == "rule":
            follow_ups.save_rule(dataset, table, person, user)
            messages.success(
                request, f"Rule saved: these rows now go to {person[1]}, also on the next dates."
            )
            return redirect(back_to)
        if action == "all":
            if table.errors:
                raise UploadRejected(table.errors[0])
            found = list(table.ordered[: edits.MAX_TICKED + 1])
            if len(found) > edits.MAX_TICKED:
                raise UploadRejected(
                    f"More than {edits.MAX_TICKED:,} rows match. Narrow the filter and try again."
                )
            keys = [browse.row_key(dataset, row) for row in found]
        else:
            keys = [browse.read_key(dataset, text) for text in request.POST.getlist("keys")]
            keys = [key for key in keys if key is not None]
        if not keys:
            raise UploadRejected("Tick the rows to allot first.")
        done = follow_ups.allot(dataset, keys, person if action != "rules" else None, user)
    except (UploadRejected, follow_ups.FollowUpRefused) as error:
        text = getattr(error, "text", None) or str(error)
        logger.warning("Allot on %s refused: %s", dataset.name, text)
        messages.error(request, text)
        return redirect(back_to)
    if action == "rules":
        messages.success(
            request, f"{done:,} row{'s' if done != 1 else ''} handed back to the rules."
        )
    else:
        messages.success(
            request, f"{done:,} row{'s' if done != 1 else ''} allotted to {person[1]}."
        )
    return redirect(back_to)


@require_POST
@company_required()
def rule_change(request, pk: int, rule_id: int):
    dataset = _report(request, pk)
    if not follow_ups.is_manager(request):
        return _not_allowed(request)
    rule = get_object_or_404(AllotRule, pk=rule_id, dataset=dataset)
    user = follow_ups.user_name(request)
    action = request.POST.get("action", "")
    if action == "delete":
        follow_ups.delete_rule(rule, user)
        messages.success(
            request, f"Rule for {rule.person_name} deleted; the latest date is allotted again."
        )
    elif action in ("up", "down"):
        follow_ups.move_rule(rule, -1 if action == "up" else 1, user)
    return redirect("findata:follow_up_allot", dataset.id)
