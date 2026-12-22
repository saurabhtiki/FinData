"""Pages: one screen with 1 · Your tables, 2 · Steps, 3 · Preview, plus Download and
Recipe dialogs. Data lives in memory only (state.TransformStore), one store per session."""

import json
import logging
import os
from functools import wraps

import pandas as pd
from django.contrib import messages
from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.html import format_html
from django.utils.http import content_disposition_header
from django.utils.module_loading import import_string
from django.views.decorators.csrf import csrf_exempt, csrf_protect
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from django_datatable.datatable import CHOICE, DATE, NUMBER, TEXT, YES_NO, Column, RowsTable

from findata.core import conf as core_conf
from findata.core.api_fetch import ApiRequest, safe_url
from findata.core.databases import KINDS, Server
from findata.core.fixes import FixRejected
from findata.core.formula import AGGREGATES, FUNCTION_SAMPLES, FUNCTIONS, FormulaError
from findata.core.loading import UploadRejected, display_value
from findata.core.store import MB, ServerBusy
from findata.core.uploads import MemoryOnlyUploadHandler

from .. import company
from ..models import RowPick
from . import company_data, conf, data_notes, downloads, row_actions, workspaces
from .ai.proposal import headline
from .ai.providers import PROVIDERS, AiFailed
from .engine.cleaner.naming import MAX_SHEET_NAME_LENGTH
from .engine.exceptions import PipelineStorageError, TransformError, TransformExportError
from .engine.ops_derive import formula_preview
from .engine.params import ParamKind, visible_params
from .engine.pipeline import step_headline, validate_step
from .engine.registry import get_operation
from .engine.workspace import columns_of, name_key
from .host import HostRefused
from .profile import table_profile as profile_of
from .screens import TRANSFORM_CHOICES, odd_block, sheet_blocks
from .state import (
    OWN_SPACE,
    SPACE_KEY,
    StepRefused,
    TransformStore,
    home_url,
    needs_scope,
    registry,
    space_of,
)
from .step_form import build_form, picker_groups, read_step

logger = logging.getLogger(__name__)

TABLE_ID = "transform-preview"
PROFILE_TABLE_ID = "transform-profile"


def _store(request, create: bool = False) -> TransformStore | None:
    # a New rule page has no Transform data to upload: the notice waits for Transform itself
    for_rules = _for_rules(request)
    store, expired = registry.for_request(request, create=create, keep_notice=for_rules)
    if expired and not for_rules:
        messages.info(
            request,
            "Your earlier data was cleared because it was not used for a while. "
            "Nothing is kept on the server — please upload again.",
        )
    return store


def _home(request, table: str = "") -> HttpResponse:
    return redirect(home_url(request, table))


def _hx_home(request, table: str = "") -> HttpResponse:
    """Tell htmx to load the home page (after a dialog's form succeeded)."""
    response = HttpResponse(status=204)
    response["HX-Redirect"] = home_url(request, table)
    return response


# ---------- the page ----------


@require_GET
def home(request):
    if request.GET.get("space") == OWN_SPACE:  # the tab: links without a space open own work
        request.session.pop(SPACE_KEY, None)
    hooks = workspaces.provider()
    if hooks is not None and space_of(request) == OWN_SPACE and not needs_scope(request):
        return redirect(hooks.list_url(request))  # saved workspaces: pick one first
    if needs_scope(request):
        context = {
            "base_template": conf.get("BASE_TEMPLATE"),
            "header_template": conf.get("HEADER_TEMPLATE"),
        }
        return render(request, "transform_data/no_scope.html", context)
    store = _store(request)
    tables = store.result if store else {}
    selected = request.GET.get("table", "")
    current = store.table(selected) if store and selected else None
    if current is None and tables:  # the last step's answer, else the first table
        last_output = store.outcomes[-1].output_name if store.outcomes else ""
        current = store.table(last_output) or next(iter(tables.values()))
    context = {
        "base_template": conf.get("BASE_TEMPLATE"),
        "store": store,
        "tables": list(tables.values()),
        "current": current,
        "steps": _step_rows(store) if store else [],
        "last_operation": store.steps[-1]["operation"] if store and store.steps else "",
        "groups": picker_groups(),
        "download_names": downloads.default_download_names(store) if store else [],
        "recipe_hooks": bool(conf.get("RECIPE_SAVE")),
        "max_file_mb": core_conf.get("MAX_FILE_MB"),
        "max_files": core_conf.get("MAX_FILES_PER_UPLOAD"),
        "sources": company_data.sources(),
        "db_servers": conf.get("DB_ALLOW_SERVERS"),
        "db_kinds": KINDS,
        "db_ports": DEFAULT_PORTS,
        "recipe_needs": downloads.recipe_needs(store) if store else [],
        "ai_on": bool(conf.get("AI_PROVIDERS")),
        "host": store.host if store else None,
        "header_template": conf.get("HEADER_TEMPLATE"),
        "space": space_of(request),
        "workspace": workspaces.opened(request),
        "read_only": bool(getattr(workspaces.opened(request), "read_only", "")),
        "tab": _tab_of(request),
    }
    if store and tables:
        context["note_counts"] = data_notes.counts(store)
    if context["tab"] == "columns" and store:
        context.update(_columns_tab(store, selected, current))
        return render(request, "transform_data/home.html", context)
    if context["tab"] == "links" and store:
        context.update(
            link_rows=data_notes.link_rows(store),
            link_columns={
                table.name: [str(column) for column in table.frame.columns]
                for table in tables.values()
            },
            max_links=data_notes.MAX_LINKS,
        )
        return render(request, "transform_data/home.html", context)
    if context["tab"] != "load":
        return render(request, "transform_data/home.html", context)
    if current is not None:
        table = _preview_table(request, current)
        context.update(table=table, preview_rows=conf.get("PREVIEW_ROWS"))
        context.update(row_actions.menu(request, store, RowPick.WS_TABLE))
        if table.wants_csv:
            return table.csv_response()
        if request.headers.get("HX-Target") == TABLE_ID:
            return render(request, "transform_data/partials/preview_table.html", context)
        context["reconcile"] = downloads.reconcile_cards(store, current.name)
    return render(request, "transform_data/home.html", context)


# Load & transform · Column descriptions · Relationships · Errors & flags
TABS = ("load", "columns", "links", "rules")


def _tab_of(request) -> str:
    tab = request.GET.get("tab", "")
    return tab if tab in TABS else "load"


def _columns_tab(store: TransformStore, selected: str, current) -> dict:
    """The Column descriptions tab: the picked table's columns with their descriptions. A
    table that is gone but still has descriptions can be picked too (to remove them)."""
    gone_tables = data_notes.tables_with_gone_notes(store)
    name = selected if selected in gone_tables else (current.name if current else "")
    rows, gone = data_notes.column_rows(store, name) if name else ([], [])
    return {
        "note_table": name,
        "note_table_gone": name in gone_tables,
        "note_rows": rows,
        "note_gone": gone,
        "gone_tables": gone_tables,
        "max_note": data_notes.MAX_NOTE,
    }


@require_POST
def column_note_save(request):
    """Keep one column description (htmx, as the user types). `remove=1` takes away one whose
    column is gone: the row disappears."""
    store = _store(request)
    table, column = request.POST.get("table", ""), request.POST.get("column", "")
    removing = request.POST.get("remove") == "1"
    if store is None:
        logger.info("Column description refused: the tables are gone")
        return render(
            request,
            "transform_data/partials/note_status.html",
            {"problem": "Your tables are gone (not used for a while). Reload the page."},
        )
    try:
        kept = data_notes.set_note(
            store, table, column, "" if removing else request.POST.get("note", "")
        )
    except data_notes.NoteRefused as error:
        return render(request, "transform_data/partials/note_status.html", {"problem": str(error)})
    logger.info("Column description of %s.%s %s", table, column, "set" if kept else "removed")
    if removing:
        return HttpResponse("")  # the row goes away
    return render(
        request, "transform_data/partials/note_status.html", {"saved": True, "kept": kept}
    )


@require_POST
def relationship_add(request):
    """Keep one parent → child relationship, e.g. Invoices.Inv_No → Invoice_Lines.Inv_No."""
    store = _store(request)
    if store is None:
        logger.info("Relationship refused: the tables are gone")
        messages.error(request, "Your tables are gone (not used for a while). Add them again.")
        return redirect(home_url(request, tab="links"))
    try:
        link = data_notes.add_link(store, request.POST)
    except data_notes.NoteRefused as error:
        messages.error(request, str(error))
        return redirect(home_url(request, tab="links"))
    logger.info("Relationship %s added", _link_text(link))
    messages.success(request, f"Added the relationship {_link_text(link)}.")
    return redirect(home_url(request, tab="links"))


@require_POST
def relationship_remove(request):
    store = _store(request)
    if store is None:
        logger.info("Relationship remove refused: the tables are gone")
        messages.error(request, "Your tables are gone (not used for a while). Add them again.")
        return redirect(home_url(request, tab="links"))
    gone = data_notes.remove_link(store, request.POST)
    if gone is None:
        logger.info("Relationship remove refused: no such relationship")
        messages.error(request, "That relationship is already gone.")
    else:
        logger.info("Relationship %s removed", _link_text(gone))
        messages.success(request, f"Removed the relationship {_link_text(gone)}.")
    return redirect(home_url(request, tab="links"))


