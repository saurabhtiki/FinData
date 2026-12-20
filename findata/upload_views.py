"""Upload screens: choose file → map columns → preview → confirm; problems; history; undo."""

import calendar
import io
import json
import logging
from datetime import date, timedelta
from pathlib import Path

from django.contrib import messages
from django.http import Http404, HttpResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from django_datatable.datatable import (
    CHOICE,
    DATE,
    NUMBER,
    Column,
    DataTable,
    RowsTable,
    table_response,
)
from openpyxl import Workbook

from findata.core import conf as core_conf
from findata.core.databases import KINDS
from findata.transform.screens import odd_block, sheet_blocks

from . import access, api_source, browse, conf, db_source, mapping, periods, tasks
from . import company as companies
from . import upload as uploads
from .browse_views import FILTER_TYPES, YES_NO, page_context
from .models import ROW_ID, Dataset, DatasetColumn, DbConnection, Recipe, Upload
from .rules.engine import change_summary
from .schema_builder import AS_OF
from .views import _own_dataset, _page, company_required

logger = logging.getLogger(__name__)

ODD_CHOICES = ("blank", "zero")  # the third choice, "reject", is today's rule: nothing saved
# Dataset.remembered_rows key for any CSV (its name changes every month: april.csv, may.csv)
CSV_KEY = "(csv)"
# What the odd-values screen offers (Transform Data's look, FinData's choices)
ODD_SCREEN_CHOICES = (
    ("blank", "Make them blank", "Save these cells as empty"),
    ("zero", "Make them 0", "Save these cells as 0"),
    (
        "reject",
        "Leave as they are (rows refused)",
        "Do not change them: each row with such a cell is listed as a problem and nothing is saved",
    ),
)
FILE_TYPES = (".csv", ".xlsx", ".xlsm", ".json", ".jsonl")
SQLITE_TYPES = (".db", ".sqlite", ".sqlite3")
COLUMN_TYPES = {
    DatasetColumn.INTEGER: NUMBER,
    DatasetColumn.DECIMAL: NUMBER,
    DatasetColumn.DATE: DATE,
}
# Preview buttons: (status, label, tooltip). "all" shows every row.
PREVIEW_VIEWS = [
    ("all", "All", "Every row: the file's rows, and saved rows the upload removes or keeps"),
    ("new", "New", "Rows in the file that aren't saved yet"),
    ("changed", "Changed", "Saved rows whose values change. Changed cells show old → new"),
    ("deleted", "Deleted", "Saved rows that aren't in the file: this upload deletes them"),
    ("unchanged", "Unchanged", "Rows in the file that match the saved rows exactly"),
    (
        "kept",
        "Not in file (kept)",
        "Saved rows that aren't in the file. Add / update keeps them as saved",
    ),
]
PREVIEW_STATUS_LABELS = {
    "new": "New",
    "changed": "Changed",
    "deleted": "Deleted",
    "unchanged": "Unchanged",
    "kept": "Not in file",
}
PREVIEW_STATUS_TIPS = {
    "new": "Not saved yet: Confirm adds this row",
    "changed": "Saved before: Confirm changes the yellow cells",
    "deleted": "Not in the file: Confirm deletes this saved row",
    "unchanged": "Same as the saved row: nothing changes",
    "kept": "Not in the file: it stays as saved",
}


def _user(request) -> str:
    user = getattr(request, "user", None)
    return user.get_username() if user is not None and user.is_authenticated else ""


def _own_upload(request, upload_id: int) -> Upload:
    return get_object_or_404(
        Upload.objects.select_related("dataset"),
        pk=upload_id,
        dataset__company_key=request.findata_company.key,
    )


def _editing_url(upload: Upload) -> str:
    """The Data screen in editing mode, where screen edits are made."""
    return reverse("findata:data", args=[upload.dataset_id]) + "?edit=1"


def dates_text(upload: Upload) -> str:
    """The As-of dates an upload touched: "31-03-2026", or "3 dates: 31-01-2026 – 31-03-2026"."""
    days = [date.fromisoformat(item["date"]) for item in upload.dates]
    if not days:
        return ""
    if len(days) == 1:
        return f"{days[0]:%d-%m-%Y}"
    return f"{len(days)} dates: {days[0]:%d-%m-%Y} – {days[-1]:%d-%m-%Y}"


# ---------- 1. choose the file ----------


@require_http_methods(["GET", "POST"])
@company_required(upload=True)
def start(request, pk: int):
    dataset = _own_dataset(request, pk)
    context = _start_context(request, dataset)
    if request.method == "GET":
        return _page(request, "findata/upload_start.html", context)
    upload_file = request.FILES.get("file")
    max_mb = core_conf.get("MAX_FILE_MB")
    error = ""
    suffix = Path(upload_file.name).suffix.lower() if upload_file is not None else ""
    if upload_file is None:
        error = "Choose a file first."
    elif suffix not in FILE_TYPES + SQLITE_TYPES:
        error = (
            f"{upload_file.name}: only CSV, Excel (.xlsx), JSON and SQLite (.db) files "
            "can be uploaded."
        )
    elif upload_file.size > max_mb * 1024 * 1024:
        error = f"{upload_file.name} is larger than the {max_mb} MB limit."
    as_of = None
    if not error and dataset.is_snapshot:
        try:
            as_of = uploads.picked_date(request.POST.get("as_of"))
        except uploads.UploadProblems as problem:
            error = problem.problems[0]["text"]
    if error:
        logger.warning("Upload into %s refused: %s", dataset.name, error)
        context = {
            **context,
            "error": error,
            "tab": "database" if suffix in SQLITE_TYPES else "file",
            "as_of": request.POST.get("as_of", context.get("as_of", "")),
        }
        return _page(request, "findata/upload_start.html", context, status=400)
    uploads.sweep_stale()
    is_sqlite = suffix in SQLITE_TYPES
    upload = Upload.objects.create(
        dataset=dataset,
        user=_user(request),
        file_name=upload_file.name[:255],
        source_kind=Upload.SQLITE if is_sqlite else Upload.FILE,
        as_of_date=as_of,
    )
    uploads.save_file(upload, upload_file.chunks())
    logger.info("Upload %s: %s into %s", upload.id, upload.file_name, dataset.name)
    if is_sqlite:
        return redirect("findata:upload_sqlite", upload.id)
    return redirect(
        "findata:upload_rows" if uploads.has_row_step(upload) else "findata:upload_map", upload.id
    )


