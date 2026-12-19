"""📊 Dashboards of a workspace (Phase 26): the list, the kit, upload / replace / rename /
delete, the open page and its sandboxed frame, and the offline snapshot. Anyone who can open the
company's workspaces may use them (like Ask AI): dashboards only read the data and never take the
edit lock. The logic is in findata.dashboards.

The frame is the safety box (Q3): its HTML came from an AI or an upload, so it is served with a
CSP "sandbox" (no same-origin: no cookies, no Django pages) and no network at all; the opening
page's <iframe sandbox> says the same.

Phase 27: linked queries. The frame sends a message to the open page, which posts it here
(workspace_dashboard_query / _csv). Only a linked query saved with the dashboard runs, with the
filter values bound as parameters. And 🎨 Dashboard style, the house style written into the kit.
"""

import json
import logging

from django.contrib import messages
from django.db import IntegrityError, transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from django_datatable.datatable import DATE, NUMBER, Column, RowsTable, table_response

from . import access, ask, conf, dashboard_style, dashboards
from .ask_views import _file_name
from .models import Dashboard, Workspace
from .views import company_required

logger = logging.getLogger(__name__)

PAGE = "findata/workspace_dashboards.html"
TABLE = "findata/partials/dashboards_table.html"
OPEN = "findata/workspace_dashboard.html"
STYLE = "findata/workspace_dashboard_style.html"
FRAME_POLICY = (
    "sandbox allow-scripts allow-downloads; default-src 'none'; "
    "script-src 'unsafe-inline' 'unsafe-eval'; style-src 'unsafe-inline'; "
    "img-src data: blob:; font-src data:; media-src data: blob:; form-action 'none'; "
    "base-uri 'none'; frame-ancestors 'self'"
)


def _own(request, pk: int, wanted: str = access.VIEW) -> Workspace:
    """A workspace the person may open; changing its dashboards needs Edit on it (Phase 39)."""
    return access.own_workspace(request, pk, wanted)


def _own_dashboard(request, pk: int, dashboard_pk: int, wanted: str = access.VIEW) -> Dashboard:
    _own(request, pk, wanted)
    return get_object_or_404(
        Dashboard.objects.select_related("workspace"),
        pk=dashboard_pk,
        workspace__pk=pk,
        workspace__company_key=request.findata_company.key,
    )


def _list(workspace: Workspace):
    return redirect("findata:workspace_dashboards", pk=workspace.pk)


def _clean_name(workspace: Workspace, raw: str, ignore_pk: int | None = None) -> tuple[str, str]:
    """(name, problem): needed, at most MAX_NAME long, not taken in this workspace."""
    name = " ".join(raw.split())
    if not name:
        return "", "Give the dashboard a name, e.g. “Sales overview”."
    if len(name) > dashboards.MAX_NAME:
        return "", f"Keep the name under {dashboards.MAX_NAME} characters."
    taken = workspace.dashboards.filter(name__iexact=name).exclude(pk=ignore_pk)
    if taken.exists():
        return "", f"“{workspace.name}” already has a dashboard called “{name}”."
    return name, ""