def _link_text(link: dict) -> str:
    return (
        f"{link['parent_table']}.{link['parent_column']} → "
        f"{link['child_table']}.{link['child_column']}"
    )


def _step_rows(store: TransformStore) -> list[dict]:
    rows = []
    for index, step in enumerate(store.steps):
        outcome = store.outcomes[index] if index < len(store.outcomes) else None
        rows.append(
            {
                "number": index + 1,
                "headline": step_headline(step, index).split(". ", 1)[-1],
                "status": outcome.status if outcome else "not run",
                "message": outcome.message if outcome else "Not run: an earlier step stopped.",
                "output": step["output"]["name"],
                "last": index == len(store.steps) - 1,
                "rows": outcome.rows_after if outcome and outcome.ok else None,
            }
        )
    return rows


def _preview_table(request, current, params=None) -> RowsTable:
    """The table on screen, through django-datatable (filter, sort, pages, CSV). Each row's
    "tick" is its row number (1 = the first), for the tick boxes of Actions ▾. `params`: a
    sent page's filters instead of the request's (row_actions.send)."""
    frame = current.frame.head(conf.get("PREVIEW_ROWS"))
    keys = [f"c{index}" for index in range(len(frame.columns))]
    columns = []
    for key, name in zip(keys, frame.columns, strict=True):
        series = frame[name]
        kind = series.dtype.kind
        if kind == "b":
            columns.append(Column(key, str(name), type=CHOICE, choices=YES_NO))
        elif kind in "iuf":
            columns.append(Column(key, str(name), type=NUMBER))
        elif kind == "M" and not _has_time(series):
            columns.append(Column(key, str(name), type=DATE))
        else:  # text, and dates with a time (shown as text: dd-mm-yyyy hh:mm)
            columns.append(Column(key, str(name), type=TEXT))
    timed = {
        key
        for key, name in zip(keys, frame.columns, strict=True)
        if frame[name].dtype.kind == "M" and _has_time(frame[name])
    }
    rows = [
        {
            "tick": number,
            **{
                key: display_value(_plain(value)) if key in timed else _plain(value)
                for key, value in zip(keys, record, strict=True)
            },
        }
        for number, record in enumerate(frame.itertuples(index=False, name=None), start=1)
    ]
    return RowsTable(
        request if params is None else params,
        rows,
        columns,
        table_id=TABLE_ID,
        scope=current.name,  # each table keeps its own filters (columns are c0, c1... in all)
        base_url=request.path,
        keep=("table",),
        default_sort=(),
        search_fields=tuple(keys),
        search_placeholder="Search this table",
        noun="rows",
        sticky_header=True,
    )


def _has_time(series) -> bool:
    filled = series.dropna()
    return bool(len(filled)) and bool((filled != filled.dt.normalize()).any())


def _plain(value):
    """A pandas cell as a plain Python value (blank for NaN / NaT / <NA>)."""
    if value is None or (pd.api.types.is_scalar(value) and pd.isna(value)):
        return None
    if hasattr(value, "to_pydatetime"):
        moment = value.to_pydatetime()
        return moment if moment.hour or moment.minute or moment.second else moment.date()
    if hasattr(value, "item"):  # numpy number / bool
        return value.item()
    return value


# ---------- table profile (popup) ----------


@require_GET
def table_profile(request):
    """What each column of a table holds: type, blanks, distinct values, range, examples."""
    store = _store(request)
    name = request.GET.get("table", "")
    current = store.table(name) if store and name else None
    if not request.headers.get("HX-Request"):  # opened outside the popup, e.g. a reload
        return _home(request, name)
    if current is None:
        logger.info("Profile asked for a missing table: %s", name)
        return render(request, "transform_data/partials/profile.html", {"missing": name})
    profile = profile_of(current.frame)
    rows = [
        {**row, "smallest": _plain(row["smallest"]), "largest": _plain(row["largest"])}
        for row in profile.rows
    ]
    columns = [
        Column("column", "Column", type=TEXT),
        Column("type", "Looks like", type=CHOICE, choices=_choices(rows, "type")),
        Column("filled", "Filled", type=NUMBER),
        Column("blank", "Blank", type=NUMBER),
        Column("blank_pct", "Blank %", type=NUMBER),
        Column("distinct", "Distinct", type=NUMBER),
        Column("smallest", "Smallest", type=TEXT, sortable=False, filterable=False),
        Column("largest", "Largest", type=TEXT, sortable=False, filterable=False),
        Column("examples", "Examples", type=TEXT, sortable=False),
    ]
    table = RowsTable(
        request,
        rows,
        columns,
        table_id=PROFILE_TABLE_ID,
        base_url=request.path,
        keep=("table",),
        default_sort=(),
        search_fields=("column", "examples"),
        search_placeholder="Find a column",
        noun="columns",
        push_url=False,
        default_per_page=50,
    )
    context = {"current": current, "profile": profile, "table": table}
    if table.wants_csv:
        return table.csv_response()
    if request.headers.get("HX-Target") == PROFILE_TABLE_ID:
        return render(request, "transform_data/partials/profile_table.html", context)
    return render(request, "transform_data/partials/profile.html", context)


def _choices(rows: list[dict], key: str) -> dict[str, str]:
    """The tick-list options for a column: each value it holds, as itself."""
    return {value: value for value in sorted({row[key] for row in rows})}


# ---------- uploads ----------


@csrf_exempt  # CSRF is checked in _receive_upload, after the memory-only handler is set
@require_POST
def upload(request):
    if "file" not in conf.get("SOURCES"):
        logger.info("Upload refused: the file source is switched off")
        messages.error(request, "Uploading files is switched off on this site.")
        return _home(request)
    try:
        registry.check_capacity()
    except ServerBusy as error:
        messages.error(request, str(error))
        return _home(request)
    handler = MemoryOnlyUploadHandler(
        request,
        max_file_bytes=core_conf.get("MAX_FILE_MB") * MB,
        max_files=core_conf.get("MAX_FILES_PER_UPLOAD"),
    )
    request.upload_handlers = [handler]
    return _receive_upload(request, handler)


@csrf_protect
def _receive_upload(request, handler):
    files = request.FILES.getlist("files")
    store = _store(request, create=True)
    for file_name in handler.too_big:
        logger.info("Upload refused, over size limit: %s", file_name)
        messages.error(
            request, f"{file_name}: larger than the {core_conf.get('MAX_FILE_MB')} MB limit."
        )
    if handler.too_many:
        logger.info("Upload refused, too many files: %s", handler.too_many)
        messages.error(
            request,
            f"Only {core_conf.get('MAX_FILES_PER_UPLOAD')} files at once. Upload these again: "
            + ", ".join(handler.too_many),
        )
    if not files and not handler.too_big and not handler.too_many:
        logger.info("Upload refused: no files")
        messages.error(request, "Choose at least one CSV, Excel or JSON file.")
    last = ""
    for uploaded in files:
        try:
            names = store.add_upload(uploaded.name, uploaded.file)
        except UploadRejected as error:
            logger.info("Upload rejected: %s: %s", uploaded.name, error)
            messages.error(request, f"{uploaded.name}: {error}")
            continue
        finally:
            uploaded.close()  # free the file's memory before reading the next one
        last = names[-1]
        rows = sum(len(store.uploads[name].frame) for name in names)
        row_word = "row" if rows == 1 else "rows"
        messages.success(
            request, f"{uploaded.name}: loaded as {', '.join(names)} ({rows:,} {row_word})."
        )
    return _home(request, last)


# ---------- files, checked first: preview rows → load → fix odd values ----------
# The add-data form posts here with htmx; each screen is swapped into the upload dialog.
# Errors on the preview / fix screens go under its form, so the user's picks are kept.


@csrf_exempt  # CSRF is checked in _receive_upload_preview, after the memory-only handler
@require_POST
def upload_preview(request):
    """Show the first and last rows of the picked files, to pick the header and bottom rows."""
    switched_off = _source_switched_off(request, "file")
    if switched_off:
        return switched_off
    try:
        registry.check_capacity()
    except ServerBusy as error:
        return _source_error(request, str(error))
    handler = MemoryOnlyUploadHandler(
        request,
        max_file_bytes=core_conf.get("MAX_FILE_MB") * MB,
        max_files=core_conf.get("MAX_FILES_PER_UPLOAD"),
    )
    request.upload_handlers = [handler]
    return _receive_upload_preview(request, handler)


@csrf_protect
def _receive_upload_preview(request, handler):
    store = _store(request, create=True)
    errors = [
        f"{file_name}: larger than the {core_conf.get('MAX_FILE_MB')} MB limit."
        for file_name in handler.too_big
    ]
    if handler.too_many:
        errors.append(
            f"Only {core_conf.get('MAX_FILES_PER_UPLOAD')} files at once. Add these again: "
            + ", ".join(handler.too_many)
        )
    files = []
    for uploaded in request.FILES.getlist("files"):
        try:
            files.append((uploaded.name, uploaded.read()))
        finally:
            uploaded.close()
    if not files and not errors:
        errors.append("Choose at least one CSV, Excel or JSON file.")
    pending, refused = store.preview_upload(files)
    errors += refused
    for error in errors:
        logger.info("Upload refused: %s", error)
    if pending.files and not any(file.previews for file in pending.files) and not errors:
        _, json_files = _preview_sheets(store, pending)  # JSON only: load at once, with the
        names = {(number, 0): line["name"] for number, line in enumerate(json_files)}  # names
        return _load_checked_files(request, store, pending.upload_id, {}, names)
    sheets, json_files = _preview_sheets(store, pending)
    return render(
        request,
        "transform_data/partials/upload_preview.html",
        {
            "pending": pending,
            "sheets": sheets,
            "json_files": json_files,
            "errors": errors,
            "max_name": MAX_SHEET_NAME_LENGTH,
        },
    )


