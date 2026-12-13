"""Screen edits (Phase 13): the Add / Edit row form, Delete, Set a column, the "not saved" bar's
Review & save and Discard, and the problems found at review. The engine is edits.py.

Every action returns to the Data screen it came from (its filters and page are in `back`).
"""

import logging

from django.contrib import messages
from django.db.models import Q
from django.http import Http404, HttpResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from django_datatable.datatable import Column, RowsTable, table_response

from . import browse, conf, edit_forms, edits
from . import upload as uploads
from .browse_views import _user, data_table
from .models import Dataset, DatasetColumn, Upload
from .schema_builder import AS_OF
from .views import _own_dataset, company_required

logger = logging.getLogger(__name__)

PICKS_SHOWN = 20  # rows in a linked column's search list


def _back(request, dataset: Dataset) -> str:
    """The Data screen the action came from, with its filters (only a query string is taken)."""
    back = request.POST.get("back") or request.GET.get("back") or ""
    if not back.startswith("?"):
        back = "?edit=1"
    return reverse("findata:data", args=[dataset.id]) + back


def _key_from(dataset: Dataset, text: str) -> dict:
    key = browse.read_key(dataset, text)
    if key is None:
        raise Http404("That row's key isn't one of this dataset's keys.")
    return key


def _picked_keys(request, dataset: Dataset) -> list[dict]:
    """The ticked rows, or every row matching the table's filters ("Tick all 240 rows")."""
    if request.POST.get("all") == "1":
        columns = browse.with_row_id(dataset, dataset.columns.select_related("references"))
        params = QueryDict(request.POST.get("filters", ""))
        path = reverse("findata:data", args=[dataset.id])
        table = data_table(params, dataset, columns, path)[0]
        rows = list(table.ordered[: edits.MAX_TICKED + 1])
        if len(rows) > edits.MAX_TICKED:
            raise edits.EditRefused(
                f"More than {edits.MAX_TICKED:,} rows match. Narrow the filter and try again."
            )
        return [browse.row_key(dataset, row) for row in rows]
    return [_key_from(dataset, text) for text in request.POST.getlist("keys")]


def _as_of_column() -> DatasetColumn:
    return DatasetColumn(name=AS_OF, label="As-of date", data_type=DatasetColumn.DATE)


# ---------- the Add / Edit row form ----------


@require_http_methods(["GET", "POST"])
@company_required(upload=True)
def row_form(request, pk: int):
    """GET: the form in the pop-up (Add when there is no key). POST: into the draft, then back
    to the Data screen (htmx follows HX-Redirect); with errors, the form again."""
    dataset = _own_dataset(request, pk)
    columns = list(dataset.columns.filter(is_follow_up=False).select_related("references"))
    source = request.POST if request.method == "POST" else request.GET
    key_text = source.get("key", "")
    key = _key_from(dataset, key_text) if key_text else None
    saved = edits.saved_row(dataset, key) if key else None
    if key and saved is None:
        logger.warning("Edit of %s: row %s no longer exists", dataset.name, key)
        return _form_message(request, "This row no longer exists. Close this window and reload.")
    as_of = key.get(AS_OF) if key else source.get("as_of", "")
    if dataset.is_snapshot and not as_of:
        logger.warning("Add to %s refused: no As-of date picked", dataset.name)
        return _form_message(request, "Pick an As-of date first: new rows go into that date.")
    draft = edits.draft_of(dataset, _user(request))
    pending = {}
    if key and draft:
        pending = edits.entries(draft, [key]).get(edits.key_match(key), ("", {}))[1]
    saved_cells = (
        {column.name: getattr(saved, browse.attr(column)) for column in columns} if saved else {}
    )
    errors, refused = {}, ""
    if request.method == "POST":
        cells, errors = edit_forms.read(request.POST, columns)
        if dataset.is_snapshot:
            cells[AS_OF], as_of_error = edit_forms.read_one(_as_of_column(), str(as_of))
            if as_of_error or cells[AS_OF] is None:
                logger.warning("Edit of %s refused: As-of date %r", dataset.name, as_of)
                return _form_message(request, "The As-of date is missing. Reload the page.")
        key_ok = request.POST.get("key_ok") == "yes"
        if not errors:
            try:
                note = _save_row(
                    request, dataset, columns, key, saved_cells, pending, cells, key_ok
                )
            except edits.EditRefused as error:
                logger.warning("Edit of %s refused: %s", dataset.name, error.text)
                refused = error.text
            else:
                if note:
                    messages.success(request, note)
                response = HttpResponse(status=204)
                response["HX-Redirect"] = _back(request, dataset)
                return response
        shown = cells
    else:
        shown = {**saved_cells, **pending}
    context = {
        "dataset": dataset,
        "adding": key is None,
        "key_json": key_text,
        "as_of": as_of,
        "fields": edit_forms.fields(columns, shown, errors),
        "refused": refused,
        "needs_key_ok": refused.startswith("Tick"),
        "back": request.POST.get("back") or request.GET.get("back") or "",
        "has_errors": bool(errors or refused),
    }
    return render(request, "findata/partials/row_form.html", context)