@require_GET
@company_required()
def workspace_dashboards(request, pk: int):
    workspace = _own(request, pk)
    version = workspace.current
    has_tables = bool(version and (version.state or {}).get("tables"))
    rows = [
        {
            "id": dashboard.pk,
            "name": dashboard.name,
            "queries": len(dashboard.queries),
            "source": dashboard.get_source_display(),
            "changed": timezone.localtime(dashboard.changed_at),
            "changed_by": dashboard.changed_by or dashboard.created_by,
            "url": reverse("findata:workspace_dashboard", args=[workspace.pk, dashboard.pk]),
            "download_url": reverse(
                "findata:workspace_dashboard_download", args=[workspace.pk, dashboard.pk]
            ),
            "rename_url": reverse(
                "findata:workspace_dashboard_rename", args=[workspace.pk, dashboard.pk]
            ),
            "delete_url": reverse(
                "findata:workspace_dashboard_delete", args=[workspace.pk, dashboard.pk]
            ),
        }
        for dashboard in workspace.dashboards.defer("html")  # up to 50 MB each
    ]
    table = RowsTable(
        request,
        rows,
        [
            Column("name", "Dashboard"),
            Column("queries", "Queries", type=NUMBER),
            Column("source", "Made by"),
            Column("changed", "Last changed", type=DATE),
            Column("changed_by", "By"),
        ],
        table_id="findata-dashboards",
        base_url=request.path,
        default_sort=("name",),
        search_fields=("name", "changed_by"),
        search_placeholder="Find a dashboard",
        noun="dashboards",
    )
    context = {
        "base_template": conf.get("BASE_TEMPLATE"),
        "company": request.findata_company,
        "workspace": workspace,
        "version": version.name if version else "",
        "has_tables": has_tables,
        "table": table,
        "max_name": dashboards.MAX_NAME,
        "max_mb": dashboards.MAX_BYTES // (1024 * 1024),
        "max_rows": dashboards.MAX_ROWS,
        "has_style": bool(workspace.dashboard_style),
        "can_change": access.can_change(request, access.WORKSPACE, workspace.pk),
    }
    return table_response(request, table, PAGE, TABLE, context)


@require_http_methods(["GET", "POST"])
@company_required()
def workspace_dashboard_style(request, pk: int):
    """🎨 The house style of the workspace's dashboards, written into the kit's README."""
    workspace = _own(request, pk, access.EDIT if request.method == "POST" else access.VIEW)
    saved = dict(workspace.dashboard_style or {})
    if request.method == "POST":
        form = dashboard_style.StyleForm(request.POST)
        problem = ""
        logo = saved.get("logo")
        try:
            if request.POST.get("remove_logo"):
                logo = None
            if request.FILES.get("logo"):
                logo = dashboard_style.read_logo(request.FILES["logo"])
        except dashboard_style.StyleProblem as error:
            problem = str(error)
        if form.is_valid() and not problem:
            style = {**form.cleaned_data}
            if logo:
                style["logo"] = logo
            workspace.dashboard_style = style
            workspace.save(update_fields=["dashboard_style"])
            logger.info("Dashboard style of workspace %s saved by %s", workspace.pk, request.user)
            messages.success(
                request,
                "Saved the dashboard style. Download the kit again so your AI gets these rules.",
            )
            return _list(workspace)
        if problem:
            logger.info("Dashboard style of workspace %s refused: %s", workspace.pk, problem)
            messages.error(request, problem)
        else:
            logger.info(
                "Dashboard style of workspace %s refused: %s", workspace.pk, form.errors.as_json()
            )
            messages.error(request, "Some choices are not right; see the red notes below.")
    else:
        form = dashboard_style.StyleForm(initial=saved or None)
    return render(
        request,
        STYLE,
        {
            "base_template": conf.get("BASE_TEMPLATE"),
            "company": request.findata_company,
            "workspace": workspace,
            "form": form,
            "logo_url": dashboard_style.logo_data_url(saved),
            "max_logo_kb": dashboard_style.MAX_LOGO // 1024,
            "rules": dashboard_style.rules(saved, request.findata_company.name),
        },
    )


@require_GET
@company_required()
def workspace_dashboard_kit(request, pk: int):
    """The zip for someone's own AI agent: schema, sample rows, rules, a working example."""
    workspace = _own(request, pk)
    try:
        store = ask.chat_store(request, workspace)
        content = dashboards.kit_zip(store, workspace, request.findata_company.name)
    except (ask.AskProblem, dashboards.DashboardProblem) as error:
        logger.info("Dashboard kit of workspace %s refused: %s", workspace.pk, error)
        messages.error(request, str(error))
        return _list(workspace)
    response = HttpResponse(content, content_type="application/zip")
    name = f"{_file_name(workspace.name)}-dashboard-kit.zip"
    response["Content-Disposition"] = f'attachment; filename="{name}"'
    return response


