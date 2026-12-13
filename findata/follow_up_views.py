"""Follow-up screens (Phase 34): "My follow-ups" (the reports with rows for me), a report's
follow-up rows (type the values, Save per row, at once) and the Allot page (managers only:
filter, tick, allot to a person, or save the filter as a rule). See follow_ups.py."""

import hashlib
import logging
from urllib.parse import urlencode

from django.contrib import messages
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from django_datatable.datatable import Column, DataTable, table_response

from findata.core.loading import UploadRejected

from . import browse, edit_forms, edits, follow_ups
from .browse_views import FILTER_TYPES, YES_NO, page_context
from .models import ALLOTTED_TO, AllotRule, Dataset, DatasetColumn
from .transform import company_data as filters_of
from .transform_company import KINDS, _filter_columns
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
FILTER_NAME = "allot"  # the filter boxes are filter:allot:<n>:column …
ALLOT_OPS = (
    filters_of.IN, filters_of.NOT_IN, filters_of.RANGE, filters_of.CONTAINS, filters_of.EMPTY,
    filters_of.NOT_EMPTY,
)  # fmt: skip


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
        "reports": follow_ups.datasets_for(company.key, follow_ups.me(request), manager),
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


def _decorate(dataset: Dataset, rows, person: str, manager: bool) -> None:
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
        row.can_edit = follow_ups.can_edit_row(row, person, manager)
        row.allotted = getattr(row, ALLOTTED_TO) or ""
        row.by_hand = bool(row._owner_by_hand)
        row.recheck = bool(row._recheck)


def _table_columns(dataset: Dataset) -> list[Column]:
    columns = [*dataset.data_columns(), *dataset.follow_up_columns(with_allotted=True)]
    return [
        Column(
            browse.attr(column),
            column.label,
            type=FILTER_TYPES[column.data_type],
            choices=YES_NO if column.data_type == DatasetColumn.BOOLEAN else None,
        )
        for column in columns
    ]


@require_GET
@company_required()
def rows(request, pk: int):
    dataset = _report(request, pk)
    manager = follow_ups.is_manager(request)
    person = follow_ups.me(request)
    day = follow_ups.latest_date(dataset)
    shows = [MINE, ALL, NOT_ALLOTTED, RECHECK] if manager else [MINE, RECHECK]
    show = request.GET.get("show", "")
    if show not in shows:
        show = ALL if manager else MINE
    queryset = follow_ups.rows_on(dataset, day)
    if not manager or show == MINE:
        queryset = queryset.filter(_owner=person)
    if show == NOT_ALLOTTED:
        queryset = queryset.filter(_owner__isnull=True)
    elif show == RECHECK:
        queryset = queryset.filter(_recheck=True)
    data = dataset.data_columns()
    table = DataTable(
        request,
        queryset,
        _table_columns(dataset),
        table_id="findata-follow-ups",
        default_sort=[browse.attr(column) for column in dataset.key_columns()],
        search_fields=[browse.attr(c) for c in data if c.data_type == DatasetColumn.TEXT],
        search_placeholder="Find a row",
        base_url=request.path,
        keep=("show",),
        noun="rows",
        default_per_page=25,
        column_toggle=True,
        scope=show,
    )
    if table.wants_csv:
        logger.info("%s downloaded the follow-ups of %s", request.user, dataset.name)
        return table.csv_response(filename=f"{dataset.table_name}_follow_ups.csv")
    _decorate(dataset, table.page, person, manager)
    context = page_context(request, dataset, "follow_ups")
    context.update(
        table=table,
        day=day,
        show=show,
        shows=[(key, *SHOWS[key]) for key in shows],
        manager=manager,
        numbers=follow_ups.counts(dataset, person),
        empty_text=(
            "Nothing is loaded yet."
            if day is None
            else "No rows here."
            if manager
            else "No rows are allotted to you on this date."
        ),
    )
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
    _decorate(dataset, [row], follow_ups.me(request), follow_ups.is_manager(request))
    if typed is not None and typed.errors:
        row.inputs = _inputs(dataset.follow_up_columns(), posted=request.POST, errors=typed.errors)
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
            follow_ups.is_manager(request),
            follow_ups.user_name(request),
        )
    except follow_ups.FollowUpRefused as error:
        logger.warning("Follow-up save on %s refused: %s", dataset.name, error.text)
        return _row_answer(request, dataset, key, error=error.text)
    note = f"Saved: {', '.join(changed)}" if changed else "Nothing changed."
    return _row_answer(request, dataset, key, note=note)