def _save_row(request, dataset, columns, key, saved_cells, pending, cells, key_ok) -> str:
    """Into the draft; returns the note shown on the Data screen."""
    draft = edits.start_draft(dataset, _user(request))
    if key is None:
        edits.add_row(draft, cells)
        if dataset.keyed_by_row_id:
            return "New row added to your edits. It gets its Row ID when you save."
        return f"Row {_shown_key(dataset, edits.key_of(dataset, cells))} added to your edits."
    # Row ID as the key: the form has no key inputs, so the row keeps its key
    new_key = key if dataset.keyed_by_row_id else edits.key_of(dataset, cells)
    if edits.key_match(new_key) == edits.key_match(key) and new_key != key:
        raise edits.EditRefused(
            "Keys ignore capitals, so a key can't be changed only in its capitals here "
            f"({_shown_key(dataset, key)} and {_shown_key(dataset, new_key)} are the same key)."
        )
    if edits.key_match(new_key) != edits.key_match(key):
        if not key_ok:
            raise edits.EditRefused(
                "Tick “Yes, change the key”: the old row is deleted and a new one is added."
            )
        edits.change_key(draft, key, cells)
        return (
            f"Key {_shown_key(dataset, key)} → {_shown_key(dataset, new_key)} added to your edits."
        )
    # cells that differ from the saved row as the form showed it (a date-time input has no
    # seconds: 10:30:45 shows as 10:30 and is not changed), plus any edited before
    changed = {
        column.name: cells[column.name]
        for column in columns
        if not column.is_key
        and (
            column.name in pending
            or edit_forms.input_value(column, cells[column.name])
            != edit_forms.input_value(column, saved_cells.get(column.name))
        )
    }
    edits.change_row(draft, key, changed)
    return f"Row {_shown_key(dataset, key)} changed in your edits." if changed else ""


def _shown_key(dataset: Dataset, key: dict) -> str:
    return browse.key_text(dataset, key)


def _form_message(request, text: str):
    return render(request, "findata/partials/row_form.html", {"message": text})


# ---------- bulk: delete, set a column, undo one edit ----------


@require_POST
@company_required(upload=True)
def delete_rows(request, pk: int):
    dataset = _own_dataset(request, pk)
    try:
        keys = _picked_keys(request, dataset)
        if not keys:
            raise edits.EditRefused("Tick the rows to delete first.")
        edits.delete_rows(edits.start_draft(dataset, _user(request)), keys)
    except edits.EditRefused as error:
        logger.warning("Delete in %s refused: %s", dataset.name, error.text)
        messages.error(request, error.text)
    else:
        messages.success(
            request, f"{len(keys):,} row{'s' if len(keys) != 1 else ''} marked to delete."
        )
    return redirect(_back(request, dataset))


@require_POST
@company_required(upload=True)
def set_column(request, pk: int):
    dataset = _own_dataset(request, pk)
    columns = {
        column.name: column
        for column in dataset.columns.filter(is_follow_up=False).select_related("references")
        if not column.is_key
    }
    column = columns.get(request.POST.get("column", ""))
    try:
        if column is None:
            raise edits.EditRefused("Pick the column to set.")
        value, error = edit_forms.read_one(column, request.POST.get("set_" + column.name, ""))
        if error:
            raise edits.EditRefused(f"{column.label}: {error}")
        keys = _picked_keys(request, dataset)
        if not keys:
            raise edits.EditRefused("Tick the rows to change first.")
        edits.set_column(edits.start_draft(dataset, _user(request)), keys, column, value)
    except edits.EditRefused as error:
        logger.warning("Set a column in %s refused: %s", dataset.name, error.text)
        messages.error(request, error.text)
    else:
        shown = browse.shown(column, value)
        messages.success(
            request,
            f"{column.label} set to {shown} on {len(keys):,} row{'s' if len(keys) != 1 else ''}.",
        )
    return redirect(_back(request, dataset))