def _preview_sheets(store: TransformStore, pending) -> tuple[list[dict], list[dict]]:
    """One block per CSV file or Excel sheet for the preview screen, and one line per JSON
    file; each with the name its Table name box starts with."""
    keys, sheets, usual = [], [], []
    json_files = []
    for number, file in enumerate(pending.files):
        stem = os.path.splitext(file.name)[0]
        if not file.previews:
            json_files.append({"key": f"{number}-0", "file": file.name, "number": number})
            usual.append((stem, ""))
        for sheet_number, preview in enumerate(file.previews):
            keys.append(f"{number}-{sheet_number}")
            sheet = preview.name if file.is_excel else ""
            sheets.append((file.name, sheet, preview))
            several = file.is_excel and len(file.previews) > 1
            usual.append((f"{stem} – {preview.name}" if several else stem, sheet))
    names = iter(store.suggested_names(usual))
    blocks = sheet_blocks(sheets)
    by_key = dict(zip(keys, blocks, strict=True))
    json_by_number = {line["number"]: line for line in json_files}
    for number, file in enumerate(pending.files):  # the same order as `usual`
        if not file.previews:
            json_by_number[number]["name"] = next(names)
        for sheet_number in range(len(file.previews)):
            block = by_key[f"{number}-{sheet_number}"]
            block["key"] = f"{number}-{sheet_number}"  # fields header-/skip-/name-<file>-<sheet>
            block["name"] = next(names)
    return blocks, json_files


def _fix_blocks(store: TransformStore) -> list[dict]:
    """The mixed columns of the staged files, for the fix screen."""
    return [
        odd_block(
            fix.key, fix.column, fix.kind, fix.bad_values, TRANSFORM_CHOICES, where=fix.file_name
        )
        for fix in store.fixes()
    ]


def _row_picks(post) -> dict[tuple[int, int], tuple[int | None, int]]:
    """(file, sheet) → (header row, rows to skip) from the preview form's
    header-<file>-<sheet> / skip-<file>-<sheet> fields. Raises UploadRejected."""
    picks: dict[tuple[int, int], tuple[int | None, int]] = {}
    for field_name, value in post.items():
        if not field_name.startswith("header-"):
            continue
        key = field_name.removeprefix("header-")
        try:
            number, sheet_number = (int(part) for part in key.split("-"))
        except ValueError:
            continue  # not one of ours
        header_text, skip_text = value.strip(), post.get(f"skip-{key}", "").strip() or "0"
        if not header_text.isdigit() or not skip_text.isdigit():
            raise UploadRejected(
                "The header row and the rows to skip must be whole numbers, e.g. 4 and 1."
            )
        picks[(number, sheet_number)] = (int(header_text) or None, int(skip_text))
    return picks


def _typed_names(post) -> dict[tuple[int, int], str]:
    """(file, sheet) → the table name typed in the preview's name-<file>-<sheet> box."""
    names = {}
    for field_name, value in post.items():
        if not field_name.startswith("name-"):
            continue
        try:
            number, sheet_number = (int(part) for part in field_name[5:].split("-"))
        except ValueError:
            continue  # not one of ours
        names[(number, sheet_number)] = value.strip()
    return names


def _loaded_files_message(store: TransformStore, loaded: list[tuple[str, list[str]]]) -> str:
    return " ".join(_loaded_message(store, file_name, names) for file_name, names in loaded)


def _load_checked_files(
    request, store: TransformStore, upload_id: str, picks, names=None
) -> HttpResponse:
    """Load; then go home, or show the fix screen when some columns have odd values."""
    try:
        loaded = store.load_pending_files(upload_id, picks, names)
    except UploadRejected as error:
        logger.info("File load refused: %s", error)
        return _source_error(request, str(error))
    if loaded is None:
        response = render(
            request,
            "transform_data/partials/upload_fix.html",
            {"staged": store.staged, "fixes": _fix_blocks(store)},
        )
        response["HX-Retarget"] = "#upload-dialog-body"  # replace the preview, not its error
        response["HX-Reswap"] = "innerHTML"
        return response
    messages.success(request, _loaded_files_message(store, loaded))
    return _hx_home(request, loaded[-1][1][-1])


def _file_step_refused(request) -> HttpResponse | None:
    """Files switched off, or the server is full: say so instead of adding tables."""
    switched_off = _source_switched_off(request, "file")
    if switched_off:
        return switched_off
    try:
        registry.check_capacity()
    except ServerBusy as error:
        return _source_error(request, str(error))
    return None


@require_POST
def upload_load(request):
    """Load the checked files with the header row and bottom rows the user picked."""
    refused = _file_step_refused(request)
    if refused:
        return refused
    store = _store(request)
    if store is None:
        return _source_error(request, "These files are no longer waiting. Pick them again.")
    try:
        picks = _row_picks(request.POST)
    except UploadRejected as error:
        logger.info("File load refused: %s", error)
        return _source_error(request, str(error))
    return _load_checked_files(
        request, store, request.POST.get("upload_id", ""), picks, _typed_names(request.POST)
    )


@require_POST
def upload_fix(request):
    """Fix the odd values in mostly-number (or date) columns as chosen, then add the tables."""
    refused = _file_step_refused(request)
    if refused:
        return refused
    store = _store(request)
    if store is None:
        return _source_error(request, "These files are no longer waiting. Pick them again.")
    choices = {key: value for key, value in request.POST.items() if key.startswith("fix-")}
    try:
        loaded = store.finish_staged(request.POST.get("staged_id", ""), choices)
    except (UploadRejected, FixRejected) as error:
        logger.info("Column fix refused: %s", error)
        return _source_error(request, str(error))
    messages.success(request, _loaded_files_message(store, loaded))
    return _hx_home(request, loaded[-1][1][-1])


def _names_by_prefix(post, prefix: str) -> dict[str, str]:
    """{what: name} from the boxes called <prefix><what>, e.g. name:orders → "Orders 2025".
    Empty boxes are left out (the usual name is used)."""
    return {
        field_name.removeprefix(prefix): value.strip()
        for field_name, value in post.items()
        if field_name.startswith(prefix) and value.strip()
    }


# ---------- databases and web APIs ----------
# The forms post with htmx. An error is swapped in under the form (so nothing typed is lost
# and nothing typed, like a password, is sent back); success sends the browser home.

DEFAULT_PORTS = {"postgres": 5432, "mysql": 3306}


def _source_error(request, message: str) -> HttpResponse:
    return render(request, "transform_data/partials/source_error.html", {"message": message})


def _source_switched_off(request, source: str) -> HttpResponse | None:
    if source in conf.get("SOURCES"):
        return None
    logger.info("Refused: the %s source is switched off", source)
    return _source_error(request, "This way of adding data is switched off on this site.")


def _loaded_message(store: TransformStore, source: str, names: list[str]) -> str:
    rows = sum(len(store.uploads[name].frame) for name in names)
    row_word = "row" if rows == 1 else "rows"
    return f"{source}: loaded as {', '.join(names)} ({rows:,} {row_word})."


def _server_from(post) -> Server:
    kind = post.get("kind", "")
    port_text = post.get("port", "").strip()
    if port_text and not port_text.isdigit():
        raise UploadRejected("The port must be a number, e.g. 5432 for PostgreSQL, 3306 for MySQL.")
    return Server(
        kind=kind,
        host=post.get("host", "").strip(),
        port=int(port_text) if port_text else DEFAULT_PORTS.get(kind, 0),
        database=post.get("database", "").strip(),
        user=post.get("user", "").strip(),
        password=post.get("password", ""),
        require_ssl=post.get("require_ssl") == "on",
    )


@csrf_exempt  # CSRF is checked in _receive_db_connect, after the memory-only handler is set
@require_POST
def db_connect(request):
    """Connect to a database (a SQLite file or a live server) and show its tables to tick."""
    switched_off = _source_switched_off(request, "sql")
    if switched_off:
        return switched_off
    try:
        registry.check_capacity()
    except ServerBusy as error:
        return _source_error(request, str(error))
    handler = MemoryOnlyUploadHandler(
        request, max_file_bytes=core_conf.get("MAX_FILE_MB") * MB, max_files=1
    )
    request.upload_handlers = [handler]
    return _receive_db_connect(request, handler)