# ---------- 1b. check the rows (CSV / Excel) ----------


@require_http_methods(["GET", "POST"])
@company_required(upload=True)
def check_rows(request, upload_id: int):
    """Show the first rows; ask which row has the headers and how many bottom rows to skip."""
    upload = _own_upload(request, upload_id)
    if upload.status not in (Upload.MAPPING, Upload.PREVIEW) or not uploads.has_row_step(upload):
        return redirect("findata:upload_map", upload.id)
    errors: list[str] = []
    try:
        previews = uploads.row_preview(upload)
    except uploads.UploadProblems as error:
        return _failed(upload, error.problems)
    is_csv = upload.file_name.lower().endswith(".csv")
    # CSV answers are stored under the file name, Excel ones under the sheet name
    shown = [
        {
            "index": index,
            "preview": item,
            "key": upload.file_name if is_csv else item.name,
        }
        for index, item in enumerate(previews)
    ]
    dataset = upload.dataset
    for entry in shown:
        key = entry["key"]
        # This upload's answer, else last upload's pick for this sheet, else the guess
        remembered = dataset.remembered_rows.get(CSV_KEY if is_csv else key) or [None, 0]
        entry["header"] = (
            upload.header_rows.get(key) or remembered[0] or entry["preview"].suggested_header or 1
        )
        entry["bottom"] = upload.skip_bottoms.get(key, remembered[1] or 0)
    if request.method == "POST":
        header_rows, skip_bottoms = {}, {}
        for entry in shown:
            index, label = entry["index"], entry["preview"].name
            try:
                header = int(request.POST.get(f"header_{index}", ""))
                bottom = int(request.POST.get(f"bottom_{index}", "") or 0)
            except ValueError:
                errors.append(f"{label}: type whole numbers for the header row and bottom rows.")
                continue
            entry["header"], entry["bottom"] = header, bottom
            if header < 1:
                errors.append(f"{label}: the header row must be 1 or more.")
            elif bottom < 0:
                errors.append(f"{label}: bottom rows to skip can't be negative.")
            else:
                header_rows[entry["key"]], skip_bottoms[entry["key"]] = header, bottom
        if not errors:
            upload.header_rows, upload.skip_bottoms = header_rows, skip_bottoms
            try:
                with uploads.opened(upload):  # findata.core checks the numbers against the file
                    pass
            except uploads.UploadProblems as error:
                errors = [item["text"] for item in error.problems]
            else:
                if upload.status == Upload.PREVIEW:
                    uploads.reopen(upload)
                upload.mapping, upload.sheet = {}, ""  # the columns may have changed
                upload.odd_choices = {}
                upload.save(
                    update_fields=["header_rows", "skip_bottoms", "mapping", "sheet", "odd_choices"]
                )
                dataset.remembered_rows = {
                    **dataset.remembered_rows,
                    **{
                        CSV_KEY if is_csv else key: [header_rows[key], skip_bottoms[key]]
                        for key in header_rows
                    },
                }
                dataset.save(update_fields=["remembered_rows"])
                return redirect("findata:upload_map", upload.id)
        logger.warning("Upload %s rows refused: %s", upload.id, errors)
    blocks = sheet_blocks(
        [
            (upload.file_name, "" if is_csv else entry["preview"].name, entry["preview"])
            for entry in shown
        ],
        picks={str(entry["index"]): (entry["header"], entry["bottom"]) for entry in shown},
    )
    for entry, block in zip(shown, blocks, strict=True):
        entry["block"] = block
    context = {
        "company": request.findata_company,
        "dataset": dataset,
        "upload": upload,
        "shown": shown,
        "errors": errors,
    }
    return _page(request, "findata/upload_rows.html", context, status=400 if errors else 200)


def _start_context(request, dataset: Dataset) -> dict:
    """The File, Database and API tabs. "Pull again" / "Fetch again" open Database / API with
    the last read filled in (never a password or the API's headers)."""
    remembered = dataset.remembered_source or {}
    saved = DbConnection.objects.filter(company_key=request.findata_company.key)
    servers_on = db_source.servers_allowed()
    api_on = api_source.allowed()
    tab = request.GET.get("tab", "file")
    return {
        "company": request.findata_company,
        "dataset": dataset,
        "tab": tab if tab in ("file", "database") or (tab == "api" and api_on) else "file",
        "api_on": api_on,
        "api": remembered if remembered.get("kind") == Upload.API else {"method": "GET"},
        "servers_on": servers_on,
        "connections": list(saved) if servers_on else [],
        "can_edit": companies.can_create_connections(request),  # the connection links
        "kinds": KINDS,
        "again": request.GET.get("again") == "1",
        "remembered": remembered if remembered.get("kind") == Upload.SERVER else {},
        "limits": db_source.limits(),
        "recipe": Recipe.objects.filter(dataset=dataset).first(),
        **_as_of_context(request, dataset),
    }