@require_POST
@company_required(upload=True)
def forget(request, pk: int):
    """ "Undo this edit" on a row, or "Remove from draft" on a review problem."""
    dataset = _own_dataset(request, pk)
    draft = edits.draft_of(dataset, _user(request))
    if draft is not None:
        edits.forget(draft, _key_from(dataset, request.POST.get("key", "")))
    if request.POST.get("to") == "problems" and draft is not None:
        return _review_or_problems(request, draft)
    return redirect(_back(request, dataset))


# ---------- the "not saved" bar: Review & save, Discard; back from the preview ----------


@require_POST
@company_required(upload=True)
def review(request, pk: int):
    dataset = _own_dataset(request, pk)
    draft = edits.draft_of(dataset, _user(request))
    if draft is None:
        messages.info(request, "There are no edits to save.")
        return redirect(_back(request, dataset))
    return _review_or_problems(request, draft)


def _review_or_problems(request, draft: Upload):
    try:
        notes = edits.review(draft)
    except uploads.UploadProblems as error:
        logger.warning(
            "Screen edits %s: %s problem(s) at review, first: %s",
            draft.id, len(error.problems), error.problems[0]["text"],
        )  # fmt: skip
        Upload.objects.filter(pk=draft.pk).update(problems=error.problems)
        return redirect("findata:edit_problems", draft.dataset_id)
    for note in notes:
        messages.warning(request, note)
    return redirect("findata:upload_preview", draft.id)


@require_GET
@company_required(upload=True)
def problems(request, pk: int):
    dataset = _own_dataset(request, pk)
    draft = edits.draft_of(dataset, _user(request))
    if draft is None or not draft.problems:
        return redirect(reverse("findata:data", args=[dataset.id]) + "?edit=1")
    table = RowsTable(
        request,
        draft.problems,
        [Column("key", "Row"), Column("text", "Problem")],
        table_id="findata-edit-problems",
        base_url=request.path,
        default_sort=(),
        search_fields=("text", "key"),
        search_placeholder="Find a problem",
        noun="problems",
    )
    context = {
        "base_template": conf.get("BASE_TEMPLATE"),
        "company": request.findata_company,
        "dataset": dataset,
        "draft": draft,
        "table": table,
        "count": len(draft.problems),
    }
    return table_response(
        request,
        table,
        "findata/edit_problems.html",
        "findata/partials/edit_problems_table.html",
        context,
    )


@require_POST
@company_required(upload=True)
def discard(request, pk: int):
    dataset = _own_dataset(request, pk)
    draft = edits.draft_of(dataset, _user(request))
    if draft is not None:
        edits.discard(draft)
        messages.info(request, f"Your edits were thrown away. Nothing in {dataset.name} changed.")
    return redirect(_back(request, dataset))


@require_POST
@company_required(upload=True)
def back_to_editing(request, upload_id: int):
    """From the preview of screen edits: the draft stays, the preview goes."""
    draft = get_object_or_404(
        Upload,
        pk=upload_id,
        source_kind=Upload.SCREEN,
        dataset__company_key=request.findata_company.key,
    )
    if draft.status in (Upload.PREVIEW, Upload.DRAFT):
        edits.back_to_editing(draft)
    return redirect(reverse("findata:data", args=[draft.dataset_id]) + "?edit=1")


# ---------- a linked column's search list ----------


@require_GET
@company_required(upload=True)
def pick(request, pk: int, column_id: int):
    """<option>s for a linked column, e.g. A100 · Cash in hand, matching what was typed."""
    dataset = _own_dataset(request, pk)
    column = get_object_or_404(DatasetColumn, pk=column_id, dataset=dataset)
    target = column.references
    if target is None or not target.key_columns():
        logger.warning("Pick list asked for %s, which isn't linked", column.name)
        raise Http404("This column isn't linked to another dataset.")
    key = browse.attr(target.key_columns()[0])
    named_by = browse.name_column(target)
    name = browse.attr(named_by) if named_by else None
    typed = request.GET.get(f"c_{column.name}") or request.GET.get(f"set_{column.name}") or ""
    rows = browse.rows(target)
    if typed.strip():
        query = Q(**{f"{key}__icontains": typed.strip()})
        if name:
            query |= Q(**{f"{name}__icontains": typed.strip()})
        rows = rows.filter(query)
    found = rows.order_by(key).values_list(key, name or key)[:PICKS_SHOWN]
    options = [
        {"value": code, "label": f"{code} · {label}" if name and label else str(code)}
        for code, label in found
    ]
    return render(request, "findata/partials/pick_options.html", {"options": options})