@csrf_protect
def _receive_db_connect(request, handler):
    store = _store(request, create=True)
    limits = conf.db_limits()
    try:
        if request.POST.get("mode") == "sqlite":
            if handler.too_big:
                raise UploadRejected(f"Larger than the {core_conf.get('MAX_FILE_MB')} MB limit.")
            uploaded = request.FILES.get("file")
            if uploaded is None:
                raise UploadRejected("Choose a SQLite file (.db, .sqlite or .sqlite3).")
            try:
                data = uploaded.read()
            finally:
                uploaded.close()
            tables = store.connect_sqlite(uploaded.name, data, limits)
        else:
            tables = store.connect_server(
                _server_from(request.POST), limits, conf.get("DB_BLOCK_INTERNAL")
            )
    except UploadRejected as error:  # findata.core logs the details (never the password)
        logger.info("Database connect refused: %s", error)
        return _source_error(request, str(error))
    if not tables:
        logger.info("Database has no tables: %s", store.pending.label)
        return _source_error(request, "Connected, but this database has no tables or views.")
    return render(
        request,
        "transform_data/partials/db_tables.html",
        {"source": store.pending, "tables": tables},
    )


@require_POST
def db_load(request):
    """Load the ticked tables (and the query) from the connected database."""
    switched_off = _source_switched_off(request, "sql")
    if switched_off:
        return switched_off
    try:
        registry.check_capacity()
    except ServerBusy as error:
        return _source_error(request, str(error))
    store = _store(request)
    if store is None:
        return _source_error(request, "The database connection was closed. Connect again.")
    label = store.pending.label if store.pending else "Database"
    try:
        names = store.load_from_database(
            request.POST.get("source_id", ""),
            request.POST.getlist("tables"),
            request.POST.get("query", ""),
            conf.db_limits(),
            conf.get("DB_BLOCK_INTERNAL"),
            names=_names_by_prefix(request.POST, "name:"),
            query_name=request.POST.get("query_name", "").strip(),
        )
    except UploadRejected as error:
        logger.info("Database load refused: %s", error)
        return _source_error(request, str(error))
    except Exception:  # an unexpected value in the data: say so instead of a blank 500
        logger.exception("Database load failed unexpectedly: %s", label)
        return _source_error(
            request,
            "These tables could not be read (an unexpected value in the data). Try fewer "
            "tables, or a query that picks only the columns you need.",
        )
    messages.success(request, _loaded_message(store, label, names))
    return _hx_home(request, names[-1])


@require_POST
def api_fetch(request):
    """Fetch JSON from a web API into tables."""
    switched_off = _source_switched_off(request, "api")
    if switched_off:
        return switched_off
    try:
        registry.check_capacity()
    except ServerBusy as error:
        return _source_error(request, str(error))
    store = _store(request, create=True)
    api_request = ApiRequest(
        url=request.POST.get("url", "").strip(),
        method=request.POST.get("method", "GET").upper(),
        headers=request.POST.get("headers", ""),
        body=request.POST.get("body", ""),
    )
    try:
        names = store.add_api(
            api_request,
            request.POST.get("rows_at", "").strip(),
            conf.api_limits(),
            name=request.POST.get("name", "").strip(),
        )
    except UploadRejected as error:  # includes ApiFailed; findata.core never logs the headers
        logger.info("API fetch refused: %s: %s", safe_url(api_request.url), error)
        return _source_error(request, str(error))
    messages.success(request, _loaded_message(store, safe_url(api_request.url), names))
    return _hx_home(request, names[-1])


# ---------- company data (company_data.py): the host's own datasets, no login ----------


@require_GET
def company_list(request):
    """The company's datasets to tick (loaded when the tab is first shown)."""
    switched_off = _source_switched_off(request, "company")
    if switched_off:
        return switched_off
    host = company_data.provider()
    if host is None:
        logger.info("Company data list refused: not set up")
        return _source_error(request, "Company data is not set up on this site.")
    try:
        found = host.datasets(request)
    except Exception:  # the host's own code: say so instead of a blank 500
        logger.exception("Company data: the list failed")
        return _source_error(request, "The company's datasets could not be listed. Try again.")
    context = {
        "datasets": found,
        "as_name": request.GET.get("as_name", "").strip(),
        "can_query": company_data.can_query(),
        "date_picks": company_data.DATE_PICKS.items(),
        "filter_ops": {"words": company_data.OPS, "kinds": company_data.OPS_BY_KIND},
        "max_filters": company_data.MAX_FILTERS,
        "filter_units": company_data.UNITS,
        "can_list_values": company_data.can_list_values(),
        "can_count": company_data.can_count(),
    }
    return render(request, "transform_data/partials/company_tables.html", context)


@require_POST
def company_load(request):
    """Load the ticked datasets, and the result of the user's own SELECT (`query`, a table
    called "query"). `as_name` (one dataset): load it under that name, to stand in for a
    recipe's table that is gone. `dates:<name>` (a periodic report): which As-of dates to
    bring, e.g. "month_ends" (default "all")."""
    switched_off = _source_switched_off(request, "company")
    if switched_off:
        return switched_off
    try:
        registry.check_capacity()
    except ServerBusy as error:
        return _source_error(request, str(error))
    picked = list(dict.fromkeys(request.POST.getlist("datasets")))
    as_name = request.POST.get("as_name", "").strip()
    select = "" if as_name else request.POST.get("query", "").strip()
    if not picked and not select:
        logger.info("Company data load refused: nothing ticked")
        return _source_error(request, "Tick at least one dataset, or write a SELECT.")
    if as_name and len(picked) > 1:
        logger.info("Company data load refused: several datasets for %s", as_name)
        return _source_error(request, f"Pick one dataset to use as “{as_name}”.")
    dates = {name: request.POST.get(f"dates:{name}") or company_data.ALL_DATES for name in picked}
    typed = _names_by_prefix(request.POST, "name:")  # {dataset: name typed}
    query_name = request.POST.get("query_name", "").strip() if select else ""
    odd = [name for name, choice in dates.items() if choice not in company_data.DATE_PICKS]
    if odd:
        logger.info("Company data load refused: dates choice for %s", odd[0])
        return _source_error(request, f"Pick which dates of “{odd[0]}” to bring again.")
    try:  # "＋ Filter rows" (not when standing in for a recipe's table)
        filters = {
            name: [] if as_name else company_data.read_filters(request.POST, name)
            for name in picked
        }
    except UploadRejected as error:  # logged where it is raised
        return _source_error(request, str(error))
    try:
        frames = [
            (
                as_name or typed.get(name) or name,
                company_data.source_of(name, dates[name], filters[name]),
                company_data.read(request, name, dates[name], filters[name]),
            )
            for name in picked
        ]
        if select:
            frames.append(
                (
                    query_name or company_data.QUERY_TABLE,
                    company_data.query_source(select),
                    company_data.query(request, select),
                )
            )
    except UploadRejected as error:  # the hook logged it
        return _source_error(request, str(error))
    except Exception:  # the host's own code: say so instead of a blank 500
        logger.exception("Company data: reading %s failed", picked)
        return _source_error(
            request, "These datasets could not be read (an unexpected value). Try fewer."
        )
    store = _store(request, create=True)
    try:
        typed_at = {index for index, name in enumerate(picked) if typed.get(name) and not as_name}
        if query_name:
            typed_at.add(len(frames) - 1)
        names = store.add_company(frames, typed=typed_at)
    except UploadRejected as error:  # logged where it is raised
        return _source_error(request, str(error))
    _fill_company_notes(request, store, names)
    _add_company_links(request, store, names)
    messages.success(request, _loaded_message(store, "Company data", names))
    return _hx_home(request, names[-1])


@require_GET
def company_values(request):
    """{"values": [{"value", "rows"}]}: a column's most common values, for the
    "is one of" list (`dataset`, `column`, `q`: only values containing it)."""
    if "company" not in conf.get("SOURCES"):
        logger.info("Company data values refused: switched off")
        return JsonResponse({"values": [], "error": "Company data is switched off."})
    name, column = request.GET.get("dataset", ""), request.GET.get("column", "")
    try:
        registry.check_capacity()
        found = company_data.filter_values(request, name, column, request.GET.get("q", ""))
    except (UploadRejected, ServerBusy) as error:  # logged where it is raised
        return JsonResponse({"values": [], "error": str(error)})
    except Exception:  # the host's own code: the user can still type the values
        logger.exception("Company data: values of %s.%s could not be read", name, column)
        return JsonResponse({"values": [], "error": "The values could not be listed: type them."})
    return JsonResponse({"values": found[: company_data.MAX_VALUES]})


@require_POST
def company_count(request):
    """ "≈ 21,200 rows will load": the rows the dataset `dataset` (in the query string)
    would bring with the dates and filters filled in under it on the form."""
    if "company" not in conf.get("SOURCES"):
        return HttpResponse("")
    name = request.GET.get("dataset", "")
    dates = request.POST.get(f"dates:{name}") or company_data.ALL_DATES
    try:
        registry.check_capacity()
        filters = company_data.read_filters(request.POST, name)
        rows = company_data.count(request, name, dates, filters)
    except (
        UploadRejected,
        ServerBusy,
    ) as error:  # logged where it is raised: often a line half filled in
        return HttpResponse(format_html('<span class="text-warning">{}</span>', str(error)))
    except Exception:  # the host's own code: Load still works and checks the rows
        logger.exception("Company data: counting %s failed", name)
        return HttpResponse("The rows could not be counted now.")
    limit = conf.get("DB_MAX_ROWS")
    word = "row" if rows == 1 else "rows"
    if rows > limit:
        text = '<span class="text-warning">≈ {} {}: more than the {} that can load. Add a filter.</span>'
        return HttpResponse(format_html(text, f"{rows:,}", word, f"{limit:,}"))
    return HttpResponse(format_html("≈ {} {} will load", f"{rows:,}", word))