def _as_of_context(request, dataset: Dataset) -> dict:
    """The As-of date box of a periodic report: the suggested date, e.g. 31-03-2026 (missing)."""
    if not dataset.is_snapshot:
        return {}
    loaded = [day for day, _ in uploads.loaded_dates(dataset)]
    suggested, missing = periods.suggested_date(dataset.schedule, loaded, timezone.localdate())
    remembered = dataset.remembered_mapping or {}
    date_column = next((header for header, name in remembered.items() if name == AS_OF), "")
    as_of = request.GET.get("as_of") or ("" if date_column else suggested.isoformat())
    return {
        "as_of": as_of,
        "as_of_missing": missing and as_of == suggested.isoformat(),
        "date_column": date_column,
        "today": timezone.localdate().isoformat(),
    }


# ---------- 2. map the columns ----------


@require_http_methods(["GET", "POST"])
@company_required(upload=True)
def map_columns(request, upload_id: int):
    upload = _own_upload(request, upload_id)
    if upload.status == Upload.PREVIEW:  # "← Change mapping" from the preview
        uploads.reopen(upload)
    if upload.status != Upload.MAPPING:
        return redirect("findata:history", upload.dataset_id)
    if upload.source_kind == Upload.SQLITE and not upload.select_sql:
        return redirect("findata:upload_sqlite", upload.id)
    dataset = upload.dataset
    source = request.POST if request.method == "POST" else request.GET
    mode = source.get("mode", upload.mode)
    if dataset.is_snapshot:
        mode = Upload.DATES
    elif mode not in (Upload.ADD_UPDATE, Upload.FULL_REFRESH):
        mode = Upload.ADD_UPDATE
    problems: list[str] = []
    odd_found: list[dict] = []
    try:
        with uploads.opened(upload) as sheets:  # the file is read once per request
            sheet = uploads.pick_sheet(sheets, source.get("sheet", upload.sheet))
            if request.method == "POST":
                chosen = {
                    header: request.POST.get(f"map_{index}", "")
                    for index, header in enumerate(sheet.headers)
                }
                problems = mapping.problems(dataset, chosen)
                if dataset.is_snapshot:
                    kept = upload.as_of_date.isoformat() if upload.as_of_date else ""
                    problems += _take_as_of(upload, chosen, request.POST.get("as_of", kept))
                if problems:
                    logger.warning("Upload %s mapping refused: %s", upload.id, problems)
                else:
                    # Odd cells (N/A, -, nil in a number or date column): ask once what to do
                    odd = uploads.odd_values(sheet, uploads.plan_for(dataset, chosen), chosen)
                    answers = {
                        item["name"]: request.POST.get(f"odd_{item['name']}") for item in odd
                    }
                    if odd and None in answers.values():
                        odd_found = (
                            odd  # shown on this page; the next "Next: preview" has the answers
                        )
                        logger.info(
                            "Upload %s: odd values in %s, asking what to do",
                            upload.id,
                            [item["name"] for item in odd],
                        )
                    else:
                        upload.odd_choices = {
                            name: answer
                            for name, answer in answers.items()
                            if answer in ODD_CHOICES
                        }
                        remembered = {
                            name: answer
                            for name, answer in answers.items()
                            if answer in (*ODD_CHOICES, "reject")
                        }
                        if remembered:  # pre-selected next time
                            dataset.remembered_odd = {**dataset.remembered_odd, **remembered}
                            dataset.save(update_fields=["remembered_odd"])
                        mapping.remember(dataset, chosen)
                        upload.sheet, upload.mode, upload.mapping = sheet.label, mode, chosen
                        uploads.stage(upload, sheet, chosen, mode)
                        return redirect("findata:upload_preview", upload.id)
            else:
                same_sheet = upload.mapping and sheet.label == upload.sheet
                chosen = upload.mapping if same_sheet else mapping.guess(dataset, sheet.headers)
    except uploads.UploadProblems as error:
        if request.method == "POST":
            upload.save(update_fields=["sheet", "mode", "mapping", "as_of_date"])
        return _failed(upload, error.problems)
    types = {column.name: column.type_label for column in dataset.columns.all()}
    rows = [
        {
            "index": index,
            "header": header,
            "samples": ", ".join(sheet.samples.get(header, [])),
            "chosen": chosen.get(header, ""),
        }
        for index, header in enumerate(sheet.headers)
    ]
    context = {
        "company": request.findata_company,
        "dataset": dataset,
        "upload": upload,
        "sheets": sheets,
        "skipped_sheets": getattr(sheets, "skipped", []),
        "sheet": sheet,
        "mode": mode,
        "modes": [
            (value, label, Upload.MODE_HELP[value])
            for value, label in Upload.MODE_CHOICES
            if value in (Upload.ADD_UPDATE, Upload.FULL_REFRESH)
        ],
        "dates_help": Upload.MODE_HELP[Upload.DATES],
        "rows": rows,
        "problems": problems,
        "odd": [
            {
                **item,
                "block": odd_block(
                    f"odd_{item['name']}",
                    item["label"],
                    item["kind"],
                    item["values"],
                    ODD_SCREEN_CHOICES,
                    picked=upload.odd_choices.get(item["name"])
                    or dataset.remembered_odd.get(item["name"], "reject"),
                ),
            }
            for item in odd_found
        ],
        "columns_json": [
            {"name": name, "label": label, "required": required, "type": types.get(name, "Date")}
            for name, label, required in mapping.targets(dataset)
        ],
        "as_of_name": AS_OF,
        "as_of": request.POST.get("as_of")
        if request.method == "POST"
        else (upload.as_of_date.isoformat() if upload.as_of_date else ""),
        "today": timezone.localdate().isoformat(),
        "chosen_json": [row["chosen"] for row in rows],
        "headers_json": sheet.headers,
    }
    return _page(request, "findata/upload_map.html", context, status=400 if problems else 200)