@require_POST
@company_required()
def workspace_dashboard_upload(request, pk: int):
    """Add a dashboard, or replace one's HTML (its name stays). Every query must run, else
    nothing is saved (Q4). Outside web addresses are only a warning (Q3)."""
    workspace = _own(request, pk, access.EDIT)
    replacing = None
    if request.POST.get("replace"):
        if not request.POST["replace"].isdigit():
            logger.info("Dashboard upload to workspace %s: bad replace value", workspace.pk)
            messages.error(request, "That dashboard could not be found. Upload it again.")
            return _list(workspace)
        replacing = get_object_or_404(workspace.dashboards, pk=int(request.POST["replace"]))
    try:
        text = _read_upload(request.FILES.get("file"))
        name = replacing.name if replacing else ""
        if replacing is None:
            name, problem = _clean_name(workspace, request.POST.get("name", ""))
            if problem:
                raise dashboards.DashboardProblem(problem)
        queries = dashboards.parse_queries(text)
        store = ask.chat_store(request, workspace)
        problems = dashboards.check(store, queries)
        if problems:
            raise dashboards.DashboardProblem(
                "Nothing was saved. "
                + " · ".join(problems[:5])
                + (f" · and {len(problems) - 5} more." if len(problems) > 5 else "")
            )
    except (ask.AskProblem, dashboards.DashboardProblem) as error:
        logger.info("Dashboard upload to workspace %s refused: %s", workspace.pk, error)
        messages.error(request, str(error))
        return _list(workspace)
    user = str(request.user)
    if replacing is None:
        replacing = Dashboard(workspace=workspace, name=name, created_by=user)
    replacing.html, replacing.queries, replacing.source = text, queries, "upload"
    replacing.changed_by = user
    if not _saved(request, workspace, replacing):
        return _list(workspace)
    logger.info(
        "Dashboard %s of workspace %s saved by %s (%s queries)",
        replacing.pk,
        workspace.pk,
        user,
        len(queries),
    )
    messages.success(request, f"Saved the dashboard “{name}” ({len(queries)} queries).")
    outside = dashboards.outside_links(text)
    if outside:
        messages.warning(
            request,
            "This page loads things from the internet, which are blocked inside the dashboard: "
            + ", ".join(outside)
            + ". Use the built-in Chart.js and keep everything in the one file.",
        )
    return _list(workspace)


def _saved(request, workspace: Workspace, dashboard: Dashboard) -> bool:
    """Save; False (with the message shown) when someone took the name just now."""
    try:
        with transaction.atomic():
            dashboard.save()
    except IntegrityError:
        logger.info(
            "Dashboard name %r taken in workspace %s meanwhile", dashboard.name, workspace.pk
        )
        messages.error(
            request, f"“{workspace.name}” already has a dashboard called “{dashboard.name}”."
        )
        return False
    return True


def _read_upload(upload) -> str:
    if upload is None:
        raise dashboards.DashboardProblem("Pick the dashboard's .html file first.")
    if not upload.name.lower().endswith((".html", ".htm")):
        raise dashboards.DashboardProblem(f"“{upload.name}” is not an .html file.")
    if upload.size > dashboards.MAX_BYTES:
        raise dashboards.DashboardProblem(
            f"“{upload.name}” is {upload.size / 1024 / 1024:.1f} MB; "
            f"the limit is {dashboards.MAX_BYTES // (1024 * 1024)} MB."
        )
    try:
        return upload.read().decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise dashboards.DashboardProblem(
            f"“{upload.name}” is not saved as UTF-8 text. Save it as UTF-8 and upload it again."
        ) from error