def _fill_company_notes(request, store: TransformStore, names=None) -> None:
    """Put each company dataset's own column descriptions into the empty boxes of its table
    (`names`: just these tables; None: every company table). Typed text is never changed."""
    if company_data.provider() is None:
        return
    for name, table in list(store.uploads.items()):
        source = table.input_source or {}
        if names is not None and name not in names:
            continue
        if source.get("type") != company_data.SOURCE_TYPE or not source.get("dataset"):
            continue
        found = company_data.column_descriptions(request, source["dataset"])
        if data_notes.fill_empty(store, name, found):
            logger.info("Column descriptions of %s filled from company data", name)


def _add_company_links(request, store: TransformStore, names: list[str]) -> None:
    """Add the company's own links (a column that points to another dataset) between the
    company tables on the page, when one end is a table just loaded (`names`). Once: a link
    the user removed comes back only if one of its tables is loaded again."""
    if company_data.provider() is None:
        return
    by_dataset = {}  # "customers" → the page's tables read from that dataset
    for name, table in list(store.uploads.items()):
        source = table.input_source or {}
        if source.get("type") == company_data.SOURCE_TYPE and source.get("dataset"):
            by_dataset.setdefault(source["dataset"].casefold(), []).append(name)
    links = []
    for dataset, children in by_dataset.items():
        for found in company_data.column_links(request, dataset):
            for parent in by_dataset.get(found["parent"].casefold(), []):
                links.extend(
                    {
                        "parent_table": parent,
                        "parent_column": found["parent_column"],
                        "child_table": child,
                        "child_column": found["column"],
                    }
                    for child in children
                    if parent in names or child in names
                )
    added = data_notes.add_company_links(store, links)
    if added:
        logger.info("%s relationship(s) added from company data", added)


def _load_company_tables(request, store: TransformStore, pipeline) -> list[str]:
    """Read the recipe's company-data tables again (fresh rows, nothing asked), under the
    recipe's table names. Returns the warnings, e.g. a dataset that is gone."""
    if company_data.provider() is None:
        return []
    loaded = {name_key(name) for name in store.uploads}
    frames, warnings = [], []
    for table in pipeline.tables:
        source = table.source or {}
        if source.get("type") != company_data.SOURCE_TYPE or name_key(table.name) in loaded:
            continue
        try:
            frames.append((table.name, dict(source), company_data.read_source(request, source)))
        except UploadRejected as error:  # the hook logged it
            warnings.append(str(error))
        except Exception:  # the host's own code: say so instead of a blank 500
            logger.exception("Company data: reading %s for a recipe failed", table.name)
            warnings.append(f"“{table.name}” could not be read from company data. Try again.")
    if frames:
        try:
            store.add_company(frames)
        except UploadRejected as error:  # logged where it is raised
            warnings.append(str(error))
    return warnings


@require_POST
def remove_table(request):
    store = _store(request)
    name = request.POST.get("name", "")
    if store is not None:
        try:
            store.remove_upload(name)
            messages.success(request, f"Removed “{name}”.")
        except StepRefused as error:  # logged where it is raised
            messages.error(request, str(error))
    return _home(request)


@require_POST
def start_over(request):
    registry.clear(request)
    messages.success(request, "Everything was cleared. Upload a file to start again.")
    return _home(request)


# ---------- steps ----------


@require_GET
def step_picker(request):
    """Dialog body: choose what kind of step to add."""
    return render(
        request,
        "transform_data/partials/step_picker.html",
        {"groups": picker_groups(), "table": request.GET.get("table", "")},
    )


def _form_tables(store: TransformStore, editing: bool):
    return store.tables_before_last() if editing else store.result


def step_form(request):
    """Dialog body: the form for one operation. GET = fresh form; POST = redraw with what
    the user filled in (after picking another table or option)."""
    store = _store(request)
    data = request.POST if request.method == "POST" else request.GET
    operation = data.get("operation", "")
    editing = data.get("edit") == "1"
    if store is None or not store.result:
        return HttpResponseBadRequest("Upload a file first.")
    try:
        get_operation(operation)
    except TransformError:
        return HttpResponseBadRequest("Unknown step.")
    existing = store.steps[-1] if editing and store.steps else None
    tables = _form_tables(store, editing and existing is not None)
    form = build_form(
        operation,
        tables,
        data=request.POST if request.method == "POST" else None,
        existing=existing if request.method == "GET" else None,
        preferred_table=data.get("table", ""),
    )
    form.editing = existing is not None
    return render(request, "transform_data/partials/step_form.html", _form_context(form))


def _step_ui(proposal_id: str = "", index: int = 0) -> dict:
    """Where the step form posts and redraws: the step dialog, or (with a proposal_id) the
    AI dialog, editing suggested step `index`. Ids differ so both can be on the page."""
    if not proposal_id:
        return {
            "form_id": "step-form",
            "target": "#step-dialog-body",
            "save_url": reverse("transform_data:step_save"),
            "redraw_url": reverse("transform_data:step_form"),
            "check_id": "formula-check",
        }
    return {
        "form_id": "ai-step-form",
        "target": "#ai-work",
        "save_url": reverse("transform_data:ai_step_save"),
        "redraw_url": reverse("transform_data:ai_step_form"),
        "check_id": "ai-formula-check",
        "ai": True,
        "proposal_id": proposal_id,
        "index": index,
        "number": index + 1,
    }


# The formula box's sign chips: (sign, tooltip).
FORMULA_SIGNS = [
    ("+", "Add (a date + 30 = 30 days later)"),
    ("-", "Subtract (a date - 7 = 7 days earlier)"),
    ("*", "Multiply"),
    ("/", "Divide (÷ by 0 gives a blank)"),
    ("(", "Open bracket"),
    (")", "Close bracket"),
    ("&", 'Join text, e.g. [City] & " - " & [Branch]'),
    ("=", "Equal"),
    ("<>", "Not equal"),
    (">", "Greater than"),
    ("<", "Less than"),
    (">=", "At least"),
    ("<=", "At most"),
    ("AND", "Both must be true"),
    ("OR", "Either can be true"),
    ("NOT", "The opposite"),
]
# A column chip's icon and tooltip, by the kind a formula sees.
FORMULA_KIND_ICONS = {
    "number": ("#", "Numbers"),
    "text": ("Aa", "Text"),
    "date": ("📅", "Dates"),
    "yes/no": ("✓", "Yes / No"),
}


def _form_context(form, error: str = "", ui: dict | None = None) -> dict:
    return {
        "form": form,
        "error": error,
        "ui": ui or _step_ui(),
        # (name, help line, the example a click inserts)
        "functions": [
            (name, help_text, FUNCTION_SAMPLES.get(name, name + "("))
            for name, help_text in FUNCTIONS.items()
            if name not in AGGREGATES
        ],
        "signs": FORMULA_SIGNS,
        "formula_chips": [
            (column, *FORMULA_KIND_ICONS.get(form.formula_kinds.get(column, ""), ("", "")))
            for column in form.columns
        ],
    }


@require_POST
def step_save(request):
    """Add the step (or replace the last one). On a problem, redraw the form with it."""
    store = _store(request)
    if store is None:
        return _hx_home(request)
    operation = request.POST.get("operation", "")
    try:
        get_operation(operation)
    except TransformError:
        logger.info("Step save refused: unknown operation %r", operation)
        return HttpResponseBadRequest("Unknown step.")
    editing = request.POST.get("edit") == "1" and bool(store.steps)
    tables = _form_tables(store, editing)
    try:
        step = read_step(operation, request.POST, tables)
        outcome = store.replace_last(step, tables) if editing else store.add_step(step)
    except (TransformError, StepRefused) as error:
        logger.info("Step not added: %s", error)
        form = build_form(operation, tables, data=request.POST)
        form.editing = editing
        return render(
            request, "transform_data/partials/step_form.html", _form_context(form, str(error))
        )
    verb = "Changed" if editing else "Added"
    note = f" Note: {outcome.message}" if outcome.message else ""
    messages.success(request, f"{verb} step {len(store.steps)}: {outcome.label}.{note}")
    return _hx_home(request, outcome.output_name)


@require_POST
def step_undo(request):
    store = _store(request)
    if store is not None and store.steps:
        store.undo_last()
        messages.success(request, "The last step was removed.")
    return _home(request)


@require_POST
def steps_clear(request):
    store = _store(request)
    if store is not None:
        store.clear_steps()
        messages.success(request, "All steps were removed. Your uploaded tables are unchanged.")
    return _home(request)


@require_POST
def formula_check(request):
    """Live ✓ / ✗ under the formula box, with example answers from the first rows."""
    store = _store(request)
    formula = request.POST.get("p_expression", "")
    table_name = request.POST.get("in_source", "")
    editing = request.POST.get("edit") == "1"
    context = {"formula": formula}
    if not formula.strip():
        return render(request, "transform_data/partials/formula_check.html", context)
    tables = _form_tables(store, editing and bool(store.steps)) if store else {}
    if store and request.POST.get("proposal_id"):  # editing a step the AI suggested
        try:
            _, before = store.ai_tables(request.POST["proposal_id"])
            index = int(request.POST.get("ai_index", ""))
            if not 0 <= index < len(before):
                raise AiFailed("That step is no longer in the list.")
            tables = before[index]
        except (AiFailed, ValueError) as error:
            logger.info("Formula check on a suggested step refused: %s", error)
            context["error"] = str(error) if isinstance(error, AiFailed) else "Unknown step."
            return render(request, "transform_data/partials/formula_check.html", context)
    held = next((t for n, t in tables.items() if name_key(n) == name_key(table_name)), None)
    if held is None:
        context["error"] = "Choose a table first."
    else:
        try:
            kind, examples = formula_preview(held.frame, formula)
            context.update(ok=True, kind=kind, examples=examples)
        except FormulaError as error:
            context["error"] = str(error)
    return render(request, "transform_data/partials/formula_check.html", context)