def _take_as_of(upload: Upload, chosen: dict[str, str], typed: str | None) -> list[str]:
    """A periodic report's As-of date: from a file column, or the date picked for the file.
    Sets upload.as_of_date; returns what stops it."""
    if AS_OF in chosen.values():
        upload.as_of_date = None  # each row has its own date
        return []
    try:
        upload.as_of_date = uploads.picked_date(typed)
    except uploads.UploadProblems as problem:
        return [problem.problems[0]["text"]]
    if upload.as_of_date is None:
        return ["Pick the As-of date for the whole file, or the file column that has it."]
    return []


def _failed(upload: Upload, found: list[dict]):
    logger.warning(
        "Upload %s refused with %s problem(s), first: %s", upload.id, len(found), found[0]["text"]
    )
    upload.problems = found
    upload.save(update_fields=["problems"])
    return redirect("findata:upload_problems", upload.id)


def _straight_to_preview(upload: Upload):
    """Pull / fetch again: the remembered mapping and the last mode, then the preview. Anything
    unclear (a new column, a problem) stops on the mapping or problems page instead."""
    dataset = upload.dataset
    previous = uploads.latest_done(dataset)
    if dataset.is_snapshot:
        mode = Upload.DATES
    elif previous and previous.mode in (Upload.ADD_UPDATE, Upload.FULL_REFRESH):
        mode = previous.mode
    else:
        mode = Upload.ADD_UPDATE
    try:
        with uploads.opened(upload) as sheets:
            # The list / sheet picked last time (an API reply can have several)
            wanted = previous.sheet if previous else ""
            sheet = next((item for item in sheets if item.label == wanted), None)
            if sheet is None and len(sheets) > 1:
                upload.mode = mode
                upload.save(update_fields=["mode"])
                return redirect("findata:upload_map", upload.id)
            sheet = sheet or sheets[0]
            chosen = mapping.guess(dataset, sheet.headers)
            new_column = any(h not in dataset.remembered_mapping for h in sheet.headers)
            from_column = AS_OF in chosen.values()
            # A periodic report needs exactly one source for its date: a typed date and a
            # date column both (or neither) → the mapping page, where the user picks.
            unclear_date = dataset.is_snapshot and bool(upload.as_of_date) == from_column
            if new_column or unclear_date or mapping.problems(dataset, chosen):
                upload.mode = mode
                upload.save(update_fields=["mode"])
                return redirect("findata:upload_map", upload.id)
            upload.sheet, upload.mode, upload.mapping = sheet.label, mode, chosen
            uploads.stage(upload, sheet, chosen, mode)
    except uploads.UploadProblems as error:
        upload.save(update_fields=["sheet", "mode", "mapping"])
        return _failed(upload, error.problems)
    return redirect("findata:upload_preview", upload.id)


def _problems_page(request, upload: Upload, problems: list[dict]):
    table = RowsTable(
        request,
        problems,
        [
            Column("row", "Result row" if upload.from_database else "Row", type=NUMBER),
            Column("key", "Key"),
            Column("text", "Problem"),
        ],
        table_id="findata-problems",
        base_url=request.path,
        default_sort=(),
        search_fields=("text", "key"),
        search_placeholder="Find a problem",
        noun="problems",
    )
    context = {
        "base_template": conf.get("BASE_TEMPLATE"),
        "company": request.findata_company,
        "dataset": upload.dataset,
        "upload": upload,
        "table": table,
        "count": len(problems),
        "limit_hit": len(problems) >= uploads.MAX_PROBLEMS,
    }
    return table_response(
        request,
        table,
        "findata/upload_problems.html",
        "findata/partials/problems_table.html",
        context,
    )


@require_GET
@company_required(upload=True)
def problems(request, upload_id: int):
    upload = _own_upload(request, upload_id)
    if not upload.problems:
        return redirect("findata:upload_map", upload.id)
    return _problems_page(request, upload, upload.problems)