@require_POST
@company_required()
def workspace_dashboard_rename(request, pk: int, dashboard_pk: int):
    dashboard = _own_dashboard(request, pk, dashboard_pk, access.EDIT)
    name, problem = _clean_name(dashboard.workspace, request.POST.get("name", ""), dashboard.pk)
    if problem:
        logger.info("Dashboard %s rename refused: %s", dashboard.pk, problem)
        messages.error(request, problem)
    else:
        old, dashboard.name, dashboard.changed_by = dashboard.name, name, str(request.user)
        if _saved(request, dashboard.workspace, dashboard):
            logger.info("Dashboard %s renamed %r → %r", dashboard.pk, old, name)
            messages.success(request, f"Renamed “{old}” to “{name}”.")
    return _list(dashboard.workspace)


@require_POST
@company_required()
def workspace_dashboard_delete(request, pk: int, dashboard_pk: int):
    dashboard = _own_dashboard(request, pk, dashboard_pk, access.EDIT)
    dashboard.delete()
    logger.info("Dashboard %s (%r) deleted by %s", dashboard_pk, dashboard.name, request.user)
    messages.success(request, f"Deleted the dashboard “{dashboard.name}”.")
    return _list(dashboard.workspace)


@require_GET
@company_required()
def workspace_dashboard(request, pk: int, dashboard_pk: int):
    """The open page: the dashboard in its sandboxed frame, 🔄 Refresh and ⬇ Download."""
    dashboard = _own_dashboard(request, pk, dashboard_pk)
    version = dashboard.workspace.current
    return render(
        request,
        OPEN,
        {
            "base_template": conf.get("BASE_TEMPLATE"),
            "company": request.findata_company,
            "workspace": dashboard.workspace,
            "dashboard": dashboard,
            "version": version.name if version else "",
            "frame_url": reverse("findata:workspace_dashboard_frame", args=[pk, dashboard.pk]),
            "download_url": reverse(
                "findata:workspace_dashboard_download", args=[pk, dashboard.pk]
            ),
            "query_url": reverse("findata:workspace_dashboard_query", args=[pk, dashboard.pk]),
            "csv_url": reverse("findata:workspace_dashboard_csv", args=[pk, dashboard.pk]),
        },
    )


@require_POST
@company_required()
def workspace_dashboard_query(request, pk: int, dashboard_pk: int):
    """One page of a linked query, asked for by the dashboard through the open page:
    {"name", "values", "page"} → {"result": {"columns", "rows", "total", "offset"}} or
    {"error": "…"} (status 400)."""
    dashboard = _own_dashboard(request, pk, dashboard_pk)
    return linked_answer(
        request, dashboard.workspace, dashboard.queries, f"dashboard {dashboard.pk}"
    )


@require_POST
@company_required()
def workspace_dashboard_csv(request, pk: int, dashboard_pk: int):
    """Every row of a linked query with the page's filters (up to CSV_ROWS), as a CSV file.
    Asked for by the open page like a query ({"name", "values"}); a problem comes back as
    {"error"} (status 400), so the dashboard can show it and keeps its filters."""
    dashboard = _own_dashboard(request, pk, dashboard_pk)
    return linked_csv(request, dashboard.workspace, dashboard.queries, f"dashboard {dashboard.pk}")


def _asked(request) -> dict:
    try:
        asked = json.loads(request.body or b"{}")
    except ValueError as error:
        raise dashboards.DashboardProblem("The question was not valid JSON.") from error
    if not isinstance(asked, dict):
        raise dashboards.DashboardProblem("The question was not valid JSON.")
    return asked


def linked_answer(request, workspace: Workspace, queries: list[dict], label: str):
    """A linked query's page as JSON, from the given saved queries (a dashboard's, or a
    draft's in Make with AI)."""
    try:
        asked = _asked(request)
        query = dashboards.linked_query(queries, asked.get("name"))
        store = ask.chat_store(request, workspace)
        result = dashboards.run_linked(store, query, asked.get("values"), asked.get("page"))
    except (ask.AskProblem, dashboards.DashboardProblem) as error:
        logger.info("Linked query of %s refused: %s", label, error)
        return JsonResponse({"error": str(error)}, status=400)
    return JsonResponse({"result": result})