# ---------- Transform with AI: provider, key, model ----------

AI_DIALOG = "transform_data/partials/ai_dialog.html"
AI_TEST_RESULT = "transform_data/partials/ai_test_result.html"
AI_WORK = "transform_data/partials/ai_work.html"
AI_MAX_REQUEST_CHARS = 2000


def _for_rules(request) -> bool:
    """The setup box is on a New rule page (place=rules), not in Transform's AI dialog: the
    same AI setup serves both, but there it has no Transform work area and the page reloads
    after Save / Forget key to show (or hide) the Ask box."""
    return (request.POST.get("place") or request.GET.get("place")) == "rules"


def _reload_page() -> HttpResponse:
    response = HttpResponse(status=204)
    response["HX-Refresh"] = "true"
    return response


def _ai_choice_context(request, store: TransformStore | None) -> dict:
    """The drop-down of the person's saved models (Phase 45): only while the saved setup is in
    use (a key typed in this session wins) and with 2 or more to choose from. A picked model
    that the host no longer has is dropped: the default is used, and a note says so."""
    if store is None or store.ai_settings is None or not store.ai_settings.saved:
        return {}
    choices = company.ai_choices(request)
    picked = company.picked_ai_choice(request)
    gone = bool(picked) and picked not in {choice["id"] for choice in choices}
    if gone:
        logger.info("AI model %s picked by %s is gone: the default is used", picked, request.user)
        request.session.pop(company.AI_CHOICE_KEY, None)
    return {"ai_choices": choices if len(choices) > 1 else [], "ai_choice_gone": gone}


def _ai_context(
    store: TransformStore | None, for_rules: bool = False, request=None, **extra
) -> dict:
    allowed = conf.get("AI_PROVIDERS")
    saved = store.ai_settings if store else None
    return {
        **(_ai_choice_context(request, store) if request is not None else {}),
        # the provider the form opens on: the saved one, if still allowed
        "start_provider": (
            saved.provider if saved and saved.provider in allowed else next(iter(allowed), "")
        ),
        "store_missing": store is None and not for_rules,  # Rules make the store on Test
        "for_rules": for_rules,
        "ai_settings": store.ai_settings if store else None,
        "providers": [(key, label) for key, label in PROVIDERS.items() if key in allowed],
        **(_ai_work_context(store) if store and store.ai_settings and not for_rules else {}),
        **extra,
    }


def _ai_off(request) -> HttpResponse | None:
    if conf.get("AI_PROVIDERS"):
        return None
    logger.info("Transform with AI asked for, but AI_PROVIDERS is empty")
    return render(request, AI_TEST_RESULT, {"error": "Transform with AI is switched off here."})


def _ai_view(view):
    """Every AI page: answers "switched off" when AI_PROVIDERS is empty."""

    @wraps(view)
    def checked(request, *args, **kwargs):
        return _ai_off(request) or view(request, *args, **kwargs)

    return checked


@require_GET
def ai_dialog(request):
    """Dialog body: the saved AI settings, or the form to set them (?change=1)."""
    if not request.headers.get("HX-Request"):
        return _home(request)
    off = _ai_off(request)
    if off:
        return off
    # a New rule, Ask or dashboard page may come before any upload: the saved setup still shows
    store = _store(request, create=_for_rules(request))
    change = bool(request.GET.get("change"))
    return render(
        request, AI_DIALOG, _ai_context(store, _for_rules(request), request, change=change)
    )


@require_POST
def ai_test(request):
    """Test connection: list the provider's models with this key, then show them to pick."""
    off = _ai_off(request)
    if off:
        return off
    for_rules = _for_rules(request)
    store = _store(request, create=for_rules)  # a New rule page may come before any upload
    provider = request.POST.get("provider", "")
    try:
        if store is None:
            raise AiFailed("Your data was cleared. Upload it again, then set up the AI.")
        if provider not in conf.get("AI_PROVIDERS"):
            raise AiFailed("Pick a provider from the list.")
        candidate = store.test_ai(
            provider,
            request.POST.get("base_url", ""),
            request.POST.get("api_key", ""),
            conf.get("AI_TIMEOUT"),
        )
    except AiFailed as error:  # logged in ai.providers (never the key)
        logger.info("AI connection test failed: %s", error)
        return render(request, AI_TEST_RESULT, {"error": str(error)})
    saved = store.ai_settings
    return render(
        request,
        AI_TEST_RESULT,
        {
            "models": candidate.models,
            "current": saved.model if saved else "",
            "current_dashboard": saved.dashboard_model if saved else "",
            "candidate": candidate.settings,
            "candidate_id": candidate.candidate_id,
            "for_rules": for_rules,
        },
    )


@require_POST
def ai_model(request):
    """Save the tested provider and key with the picked model."""
    off = _ai_off(request)
    if off:
        off["HX-Retarget"] = "#ai-model-error"
        return off
    store = _store(request)
    try:
        if store is None:
            raise AiFailed("Your data was cleared. Upload it again, then set up the AI.")
        store.choose_ai_model(
            request.POST.get("model", ""),
            tuple(conf.get("AI_PROVIDERS")),
            request.POST.get("candidate_id", ""),
            request.POST.get("dashboard_model", ""),
        )
    except AiFailed as error:
        logger.info("AI model not saved: %s", error)
        response = render(request, AI_TEST_RESULT, {"error": str(error)})
        response["HX-Retarget"] = "#ai-model-error"
        return response
    if _for_rules(request):
        logger.info("AI set up from a New rule page")
        return _reload_page()
    return render(request, AI_DIALOG, _ai_context(store, False, request, saved=True))


@require_POST
def ai_forget(request):
    """Forget the key, provider and model."""
    store = _store(request)
    if store is not None:
        store.forget_ai()
    if _for_rules(request):
        return _reload_page()
    return render(request, AI_DIALOG, _ai_context(store, False, request, forgotten=True))


@require_POST
@_ai_view
def ai_choose(request):
    """Use another of the person's saved models (the AI bar's drop-down, Phase 45) until log
    out. The host's default stays as it is; picking the default goes back to following it."""
    choice = request.POST.get("choice", "")
    choices = {item["id"]: item for item in company.ai_choices(request)}
    if choice not in choices:
        logger.info("AI model %r not picked by %s: not one of theirs", choice, request.user)
        request.session[company.AI_CHOICE_KEY] = choice  # shown as "gone" below, then dropped
    elif choices[choice]["default"]:
        request.session.pop(company.AI_CHOICE_KEY, None)
    else:
        request.session[company.AI_CHOICE_KEY] = choice
    store = _store(request, create=_for_rules(request))  # read again: the setup for the new pick
    return render(request, AI_DIALOG, _ai_context(store, _for_rules(request), request))


# ---------- Transform with AI: ask, review, accept ----------


def _ai_work_context(store: TransformStore, **extra) -> dict:
    """The work area under the settings: the chat, then the suggested steps to review (with
    a box to ask for changes), else the request box. The AI's last question gives buttons."""
    turns = store.ai_turns
    last = turns[-1] if turns else None
    columns: list[str] = []
    pin_groups = []
    for name, table in store.result.items():
        names = [str(column) for column in table.frame.columns]
        columns += [column for column in names if column not in columns]
        pin_groups.append((name, [(json.dumps([name, column]), column) for column in names]))
    options = store.ai_ask_options
    context = {
        "chat": turns,
        "chat_limit": conf.get("AI_CHAT_MESSAGES"),
        "choices": last.choices if last is not None and last.role == "assistant" else [],
        "text": "",
        "pinned": options.get("pinned", []),
        "samples": options.get("samples", True),
        "pin_groups": pin_groups,
        "mention_columns": columns,
        "sample_rows": conf.get("AI_SAMPLE_ROWS"),
        "timeout": conf.get("AI_TIMEOUT"),
    }
    proposal = store.ai_proposal
    if proposal is not None and not extra.get("ask"):  # (even with 0 steps left)
        return {**context, **_ai_review_context(store, proposal.proposal_id), **extra}
    return {**context, "ask": True, **extra}


def _ai_review_context(store: TransformStore, proposal_id: str, **extra) -> dict:
    proposal, before = store.ai_tables(proposal_id)
    rows = []
    for index, (item, tables) in enumerate(zip(proposal.steps, before, strict=True)):
        row = {"index": index, "item": item, "headline": headline(item)}
        if item.step is not None:
            spec = get_operation(item.step["operation"])
            params = item.step.get("params", {})
            inputs = item.step.get("inputs", {})
            row["uses"] = _ai_columns_used(spec, params)
            row["pickers"] = [
                {
                    "param": param.name,
                    "label": param.label,
                    "value": str(params.get(param.name) or ""),
                    "options": columns_of(tables, str(inputs.get(param.from_role) or "")),
                }
                for param in visible_params(spec.params, params)
                if param.kind is ParamKind.COLUMN
            ]
        rows.append(row)
    return {"proposal": proposal, "rows": rows, **extra}