@require_GET
@company_required(upload=True)
def problems_file(request, upload_id: int):
    upload = _own_upload(request, upload_id)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Problems"
    sheet.append(["Result row" if upload.from_database else "Row", "Key", "Problem"])
    for item in upload.problems:
        sheet.append([item["row"], item.get("key", ""), item["text"]])
    sheet.column_dimensions["B"].width = 20
    sheet.column_dimensions["C"].width = 100
    buffer = io.BytesIO()
    workbook.save(buffer)
    response = HttpResponse(
        buffer.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = f'attachment; filename="upload_{upload.id}_problems.xlsx"'
    return response


# ---------- 3. preview, confirm, cancel ----------


@require_GET
@company_required(upload=True)
def preview(request, upload_id: int):
    """Every row of the upload with its status (preview table), filtered by one button:
    All · New · Changed · Deleted (or Not in file) · Unchanged. Changed cells show old → new."""
    upload = _own_upload(request, upload_id)
    if upload.status != Upload.PREVIEW:
        return redirect("findata:history", upload.dataset_id)
    dataset = upload.dataset
    # Another upload was confirmed, the definition changed, or the preview was made before
    # preview tables existed: its rows would be wrong, so it is made again from the mapping.
    reason = uploads.stale_reason(upload) or (
        "" if uploads.has_preview_table(upload) else "This preview is from an older version."
    )
    if reason:
        logger.warning(
            "Upload %s: preview out of date (%s), back to the mapping", upload.id, reason
        )
        uploads.reopen(upload)
        if upload.is_screen:
            messages.warning(request, f"{reason} Your edits are kept: press “Review & save” again.")
            return redirect(_editing_url(upload))
        messages.warning(request, f"{reason} Press “Next: preview” to make the preview again.")
        return redirect("findata:upload_map", upload.id)
    summary = uploads.preview_summary(upload)
    counts = summary.counts
    replaces = uploads.replaces(upload.mode)
    views = [
        (key, label, tip)
        for key, label, tip in PREVIEW_VIEWS
        if key != (uploads.KEPT if replaces else uploads.DELETED)
    ]
    params = request.GET.copy()
    view = params.get("view", "")
    if view not in {key for key, _, _ in views}:
        view = next(
            (key for key in (uploads.CHANGED, uploads.NEW, uploads.DELETED) if counts[key]), "all"
        )
        params["view"] = view
    only_changed = params.get("only_changed") == "1"
    columns = dataset.data_columns()
    shown = [
        column
        for column in browse.with_row_id(dataset, columns)
        if not only_changed
        or column.is_key
        or column.name in summary.changed_columns
        or column.name == ROW_ID  # tells the user which saved row it is
    ]
    model = browse.preview_model(upload)
    queryset = model.objects.all() if view == "all" else model.objects.filter(_status=view)
    table_columns = [
        Column(
            "_status",
            "Status",
            type=CHOICE,
            choices=PREVIEW_STATUS_LABELS,
            sortable=False,
            filterable=False,
        )
    ]
    if dataset.is_snapshot:
        table_columns.append(Column(AS_OF, "As-of date", type=DATE))
    table_columns += [
        Column(
            browse.attr(column),
            column.label,
            type=FILTER_TYPES[column.data_type],
            choices=YES_NO if column.data_type == DatasetColumn.BOOLEAN else None,
            csv_value=_preview_csv_value(column),
        )
        for column in shown
    ]
    table = DataTable(
        params,
        queryset,
        table_columns,
        table_id="findata-preview",
        default_sort=("_line",),
        search_fields=[
            browse.attr(column) for column in columns if column.data_type == DatasetColumn.TEXT
        ],
        search_placeholder="Find a row",
        base_url=request.path,
        keep=("view", "only_changed"),
        noun="rows",
        default_per_page=50,
        striped=False,
        column_toggle=True,
    )
    dates_table = _dates_table(request, upload)
    if dates_table and table.wants_csv and request.GET.get("part") == "dates":
        return dates_table.csv_response(filename=f"{dataset.table_name}_dates_{upload.id}.csv")
    if table.wants_csv:
        logger.info("%s downloaded the preview of upload %s", _user(request), upload.id)
        return table.csv_response(filename=f"{dataset.table_name}_preview_{upload.id}.csv")
    filled = set(upload.mapping.values()) | {ROW_ID}  # Row ID never comes from the file
    for row in table.page:
        _decorate_preview_row(row, shown, filled)
    view_links = [
        {
            "key": key,
            "label": label,
            "tip": tip,
            "count": sum(counts.values()) if key == "all" else counts[key],
            "active": key == view,
            "url": table.url(drop={"view", "page"}, add=[("view", key)]),
        }
        for key, label, tip in views
    ]
    context = {
        "base_template": conf.get("BASE_TEMPLATE"),
        "company": request.findata_company,
        "dataset": dataset,
        "upload": upload,
        "table": table,
        "view_links": view_links,
        "only_changed": only_changed,
        "only_changed_url": table.url(
            drop={"only_changed", "page"}, add=[] if only_changed else [("only_changed", "1")]
        ),
        "any_unfilled": any(column.name not in filled for column in shown if not column.is_key),
        "mode_label": upload.get_mode_display(),
        "mode_help": Upload.MODE_HELP[upload.mode],
        "dates": [{**item, "day": date.fromisoformat(item["date"])} for item in upload.dates],
        "dates_table": dates_table,
    }
    return table_response(
        request,
        table,
        "findata/upload_preview.html",
        "findata/partials/preview_table.html",
        context,
    )


def _dates_table(request, upload: Upload) -> RowsTable | None:
    """The "per date" summary of a periodic upload with several As-of dates: a small fixed
    table (no sort or filters: its clicks would clash with the rows table), with its own CSV."""
    if len(upload.dates) < 2:
        return None
    rows = [
        {
            **item,
            "day": date.fromisoformat(item["date"]),
            "note": "" if item["existing"] else "new date",
        }
        for item in upload.dates
    ]
    fixed = {"sortable": False, "filterable": False}
    columns = [
        Column("day", "As-of date", type=DATE, **fixed),
        Column("note", "", **fixed),
        Column("added", "New", type=NUMBER, **fixed),
        Column("changed", "Changed", type=NUMBER, **fixed),
        Column("deleted", "Removed", type=NUMBER, **fixed),
        Column("existing", "Saved before", type=NUMBER, **fixed),
    ]
    return RowsTable(
        QueryDict(),
        rows,
        columns,
        table_id="findata-dates",
        base_url=request.path,
        default_sort=(),
        noun="dates",
        page_sizes=(1000,),
        csv_params=(("part", "dates"),),
        push_url=False,
        density_switch=False,
        border_toggle=False,
        sticky_header=False,
    )


def _preview_csv_value(column: DatasetColumn):
    """CSV cell of a preview row: "Delhi → Mumbai" when the cell changes, else its value."""
    name = browse.attr(column)

    def value(row):
        new = getattr(row, name)
        if column.name not in row._changed:
            return new
        old = browse.shown(column, (row._old or {}).get(column.name))
        return f"{old} → {uploads.display(new)}"

    return value


def _decorate_preview_row(row, shown: list[DatasetColumn], filled: set[str]) -> None:
    """The row's cells for the template: text, and for a changed cell its old value. A column
    the file doesn't fill is marked (its saved value stays)."""
    row.status = row._status  # templates can't read names that start with _
    row.as_of = getattr(row, AS_OF, None)
    row.status_label = PREVIEW_STATUS_LABELS[row._status]
    row.status_tip = PREVIEW_STATUS_TIPS[row._status]
    cells = []
    for column in shown:
        value = getattr(row, browse.attr(column))
        cell = {
            "name": browse.attr(column),
            "text": "" if value is None or value == "" else uploads.display(value),
            "right": column.data_type in (DatasetColumn.INTEGER, DatasetColumn.DECIMAL),
            "kind": "",
            "old": "",
            "tip": "",
        }
        if column.name in row._changed:
            old = browse.shown(column, (row._old or {}).get(column.name))
            new = uploads.display(value)
            cell.update(kind="changed", old=old, text=new, tip=f"was {old}, now {new}")
        elif column.name not in filled and row._status in (uploads.CHANGED, uploads.UNCHANGED):
            cell.update(kind="unfilled", tip="Not in this file: the saved value stays")
        cells.append(cell)
    row.cells = cells


@require_POST
@company_required(upload=True)
def confirm(request, upload_id: int):
    upload = _own_upload(request, upload_id)
    started = timezone.now()
    try:
        uploads.confirm(upload, _user(request), request.POST.get("delete_ok") == "yes")
    except uploads.UploadProblems as error:
        for item in error.problems:
            messages.error(request, item["text"])
        if upload.status == Upload.PREVIEW:
            return redirect("findata:upload_preview", upload.id)
        if upload.status == Upload.MAPPING:  # the preview was out of date
            return redirect("findata:upload_map", upload.id)
        if upload.status == Upload.DRAFT:  # screen edits: the preview was out of date
            return redirect(_editing_url(upload))
        return redirect("findata:history", upload.dataset_id)
    when = f" ({dates_text(upload)})" if upload.dates else ""
    messages.success(
        request,
        f"Saved into {upload.dataset.name}{when}: {upload.added:,} new · "
        f"{upload.changed:,} changed · {upload.deleted:,} deleted.",
    )
    _rules_message(request, upload, started)
    return redirect("findata:history", upload.dataset_id)


def _rules_message(request, upload: Upload, started) -> None:
    """After a save: what the rules that re-ran by themselves found."""
    text = change_summary(upload, started)
    if text:
        messages.info(request, text)


@require_POST
@company_required(upload=True)
def cancel(request, upload_id: int):
    upload = _own_upload(request, upload_id)
    uploads.cancel(upload)
    messages.info(request, f"Cancelled. Nothing in {upload.dataset.name} was changed.")
    if upload.is_screen:
        return redirect("findata:data", upload.dataset_id)
    return redirect("findata:datasets")


# ---------- history and undo ----------


@require_GET
@company_required()
def history(request, pk: int):
    dataset = _own_dataset(request, pk)
    may_upload = access.can_change(request, access.DATASET, dataset.pk)
    latest = uploads.latest_done(dataset) if may_upload else None
    rows = [
        {
            "id": item.id,
            "when": item.confirmed_at or item.created_at,
            "file": item.file_name
            + (f" · {item.sheet.split('›')[-1].strip()}" if "›" in item.sheet else "")
            + (f" · as of {dates_text(item)}" if item.dates and item.mode == Upload.DATES else ""),
            "mode": item.mode,
            "mode_label": item.get_mode_display(),
            "status": item.status,
            "user": item.user,
            "added": item.added,
            "changed": item.changed,
            "deleted": item.deleted,
            "can_undo": latest is not None and item.id == latest.id,
            "open": item.status in (Upload.MAPPING, Upload.PREVIEW),
        }
        for item in dataset.uploads.exclude(status=Upload.CANCELLED)
    ]
    table = RowsTable(
        request,
        rows,
        [
            Column("when", "When", type=DATE),
            Column("file", "File or database"),
            Column("mode", "Mode", type=CHOICE, choices=dict(Upload.MODE_CHOICES)),
            Column("status", "Status", type=CHOICE, choices=dict(Upload.STATUS_CHOICES)),
            Column("user", "By"),
            Column("added", "New", type=NUMBER),
            Column("changed", "Changed", type=NUMBER),
            Column("deleted", "Deleted", type=NUMBER),
        ],
        table_id="findata-history",
        base_url=request.path,
        default_sort=(),
        search_fields=("file", "user"),
        search_placeholder="Find an upload",
        noun="uploads",
    )
    context = {**page_context(request, dataset, "history"), "table": table}
    return table_response(
        request, table, "findata/history.html", "findata/partials/history_table.html", context
    )


@require_http_methods(["GET", "POST"])
@company_required(upload=True)
def undo(request, upload_id: int):
    upload = _own_upload(request, upload_id)
    if request.method == "POST":
        started = timezone.now()
        try:
            uploads.undo(upload, _user(request))
        except uploads.UploadProblems as error:
            for item in error.problems:
                messages.error(request, item["text"])
            return redirect("findata:upload_undo", upload.id)
        messages.success(
            request, f"Undone: {upload.dataset.name} is back as it was before {upload.file_name}."
        )
        _rules_message(request, upload, started)
        return redirect("findata:history", upload.dataset_id)
    problems = uploads.undo_problems(upload)
    if problems:
        logger.warning("Undo of upload %s not possible: %s", upload.id, problems)
    from .follow_ups import typed_since

    context = {
        "company": request.findata_company,
        "dataset": upload.dataset,
        "upload": upload,
        "problems": problems,
        "typed_since": 0 if problems else typed_since(upload),
    }
    return _page(request, "findata/undo.html", context)


# ---------- periodic reports: dates loaded ----------


@require_GET
@company_required()
def dates(request, pk: int):
    """A 12-month calendar of the As-of dates loaded (and missing), and the list of dates."""
    dataset = _own_dataset(request, pk)
    if not dataset.is_snapshot:
        raise Http404("Only periodic reports have As-of dates.")
    today = timezone.localdate()
    loaded = dict(uploads.loaded_dates(dataset))
    latest = uploads.last_uploads(dataset)
    missing = periods.missing_dates(dataset.schedule, loaded, today)
    try:
        year = int(request.GET.get("year", ""))
    except ValueError:
        year = max(loaded).year if loaded else today.year
    year = min(max(year, 1900), 2200)

    def tip(day: date) -> str:
        if day in loaded:
            rows = loaded[day]
            text = f"{day:%d-%m-%Y} · {rows:,} row{'s' if rows != 1 else ''}"
            upload = latest.get(day)
            if upload is not None:
                who = f" by {upload.user}" if upload.user else ""
                text += f" · uploaded{who} on {timezone.localtime(upload.confirmed_at):%d-%m-%Y}"
            return text
        if day in missing_set:
            return f"{day:%d-%m-%Y} · missing ({dataset.schedule_text})"
        return f"{day:%d-%m-%Y}"

    missing_set = set(missing)
    months = []
    for month in range(1, 13):
        weeks = []
        for week in calendar.Calendar(firstweekday=0).monthdatescalendar(year, month):
            cells = []
            for day in week:
                state = ""
                if day.month != month:
                    state = "outside"
                elif day in loaded:
                    state = "loaded"
                elif day in missing_set:
                    state = "missing"
                elif day > today:
                    state = "future"
                cells.append({"day": day, "state": state, "tip": tip(day)})
            weeks.append(cells)
        months.append({"name": calendar.month_name[month], "weeks": weeks})

    rows = []
    for day, count in sorted(loaded.items(), reverse=True):
        upload = latest.get(day)
        rows.append(
            {
                "date": day,
                "iso": day.isoformat(),
                "rows": count,
                "by": upload.user if upload else "",
                "when": upload.confirmed_at if upload else None,
            }
        )
    table = RowsTable(
        request,
        rows,
        [
            Column("date", "As-of date", type=DATE),
            Column("rows", "Rows", type=NUMBER),
            Column("by", "Last upload by"),
            Column("when", "Last upload on", type=DATE),
        ],
        table_id="findata-dates",
        base_url=request.path,
        default_sort=(),
        search_fields=("by",),
        search_placeholder="Find by user",
        noun="dates",
        keep=("year",),
    )
    in_year = [day for day in loaded if day.year == year]
    context = {
        **page_context(request, dataset, "dates"),
        "table": table,
        "year": year,
        "months": months,
        "loaded_in_year": len(in_year),
        "missing_in_year": [day for day in missing if day.year == year],
        "missing_count": len(missing),
        "schedule_json": dataset.schedule,
        "today": today.isoformat(),
        **_tasks_context(request, dataset, today),
    }
    return table_response(
        request, table, "findata/dates.html", "findata/partials/dates_table.html", context
    )


def _tasks_context(request, dataset: Dataset, today: date) -> dict:
    """The Tasks box of the Dates page: settings, who may own the tasks, the next task."""
    settings = tasks.settings_of(dataset)
    making = tasks.tasks_on()
    next_task = None
    if tasks.has_plan(dataset):
        ahead = periods.expected_dates(dataset.schedule, today, today + timedelta(days=400))
        if ahead:
            day = ahead[0]
            next_task = {
                "as_of": day,
                "shows": day - timedelta(days=settings["show_before"]),
                "due": day + timedelta(days=settings["due_after"]),
            }
    can_edit = companies.can_edit_dataset(request, dataset)
    return {
        "task_settings": settings,
        "tasks_making": making,
        "task_people": (tasks.people(request, dataset.pk) or []) if making and can_edit else [],
        "notify_missing": not making and conf.get("NOTIFY") is None,
        "task_has_plan": tasks.has_plan(dataset),
        "next_task": next_task,
        "open_tasks": dataset.due_tasks.filter(state="open").count() if making else 0,
    }


@require_POST
@company_required(setup=True)
def task_settings(request, pk: int):
    """Admins switch tasks on / off for a periodic report and pick the owner and the days."""
    dataset = _own_dataset(request, pk)
    if not dataset.is_snapshot:
        logger.warning("Task settings refused: %s is not a periodic report", dataset.name)
        raise Http404("Only periodic reports have As-of dates.")
    choices = tasks.people(request, dataset.pk) if tasks.tasks_on() else []  # None: the host's list failed
    settings, problems = tasks.clean_settings(request.POST, dataset, choices, tasks.current_day())
    if problems:
        logger.warning("Task settings refused for %s: %s", dataset.name, problems)
        for problem in problems:
            messages.error(request, problem)
        return redirect("findata:dates", dataset.id)
    Dataset.objects.filter(pk=dataset.pk).update(task_settings=settings)
    dataset.task_settings = settings
    try:  # straight away, so a refused owner shows here, not only in tomorrow's notice
        task_problems = tasks.sync(dataset)
    except Exception:
        logger.exception("Tasks of %s could not be updated after a settings change", dataset.name)
        task_problems = [
            "The tasks could not be updated now. FinData tries again tomorrow morning."
        ]
    for problem in task_problems:
        logger.warning("Tasks of %s: %s", dataset.name, problem)
        messages.error(request, problem)
    if not settings["on"]:
        text = "Tasks are off" if tasks.tasks_on() else "Late notices are off"
        messages.success(request, f"{dataset.name}: {text}.")
    elif tasks.tasks_on():
        messages.success(
            request,
            f"{dataset.name}: tasks go to {settings['owner_name']}, shown "
            f"{settings['show_before']} day(s) before each date, due {settings['due_after']} "
            "day(s) after it.",
        )
    else:
        messages.success(request, f"{dataset.name}: a late notice goes out each morning.")
    return redirect("findata:dates", dataset.id)


@require_POST
@company_required(setup=True)
def how_often(request, pk: int):
    """Staff change which dates are expected, e.g. every other Monday. No data changes, so the
    definition's "changed" time stays (undo and open previews keep working)."""
    dataset = _own_dataset(request, pk)
    if not dataset.is_snapshot:
        logger.warning("Expected dates refused: %s is not a periodic report", dataset.name)
        raise Http404("Only periodic reports have As-of dates.")
    try:
        raw = json.loads(request.POST.get("schedule", ""))
    except ValueError:
        raw = None
    schedule, problems = periods.clean_schedule(raw, timezone.localdate())
    if raw is None:
        problems = ["The form could not be read. Reload the page and try again."]
    if problems:
        logger.warning("Schedule refused for %s: %s", dataset.name, problems)
        for problem in problems:
            messages.error(request, problem)
    else:
        Dataset.objects.filter(pk=dataset.pk).update(schedule=schedule)
        dataset.schedule = schedule
        tasks.refresh(dataset)  # dates no longer expected: their open tasks are cancelled
        messages.success(request, f"{dataset.name} is now expected: {periods.describe(schedule)}.")
    return redirect("findata:dates", dataset.id)


@require_http_methods(["GET", "POST"])
@company_required(upload=True)
def remove_dates(request, pk: int):
    """The dates ticked on the Dates page (POST day=…&day=…): a confirm page, then, with
    confirmed=yes, all of them removed at once, kept as one upload so one Undo puts them all
    back. POST both times: hundreds of ticked dates don't fit in a web address."""
    dataset = _own_dataset(request, pk)
    if not dataset.is_snapshot:
        raise Http404("Only periodic reports have As-of dates.")
    back = reverse("findata:dates", args=[dataset.id])
    picked = request.POST.getlist("day") or request.GET.getlist("day")
    try:
        days = sorted({date.fromisoformat(text) for text in picked})
    except ValueError:
        logger.warning("Remove dates refused for %s: a bad date in %r", dataset.name, picked[:5])
        messages.error(request, "One of the ticked dates could not be read. Tick them again.")
        return redirect(back)
    if not days:
        logger.info("Remove dates refused for %s: none ticked", dataset.name)
        messages.error(request, "Tick at least one date to remove.")
        return redirect(back)
    if request.POST.get("confirmed") == "yes":
        started = timezone.now()
        try:
            upload = uploads.remove_dates(dataset, days, _user(request))
        except uploads.UploadProblems as error:
            for item in error.problems:
                messages.error(request, item["text"])
            return redirect(back)
        what = f"{days[0]:%d-%m-%Y}" if len(days) == 1 else f"{len(days)} dates"
        messages.success(
            request,
            f"Removed {what} from {dataset.name} ({upload.deleted:,} rows). "
            "Undo it from History if this was a mistake (one Undo puts every date back).",
        )
        _rules_message(request, upload, started)
        return redirect(back)
    counts = dict(uploads.loaded_dates(dataset))
    rows = [{"day": day, "iso": day.isoformat(), "rows": counts.get(day, 0)} for day in days]
    context = {
        "company": request.findata_company,
        "dataset": dataset,
        "days": rows,
        "total": sum(row["rows"] for row in rows),
        "empty": [row["day"] for row in rows if not row["rows"]],
        "back": back,
    }
    return _page(request, "findata/date_remove_many.html", context)


@require_http_methods(["GET", "POST"])
@company_required(upload=True)
def remove_date(request, pk: int, day: str):
    dataset = _own_dataset(request, pk)
    try:
        as_of = date.fromisoformat(day)
    except ValueError as error:
        raise Http404("Not a date.") from error
    if not dataset.is_snapshot:
        raise Http404("Only periodic reports have As-of dates.")
    back = reverse("findata:dates", args=[dataset.id]) + f"?year={as_of.year}"
    if request.method == "POST":
        started = timezone.now()
        try:
            upload = uploads.remove_date(dataset, as_of, _user(request))
        except uploads.UploadProblems as error:
            for item in error.problems:
                messages.error(request, item["text"])
            return redirect(back)
        messages.success(
            request,
            f"Removed {as_of:%d-%m-%Y} from {dataset.name} ({upload.deleted:,} rows). "
            "Undo it from History if this was a mistake.",
        )
        _rules_message(request, upload, started)
        return redirect(back)
    rows = uploads.rows_on(dataset, as_of)
    context = {
        "company": request.findata_company,
        "dataset": dataset,
        "as_of": as_of,
        "rows": rows,
        "back": back,
    }
    return _page(request, "findata/date_remove.html", context)