def linked_csv(request, workspace: Workspace, queries: list[dict], label: str):
    try:
        asked = _asked(request)
        query = dashboards.linked_query(queries, asked.get("name"))
        store = ask.chat_store(request, workspace)
        content, kept, total = dashboards.linked_csv(store, query, asked.get("values"))
    except (ask.AskProblem, dashboards.DashboardProblem) as error:
        logger.info("Linked CSV of %s refused: %s", label, error)
        return JsonResponse({"error": str(error)}, status=400)
    name = _file_name(query["name"])
    if kept < total:  # cut (Q2): the file name says so
        logger.info("Linked CSV %s cut at %s of %s rows", query["name"], kept, total)
        name += f"-first-{kept}-of-{total}"
    logger.info("Linked CSV %s of %s: %s rows", query["name"], label, kept)
    response = HttpResponse(content, content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{name}.csv"'
    return response


def page_info(workspace: Workspace, store, name: str) -> dict:
    """window.FINDATA_INFO: names, version, time, and the house style's logo (Phase 29: the
    AI in the app is told to show it from here, so the logo is never sent to the AI)."""
    info = {
        "dashboard": name,
        "workspace": workspace.name,
        "version": getattr(store, "ask_version", ""),
        "refreshed": timezone.localtime().replace(microsecond=0).isoformat(),
    }
    logo = dashboard_style.logo_data_url(workspace.dashboard_style or {})
    if logo:
        info["logo"] = logo
    return info


def framed(content: str) -> HttpResponse:
    """The page inside the safety box (Q3)."""
    response = HttpResponse(content, content_type="text/html; charset=utf-8")
    response["Content-Security-Policy"] = FRAME_POLICY
    response["Cache-Control"] = "no-store"
    return response


def _page(request, dashboard: Dashboard, offline: bool = False) -> str:
    """The dashboard's HTML with this moment's rows. offline: for the snapshot, with the first
    page of each linked query saved in it (Q1). Raises AskProblem."""
    store = ask.chat_store(request, dashboard.workspace)
    data, notes = dashboards.refresh(store, dashboard.queries)
    pages = None
    if offline:
        pages, more = dashboards.snapshot_linked(store, dashboard.queries)
        notes += more
    info = page_info(dashboard.workspace, store, dashboard.name)
    logger.info("Dashboard %s refreshed: %s queries, %s notes", dashboard.pk, len(data), len(notes))
    return dashboards.render(dashboard.html, data, notes, info, pages)


@require_GET
@xframe_options_sameorigin
@company_required()
def workspace_dashboard_frame(request, pk: int, dashboard_pk: int):
    """The dashboard itself, run fresh each time (Q1), inside the safety box (Q3)."""
    dashboard = _own_dashboard(request, pk, dashboard_pk)
    try:
        content = _page(request, dashboard)
    except ask.AskProblem as error:
        logger.info("Dashboard %s not shown: %s", dashboard.pk, error)
        content = render(
            request, "findata/partials/dashboard_problem.html", {"problem": str(error)}
        ).content.decode()
    return framed(content)


@require_GET
@company_required()
def workspace_dashboard_download(request, pk: int, dashboard_pk: int):
    """An offline snapshot: the HTML with today's rows and Chart.js inside."""
    dashboard = _own_dashboard(request, pk, dashboard_pk)
    try:
        content = _page(request, dashboard, offline=True)
    except ask.AskProblem as error:
        logger.info("Dashboard %s download refused: %s", dashboard.pk, error)
        messages.error(request, str(error))
        return _list(dashboard.workspace)
    response = HttpResponse(content, content_type="text/html; charset=utf-8")
    stamp = timezone.localdate().isoformat()
    name = f"{_file_name(dashboard.name)}-{stamp}.html"
    response["Content-Disposition"] = f'attachment; filename="{name}"'
    response["Content-Security-Policy"] = FRAME_POLICY  # opened by mistake here: still boxed
    return response