def _ai_columns_used(spec, params: dict) -> list[str]:
    """The columns a step reads, for the review (e.g. Basic, DA, HRA)."""
    try:
        by_role = spec.required_columns(params)
    except (TransformError, ValueError, TypeError, KeyError, AttributeError) as error:
        logger.info("Could not list the columns of AI step %s: %s", spec.operation, error)
        return []
    used: list[str] = []
    for columns in by_role.values():
        used += [str(column) for column in columns if column and str(column) not in used]
    return used


def _ai_work(request, store: TransformStore | None, **extra) -> HttpResponse:
    if store is None:
        logger.info("AI work area asked for, but the data was cleared")
        context = {"ask": True, "error": "Your data was cleared. Upload it again."}
        return render(request, AI_WORK, context)
    if store.ai_settings is None:
        logger.info("AI work area asked for, but the AI is not set up")
        context = {"ask": True, "error": "Set up the AI first: close this and open it again."}
        return render(request, AI_WORK, context)
    try:
        context = _ai_work_context(store, **extra)
    except AiFailed as error:  # the suggestion went (another tab)
        context = _ai_work_context(store, ask=True, error=str(error))
    return render(request, AI_WORK, context)


def _ai_pins(store: TransformStore, values: list[str]) -> list[tuple[str, str]]:
    """The ticked (table, column) pairs that still exist."""
    pins = []
    for value in values:
        try:
            table_name, column = json.loads(value)
        except (ValueError, TypeError):
            continue
        held = store.table(str(table_name))
        if held is not None and str(column) in [str(c) for c in held.frame.columns]:
            pins.append((held.name, str(column)))
    return pins


def _ai_index(request) -> int:
    try:
        return int(request.POST.get("index", request.GET.get("index", "")))
    except ValueError:
        return -1


@require_POST
@_ai_view
def ai_ask(request):
    """Send the request (or a follow-up, or the answer to the AI's question) to the AI;
    show the suggested steps, or its question."""
    store = _store(request)
    if store is None:
        return _ai_work(request, None)
    text = request.POST.get("request", "").replace("\r\n", "\n").strip()
    samples = request.POST.get("samples") == "on"
    pins = _ai_pins(store, request.POST.getlist("pin"))
    pinned = request.POST.getlist("pin")
    kept = {"text": text, "samples": samples, "pinned": pinned}
    try:
        if not text:
            raise AiFailed("Type what you want, e.g. “total = quantity * price”.")
        if len(text) > AI_MAX_REQUEST_CHARS:
            raise AiFailed(f"Keep the request under {AI_MAX_REQUEST_CHARS:,} characters.")
        rows = conf.get("AI_SAMPLE_ROWS") if samples else 0
        store.ai_ask_options = {"pinned": pinned, "samples": samples}
        store.ask_ai(text, pins, rows, conf.get("AI_TIMEOUT"), conf.get("AI_CHAT_MESSAGES"))
    except AiFailed as error:  # logged where it happened (never the key)
        logger.info("AI request failed: %s", error)
        return _ai_work(request, store, **kept, error=str(error))
    return _ai_work(request, store)


@require_POST
@_ai_view
def ai_new_chat(request):
    """Forget the chat and the suggestion; the AI settings stay."""
    store = _store(request)
    if store is not None:
        store.new_ai_chat()
    return _ai_work(request, store)


@require_POST
@_ai_view
def ai_discard(request):
    """Drop the suggestion; the request box comes back with the same text."""
    store = _store(request)
    proposal = store.discard_ai() if store else None
    return _ai_work(request, store, ask=True, text=proposal.request if proposal else "")


@require_POST
@_ai_view
def ai_step_remove(request):
    store = _store(request)
    try:
        if store is not None:
            store.remove_ai_step(request.POST.get("proposal_id", ""), _ai_index(request))
    except AiFailed as error:
        logger.info("AI step not removed: %s", error)
        return _ai_work(request, store, error=str(error))
    return _ai_work(request, store)


@require_POST
@_ai_view
def ai_step_setting(request):
    """Change one column of a suggested step (the dropdown on the review)."""
    store = _store(request)
    try:
        if store is not None:
            store.change_ai_setting(
                request.POST.get("proposal_id", ""),
                _ai_index(request),
                request.POST.get("param", ""),
                request.POST.get("value", ""),
            )
    except AiFailed as error:
        logger.info("AI step not changed: %s", error)
        return _ai_work(request, store, error=str(error))
    return _ai_work(request, store)


def _ai_step_tables(store: TransformStore, proposal_id: str, index: int):
    """(the suggested step, the tables before it). Raises AiFailed."""
    proposal, before = store.ai_tables(proposal_id)
    if not 0 <= index < len(proposal.steps) or proposal.steps[index].step is None:
        raise AiFailed("That step can't be edited. Remove it.")
    return proposal.steps[index].step, before[index]


@require_http_methods(["GET", "POST"])
@_ai_view
def ai_step_form(request):
    """The usual step form, filled with a suggested step. GET = open, POST = redraw."""
    store = _store(request)
    data = request.POST if request.method == "POST" else request.GET
    proposal_id, index = data.get("proposal_id", ""), _ai_index(request)
    if store is None:
        return _ai_work(request, None)
    try:
        step, tables = _ai_step_tables(store, proposal_id, index)
    except AiFailed as error:
        logger.info("AI step form refused: %s", error)
        return _ai_work(request, store, error=str(error))
    form = build_form(
        step["operation"],
        tables,
        data=request.POST if request.method == "POST" else None,
        existing=step if request.method == "GET" else None,
    )
    return _ai_step_render(request, form, proposal_id, index)


def _ai_step_render(request, form, proposal_id: str, index: int, error: str = ""):
    form.editing = True
    for field in form.fields:
        field.id_prefix = "ai-"
    return render(
        request,
        "transform_data/partials/step_form.html",
        _form_context(form, error, _step_ui(proposal_id, index)),
    )


@require_POST
@_ai_view
def ai_step_save(request):
    """Put the edited step back in the suggestion (the real steps are not touched)."""
    store = _store(request)
    proposal_id, index = request.POST.get("proposal_id", ""), _ai_index(request)
    if store is None:
        return _ai_work(request, None)
    try:
        step, tables = _ai_step_tables(store, proposal_id, index)
    except AiFailed as error:
        logger.info("AI step not saved: %s", error)
        return _ai_work(request, store, error=str(error))
    operation = step["operation"]
    try:
        edited = read_step(operation, request.POST, tables)
        validate_step(edited, tables)
        store.replace_ai_step(proposal_id, index, edited)
    except TransformError as error:
        logger.info("AI step edit refused: %s", error)
        form = build_form(operation, tables, data=request.POST)
        return _ai_step_render(request, form, proposal_id, index, str(error))
    except AiFailed as error:
        logger.info("AI step not saved: %s", error)
        return _ai_work(request, store, error=str(error))
    return _ai_work(request, store)


@require_POST
@_ai_view
def ai_accept(request):
    """Add every suggested step (all or none), then show the page."""
    store = _store(request)
    if store is None:
        logger.info("AI steps not added: the data was cleared")
        messages.error(request, "Your data was cleared. Upload it again.")
        return _hx_home(request)
    try:
        outcomes = store.accept_ai(request.POST.get("proposal_id", ""))
    except (AiFailed, StepRefused) as error:
        logger.info("AI steps not added: %s", error)
        return _ai_work(request, store, error=str(error))
    first, last = outcomes[0].index + 1, outcomes[-1].index + 1
    numbers = f"step {first}" if first == last else f"steps {first}–{last}"
    notes = " ".join(f"Note: {outcome.message}" for outcome in outcomes if outcome.message)
    messages.success(request, f"Added {numbers} from the AI's suggestion. {notes}".strip())
    return _hx_home(request, outcomes[-1].output_name)


# ---------- downloads ----------


@require_GET
def download(request):
    store = _store(request)
    if store is None or not store.result:
        logger.info("Download refused: no tables")
        messages.error(request, "There is nothing to download yet. Upload a file first.")
        return _home(request)
    names = request.GET.getlist("tables")
    file_format = request.GET.get("format", "xlsx")
    try:
        if file_format == "json":
            payload = downloads.json_bytes(store, names)
            content_type, suffix = "application/json", "json"
        else:
            payload = downloads.excel_bytes(store, names, request.GET.getlist("sheets"))
            content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            suffix = "xlsx"
    except TransformExportError as error:
        logger.info("Download refused: %s", error)
        messages.error(request, str(error))
        return _home(request)
    file_name = (names[0] if len(names) == 1 else "transformed data").replace('"', "")
    response = HttpResponse(payload, content_type=content_type)
    response["Content-Disposition"] = content_disposition_header(True, f"{file_name}.{suffix}")
    logger.info("Download: %s table(s) as %s", len(names), suffix)
    return response