@require_POST
@company_required()
def looks_right(request, pk: int):
    dataset = _report(request, pk)
    key = _key(request, dataset)
    try:
        follow_ups.mark_checked(
            dataset, key, follow_ups.me(request), follow_ups.is_manager(request)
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
    manager = follow_ups.is_manager(request)
    if not follow_ups.can_edit_row(row, follow_ups.me(request), manager):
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


def _allot_columns(dataset: Dataset) -> list[dict]:
    """The columns a rule can filter on: the data columns, by the names people know."""
    data = {column.name for column in dataset.data_columns()}
    return [
        {"name": label, "kind": KINDS[data_type]}
        for label, (stored, data_type) in _filter_columns(dataset).items()
        if stored in data
    ]


def _filter_query(params) -> list[tuple[str, str]]:
    """The filter boxes of a request, to put in links and forms again."""
    prefix = f"filter:{FILTER_NAME}:"
    return [
        (name, value)
        for name in params
        for value in params.getlist(name)
        if name.startswith(prefix)
    ]


def _matching(dataset: Dataset, filters: list, only_free: bool):
    """The latest date's rows matching the filters (raises UploadRejected for a bad one)."""
    found = follow_ups.rows_on(dataset, follow_ups.latest_date(dataset))
    if filters:
        condition, params = follow_ups.rule_where(dataset, filters)
        from django.db import connection

        connection.ensure_connection()
        found = found.extra(where=[condition.as_string(connection.connection)], params=params)
    if only_free:
        found = found.filter(_owner__isnull=True)
    return found


def _person(request, picked: str) -> tuple[str, str] | None:
    return next(((pid, name) for pid, name in follow_ups.people(request) if pid == picked), None)


@require_http_methods(["GET", "POST"])
@company_required()
def allot_page(request, pk: int):
    dataset = _report(request, pk)
    if not follow_ups.is_manager(request):
        return _not_allowed(request)
    params = request.POST if request.method == "POST" else request.GET
    only_free = params.get("only") == "free"
    filter_error = ""
    try:
        filters = filters_of.read_filters(params, FILTER_NAME)
    except UploadRejected as error:  # logged where it is raised
        filters, filter_error = [], str(error)
    if request.method == "POST":
        return _allot_post(request, dataset, filters, filter_error, only_free)
    try:
        queryset = _matching(dataset, filters, only_free)
    except UploadRejected as error:
        filter_error = str(error)
        queryset = _matching(dataset, [], only_free)
    keep = [name for name, _ in _filter_query(request.GET)] + ["only"]
    table = DataTable(
        request.GET,
        queryset,
        _table_columns(dataset),
        table_id="findata-allot",
        default_sort=[browse.attr(column) for column in dataset.key_columns()],
        base_url=request.path,
        keep=tuple(dict.fromkeys(keep)),
        noun="rows",
        default_per_page=50,
        filter_builder=False,
        push_url=True,
    )
    _decorate(dataset, table.page, follow_ups.me(request), True)
    context = page_context(request, dataset, "follow_ups")
    context.update(
        table=table,
        day=follow_ups.latest_date(dataset),
        people=follow_ups.people(request),
        filters=filters,
        filter_error=filter_error,
        filter_words=[filters_of.filter_words(item) for item in filters],
        only_free=only_free,
        filter_pairs=_filter_query(request.GET),
        allot_columns=_allot_columns(dataset),
        filter_ops={
            "words": filters_of.OPS,
            "kinds": {
                k: [o for o in v if o in ALLOT_OPS] for k, v in filters_of.OPS_BY_KIND.items()
            },
        },
        max_filters=filters_of.MAX_FILTERS,
        rules=[
            {
                "rule": rule,
                "words": " and ".join(filters_of.filter_words(item) for item in rule.filters),
                "problem": follow_ups.rule_problem(rule),
            }
            for rule in dataset.allot_rules.all()
        ],
        numbers=follow_ups.counts(dataset),
        empty_text="Nothing is loaded yet.",
    )
    return table_response(
        request, table, "findata/follow_up_allot.html", "findata/partials/allot_table.html", context
    )


def _allot_post(request, dataset: Dataset, filters: list, filter_error: str, only_free: bool):
    back = reverse("findata:follow_up_allot", args=[dataset.id])
    query = urlencode(_filter_query(request.POST) + ([("only", "free")] if only_free else []))
    back_to = f"{back}?{query}" if query else back
    action = request.POST.get("action", "")
    user = follow_ups.user_name(request)
    picked = request.POST.get("person", "")
    person = _person(request, picked) if picked else None
    try:
        if filter_error:
            raise UploadRejected(filter_error)
        if action != "rules" and person is None:
            raise UploadRejected("Pick the person to allot to.")
        if action == "rule":
            follow_ups.save_rule(dataset, filters, person, user)
            messages.success(
                request, f"Rule saved: these rows now go to {person[1]}, also on the next dates."
            )
            return redirect(back_to)
        if action == "all":
            found = list(_matching(dataset, filters, only_free)[: edits.MAX_TICKED + 1])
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
