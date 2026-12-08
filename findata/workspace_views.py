"""The Transform Data tab's first screen: the company's saved workspaces (Phase 21).

Opening one goes to Transform with ?space=w<id>; that page carries it on every click.
"""

import logging
from urllib.parse import urlencode

from django.contrib import messages
from django.db.models import Count
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST
from django_datatable.datatable import DATE, NUMBER, Column, RowsTable, table_response

from . import company as companies
from . import conf
from . import transform_workspaces as saved
from .models import Workspace, WorkspaceVersion
from .views import company_required

logger = logging.getLogger(__name__)

TABLE_ID = "findata-workspaces"
MAX_NAME = 100


def open_url(workspace: Workspace) -> str:
    return f"{reverse('transform_data:home')}?{urlencode({'space': f'w{workspace.pk}'})}"


def _own(request, pk: int) -> Workspace:
    return get_object_or_404(Workspace, pk=pk, company_key=request.findata_company.key)


def _clean_name(request, ignore_pk: int | None = None) -> tuple[str, str]:
    """(name, problem): a name is needed, at most MAX_NAME long, not taken in the company."""
    name = " ".join(request.POST.get("name", "").split())
    if not name:
        return "", "Give the workspace a name, e.g. “Bank recon”."
    if len(name) > MAX_NAME:
        return "", f"Keep the name under {MAX_NAME} characters."
    taken = Workspace.objects.filter(company_key=request.findata_company.key, name__iexact=name)
    if taken.exclude(pk=ignore_pk).exists():
        return "", f"{request.findata_company.name} already has a workspace called “{name}”."
    return name, ""


@require_GET
@company_required()
def workspaces(request):
    current = request.findata_company
    now = timezone.now()
    rows = []
    listed = Workspace.objects.filter(company_key=current.key).annotate(
        version_count=Count("versions"),
    )
    names = dict(
        WorkspaceVersion.objects.filter(
            workspace__company_key=current.key, is_current=True
        ).values_list("workspace_id", "name")
    )
    for workspace in listed:
        editing = saved.lock_fresh(workspace, now)
        rows.append(
            {
                "id": workspace.pk,
                "name": workspace.name,
                "version": names.get(workspace.pk, ""),
                "versions": workspace.version_count,
                "changed": timezone.localtime(workspace.changed_at or workspace.created_at),
                "changed_by": workspace.changed_by or workspace.created_by,
                "editing": saved.editing_text(workspace) if editing else "",
                "editor": workspace.lock_by if editing else "",
                "url": open_url(workspace),
            }
        )
    table = RowsTable(
        request,
        rows,
        [
            Column("name", "Workspace"),
            Column("version", "Current version"),
            Column("versions", "Versions", type=NUMBER),
            Column("changed", "Last changed", type=DATE),
            Column("changed_by", "By"),
            Column("editor", "Editing now"),
        ],
        table_id=TABLE_ID,
        base_url=request.path,
        default_sort=("name",),
        search_fields=("name", "version", "changed_by"),
        search_placeholder="Find a workspace",
        noun="workspaces",
    )
    context = {
        "base_template": conf.get("BASE_TEMPLATE"),
        "company": current,
        "table": table,
        "can_upload": companies.can_upload(request),
        "set_up": saved.folder() is not None,
        "not_set_up": saved.NOT_SET_UP,
        "lock_minutes": saved.LOCK_MINUTES,
        "max_name": MAX_NAME,
    }
    return table_response(
        request,
        table,
        "findata/workspaces.html",
        "findata/partials/workspaces_table.html",
        context,
    )


@require_POST
@company_required(upload=True)
def workspace_new(request):
    if saved.folder() is None:
        messages.error(request, saved.NOT_SET_UP)
        return redirect("findata:workspaces")
    name, problem = _clean_name(request)
    if problem:
        logger.info("New workspace refused: %s", problem)
        messages.error(request, problem)
        return redirect("findata:workspaces")
    workspace = saved.create(request, request.findata_company.key, name)
    return redirect(open_url(workspace))


@require_POST
@company_required(upload=True)
def workspace_rename(request, pk: int):
    workspace = _own(request, pk)
    name, problem = _clean_name(request, ignore_pk=workspace.pk)
    if problem:
        logger.info("Workspace %s rename refused: %s", pk, problem)
        messages.error(request, problem)
    else:
        old, workspace.name = workspace.name, name
        workspace.save(update_fields=["name"])
        logger.info("Workspace %s renamed %r → %r", pk, old, name)
        messages.success(request, f"Renamed “{old}” to “{name}”.")
    return redirect("findata:workspaces")


@require_POST
@company_required(upload=True)
def workspace_delete(request, pk: int):
    workspace = _own(request, pk)
    typed = " ".join(request.POST.get("confirm", "").split())
    if typed.casefold() != workspace.name.casefold():
        logger.info("Workspace %s delete refused: name typed wrong", pk)
        messages.error(request, f"Type “{workspace.name}” to delete it. Nothing was deleted.")
        return redirect("findata:workspaces")
    if saved.lock_fresh(workspace) and workspace.lock_session != saved.browser_of(request):
        logger.info("Workspace %s delete refused: being edited", pk)
        messages.error(request, f"Can't delete it now: {saved.editing_text(workspace)}.")
        return redirect("findata:workspaces")
    saved.delete(request, workspace)
    messages.success(request, f"Deleted the workspace “{workspace.name}” and its saved data.")
    return redirect("findata:workspaces")


@require_POST
@company_required()
def workspace_done(request, pk: int):
    """Done editing: free the lock so someone else can edit, and go back to the list."""
    workspace = _own(request, pk)
    if saved.release(request, workspace):
        messages.success(request, f"“{workspace.name}” is saved and free for others to edit.")
    return redirect("findata:workspaces")