@require_GET
def reconcile_download(request):
    """The "Download reconciliation" workbook for one Reconcile step (?step=<number>)."""
    store = _store(request)
    if store is None:
        logger.info("Reconciliation download refused: no data")
        messages.error(request, "Your data was cleared. Upload it again.")
        return _home(request)
    step = request.GET.get("step", "")
    if not step.isdecimal():
        logger.info("Reconciliation download refused: bad step %r", step)
        messages.error(
            request, "That isn't a step number. Show the reconciled table and try again."
        )
        return _home(request)
    try:
        file_name, payload = downloads.reconcile_excel(store, int(step))
    except TransformExportError as error:
        logger.info("Reconciliation download refused: %s", error)
        messages.error(request, str(error))
        return _home(request)
    response = HttpResponse(
        payload, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    response["Content-Disposition"] = content_disposition_header(True, file_name.replace('"', ""))
    logger.info("Reconciliation download: %s", file_name)
    return response


# ---------- recipes ----------


@require_POST
def recipe_save(request):
    """Download the recipe as a .json file, or hand it to the host's RECIPE_SAVE hook."""
    store = _store(request)
    if store is None or not store.steps:
        logger.info("Recipe save refused: no steps")
        messages.error(request, "Add at least one step before saving a recipe.")
        return _home(request)
    name = request.POST.get("name", "").strip() or "recipe"
    recipe = downloads.recipe_dict(store, name)
    hook = conf.get("RECIPE_SAVE")
    if hook:
        try:
            message = import_string(hook)(request, recipe, name)
        except Exception as error:  # the host's own code: show its message, keep the page
            logger.exception("RECIPE_SAVE hook failed")
            messages.error(request, f"The recipe could not be saved ({error}).")
        else:
            messages.success(request, message or f"Saved recipe “{name}”.")
        return _home(request)
    response = HttpResponse(
        json.dumps(recipe, ensure_ascii=False, indent=2), content_type="application/json"
    )
    safe = "".join(ch for ch in name if ch.isalnum() or ch in " -_") or "recipe"
    response["Content-Disposition"] = content_disposition_header(True, f"{safe}.recipe.json")
    return response


@require_POST
def recipe_load(request):
    store = _store(request, create=company_data.provider() is not None)
    uploaded = request.FILES.get("recipe")
    if store is None or not store.uploads and company_data.provider() is None:
        logger.info("Recipe load refused: no tables")
        messages.error(request, "Upload your data files first, then load the recipe.")
        return _home(request)
    if uploaded is None:
        logger.info("Recipe load refused: no file")
        messages.error(request, "Choose a recipe file (.json).")
        return _home(request)
    if uploaded.size > conf.get("RECIPE_MAX_KB") * 1024:
        logger.info("Recipe load refused: %s bytes", uploaded.size)
        messages.error(request, f"A recipe file must be under {conf.get('RECIPE_MAX_KB')} KB.")
        return _home(request)
    try:
        text = uploaded.read().decode("utf-8-sig")
    except UnicodeDecodeError:
        logger.info("Recipe load refused: not UTF-8")
        messages.error(request, "This recipe file is not UTF-8 text.")
        return _home(request)
    return _apply_recipe(request, store, text)


def recipe_open(request):
    """Open a recipe the host stored (RECIPE_LOAD hook), e.g. /transform/recipe/open/?id=7.
    GET asks first (a link alone must never replace the user's steps); POST applies it."""
    hook = conf.get("RECIPE_LOAD")
    store = _store(request)
    if not hook:
        return HttpResponseBadRequest("Recipes are not stored by this site.")
    if request.method != "POST":
        return render(
            request,
            "transform_data/recipe_open.html",
            {
                "base_template": conf.get("BASE_TEMPLATE"),
                "recipe_id": request.GET.get("id", ""),
                "has_steps": bool(store and store.steps),
                "space": space_of(request),
            },
        )
    if store is None and company_data.provider() is not None:
        store = _store(request, create=True)
    if store is None or not store.uploads and company_data.provider() is None:
        logger.info("Recipe open refused: no tables")
        messages.error(request, "Upload your data files first, then open the recipe.")
        return _home(request)
    try:
        recipe = import_string(hook)(request, request.POST.get("id", ""))
    except Exception as error:  # the host's own code
        logger.exception("RECIPE_LOAD hook failed")
        messages.error(request, f"The recipe could not be opened ({error}).")
        return _home(request)
    return _apply_recipe(request, store, json.dumps(recipe))


@require_GET
def recipe_template(request):
    """A header-only CSV for a table the loaded recipe expects, to fill in and upload."""
    store = _store(request)
    name = request.GET.get("name", "")
    table = next(
        (t for t in (store.recipe_tables if store else []) if name_key(t.name) == name_key(name)),
        None,
    )
    if table is None or not table.columns:
        logger.info("Recipe template refused: no expected table %r", name)
        return HttpResponseBadRequest("This recipe doesn't expect a table with that name.")
    response = HttpResponse(downloads.header_csv(table.columns), content_type="text/csv")
    response["Content-Disposition"] = content_disposition_header(True, f"{table.name}.csv")
    return response


def _apply_recipe(request, store: TransformStore, text: str):
    try:
        pipeline = downloads.read_recipe(text)
    except PipelineStorageError as error:
        logger.info("Recipe refused: %s", error)
        messages.error(request, str(error))
        return _home(request)
    gone = _load_company_tables(request, store, pipeline)
    for warning in gone:
        messages.warning(request, warning)
    if not store.uploads and not gone:  # a gone dataset: the page offers to pick another
        logger.info("Recipe refused: no tables")
        messages.error(request, "Upload your data files first, then load the recipe.")
        return _home(request)
    missing = downloads.missing_tables(store, pipeline)
    try:
        store.load_steps(pipeline.steps)
    except TransformError as error:
        logger.info("Recipe could not run: %s", error)
        messages.error(request, f"This recipe can't be used: {error}")
        store.clear_steps()
        return _home(request)
    store.recipe_tables = list(pipeline.tables)  # after load_steps: shown until all are here
    store.rules = downloads.recipe_rules(text)  # the recipe's errors & flags replace these
    store.column_notes = downloads.recipe_column_notes(text)  # and its column descriptions
    store.relationships = downloads.recipe_relationships(text)  # and its relationships
    _fill_company_notes(request, store)
    if missing:
        count = len(missing)
        messages.warning(
            request,
            f"This recipe expects {count} more table{'s' if count > 1 else ''}: "
            + ", ".join(missing)
            + ". See “This recipe needs” below for their columns, then add them with the "
            "same names so every step can run.",
        )
    failed = store.failed
    if failed is not None:
        messages.error(
            request, f"Recipe loaded, but step {failed.index + 1} stopped: {failed.message}"
        )
    else:
        rule_count = f", {len(store.rules)} rule(s)" if store.rules else ""
        messages.success(
            request,
            f"Recipe “{pipeline.display_name()}” applied: {len(store.steps)} step(s){rule_count}.",
        )
    last = store.outcomes[-1].output_name if store.outcomes else ""
    return _home(request, last)


# ---------- a host app opened this page (host.py) ----------


@require_POST
def host_return(request):
    """Hand the picked table(s) and the recipe to the host's hook, then go where it says."""
    store = _store(request)
    host = store.host if store else None
    hook = (host.return_hook if host else "") or conf.get("RETURN_HOOK")
    if host is None or not hook:
        logger.info("Host return refused: no host link (or no RETURN_HOOK)")
        messages.error(request, "This page was not opened from another app (or it timed out).")
        return _home(request)
    names = [name for name in dict.fromkeys(request.POST.getlist("output")) if name]
    if not host.several:
        names = names[:1]
    picked = [store.table(name) for name in names]
    if not picked or any(table is None for table in picked):
        logger.info("Host return refused: tables %r", names)
        messages.error(
            request,
            "Tick at least one table to send." if host.several else "Pick the table to use.",
        )
        return _home(request)
    first = picked[0].name
    failed = store.failed
    if failed is not None:
        logger.info("Host return refused: step %s fails", failed.index + 1)
        messages.error(
            request,
            f"Step {failed.index + 1} stops ({failed.message}). Fix or undo it first.",
        )
        return _home(request, first)
    recipe = downloads.recipe_dict(
        store, host.recipe_name, outputs=[t.name for t in picked], keep_secrets=True
    )  # the host decides what it keeps
    sent = {t.name: t.frame.copy() for t in picked} if host.several else picked[0].frame.copy()
    try:
        url = import_string(hook)(request, recipe, sent, dict(host.context))
    except HostRefused as error:
        logger.info("Host refused the table: %s", error)
        messages.error(request, str(error))
        return _home(request, first)
    except Exception as error:  # the host's own code
        logger.exception("Host return hook failed")
        messages.error(request, f"The table could not be sent to {host.name} ({error}).")
        return _home(request, first)
    registry.clear(request)  # done: the host has the table(s) and the recipe
    _forget_run(request)
    return redirect(url)


def _forget_run(request) -> None:
    """A link with no space no longer opens this run (another tab's newer run stays)."""
    if request.session.get(SPACE_KEY) == space_of(request):
        request.session.pop(SPACE_KEY, None)


@require_POST
def host_cancel(request):
    """Leave without sending anything back; the run's tables are cleared. A second Cancel (or
    one from an old tab) finds the user's own work instead, and leaves it alone."""
    store = _store(request)
    url = store.host.cancel_url if store and store.host else reverse("transform_data:home")
    if store is not None and store.host is not None:
        registry.clear(request)
    _forget_run(request)
    return redirect(url)
