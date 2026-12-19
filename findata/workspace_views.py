"""The Transform Data tab's first screen: the company's saved workspaces (Phase 21), and the
version actions of an open one (+ New version, Make current, ⟳ Update data, ↶ Undo).

Opening one goes to Transform with ?space=w<id> (w<id>v<n> for an older version); that page
carries it on every click.
"""

import logging

import duckdb
from django.contrib import messages
from django.db.models import Count
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from django_datatable.datatable import DATE, NUMBER, Column, RowsTable, table_response

from . import access, conf
from . import company as companies
from . import transform_workspaces as saved
from .core import conf as core_conf
from .models import Workspace, WorkspaceVersion
from .transform.inputs import FILE_TYPES, describe, fill_secrets, secret_slots
from .transform.workspaces import WorkspaceGone, recipe_table
from .views import company_required

logger = logging.getLogger(__name__)

TABLE_ID = "findata-workspaces"
MAX_NAME = 100


def open_url(workspace: Workspace, view: bool = False) -> str:
    """The workspace's current version, to edit, or with `view` to look only (no lock)."""
    return saved.open_url(workspace, view=view)


ICONS = {"file": "📄", "sqlite": "🗄️", "database": "🗄️", "api": "🌐", "company": "🏢"}


def _own(request, pk: int) -> Workspace:
    """Pages that change the workspace need Edit on it (Phase 39); the rest need View."""
    return access.own_workspace(request, pk, request.findata_need)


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
    listed = access.visible(
        request, access.WORKSPACE, Workspace.objects.filter(company_key=current.key)
    ).annotate(
        version_count=Count("versions"),
    )
    currents = {
        workspace_id: (name, bool((state or {}).get("tables")))
        for workspace_id, name, state in WorkspaceVersion.objects.filter(
            workspace__company_key=current.key, is_current=True
        ).values_list("workspace_id", "name", "state")
    }
    for workspace in listed:
        editing = saved.lock_fresh(workspace, now)
        rows.append(
            {
                "id": workspace.pk,
                "name": workspace.name,
                "version": currents.get(workspace.pk, ("", False))[0],
                "has_tables": currents.get(workspace.pk, ("", False))[1],
                "versions": workspace.version_count,
                "changed": timezone.localtime(workspace.changed_at or workspace.created_at),
                "changed_by": workspace.changed_by or workspace.created_by,
                "editing": saved.editing_text(workspace) if editing else "",
                "editor": workspace.lock_by if editing else "",
                "url": open_url(workspace),
                "view_url": open_url(workspace, view=True),
                "ask_url": reverse("findata:workspace_ask", args=[workspace.pk]),
                "dashboards_url": reverse("findata:workspace_dashboards", args=[workspace.pk]),
                "can_change": access.can_change(request, access.WORKSPACE, workspace.pk),
                "access_url": access.access_url(request, access.WORKSPACE, workspace.pk),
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
        logger.info("New workspace refused: WORKSPACE_DIR is not set")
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
    if saved.lock_fresh(workspace) and not saved.holds(request, workspace):
        logger.info("Workspace %s delete refused: being edited", pk)
        messages.error(request, f"Can't delete it now: {saved.editing_text(workspace)}.")
        return redirect("findata:workspaces")
    saved.delete(request, workspace)
    messages.success(request, f"Deleted the workspace “{workspace.name}” and its saved data.")
    return redirect("findata:workspaces")


@require_POST
@company_required()
def workspace_done(request, pk: int):
    """Done editing: free the lock so someone else can edit, and stay on it to view."""
    workspace = _own(request, pk)
    if saved.release(request, workspace):
        messages.success(request, f"“{workspace.name}” is saved and free for others to edit.")
    return redirect(open_url(workspace, view=True))


# ---------- versions of an open workspace ----------


def _editor(request, workspace: Workspace, doing: str):
    """None when this browser may change the workspace now (it holds the edit lock);
    else a redirect back with the reason."""
    try:
        refused = saved.editor_refusal(request, workspace)
    except WorkspaceGone as error:
        refused = str(error)
    if refused:
        logger.info("Workspace %s: %s refused: %s", workspace.pk, doing, refused)
        messages.error(request, f"Can't {doing}: {refused}.")
        return redirect(open_url(workspace))
    return None


@require_POST
@company_required(upload=True)
def workspace_version_new(request, pk: int):
    """+ New version (e.g. "April"): same steps, rules and notes, new data."""
    workspace = _own(request, pk)
    if refused := _editor(request, workspace, "make a new version"):
        return refused
    name = " ".join(request.POST.get("name", "").split())
    problem = ""
    if not name:
        problem = "Give the version a name, e.g. “April”."
    elif len(name) > MAX_NAME:
        problem = f"Keep the name under {MAX_NAME} characters."
    elif workspace.versions.filter(name__iexact=name).exists():
        problem = f"“{workspace.name}” already has a version called “{name}”."
    if problem:
        logger.info("Workspace %s new version refused: %s", pk, problem)
        messages.error(request, problem)
        return redirect(open_url(workspace))
    try:
        version, told = saved.new_version(request, workspace, name)
    except WorkspaceGone as error:
        logger.info("Workspace %s new version refused: %s", pk, error)
        messages.error(request, str(error))
        return redirect(open_url(workspace))
    except (duckdb.Error, OSError):  # another server process holds the file
        logger.exception("Workspace %s new version: saved copy busy", pk)
        messages.error(request, saved.BUSY)
        return redirect(open_url(workspace))
    messages.success(
        request,
        f"Version “{version.name}” made, with the same steps, rules and notes. The one before "
        "is kept as it was (frozen).",
    )
    for line in told:
        messages.info(request, line)
    if version.state.get("waiting"):
        messages.warning(request, "Some tables are waiting for new data: add them below.")
        return redirect("findata:workspace_update", pk=workspace.pk)
    return redirect(open_url(workspace))


@require_POST
@company_required(upload=True)
def workspace_make_current(request, pk: int, number: int):
    workspace = _own(request, pk)
    version = get_object_or_404(WorkspaceVersion, workspace=workspace, number=number)
    if refused := _editor(request, workspace, "change the current version"):
        return refused
    if not version.is_current:
        saved.make_current(request, workspace, version)
        messages.success(
            request,
            f"“{version.name}” is the current version now: you can change it. The others are "
            "kept as they were.",
        )
    return redirect(open_url(workspace))


def _inputs(state: dict) -> list[dict]:
    """The current version's inputs for the Update page: loaded ones, then those waiting."""
    entries = [
        (recipe_table(state, entry), entry.get("rows"), entry.get("source_label", ""))
        for entry in state.get("tables", [])
    ]
    entries += [
        (table, None, table.get("file_name", ""))
        for table in state.get("waiting") or []
        if isinstance(table, dict)
    ]
    inputs, files = [], {}
    for index, (table, rows, label) in enumerate(entries):
        source = table.get("source") if isinstance(table.get("source"), dict) else None
        kind = source.get("type") if source else ""
        item = {
            "index": index,
            "name": table["name"],
            "table": table,
            "rows": rows,
            "waiting": rows is None,
            "icon": ICONS.get(kind, "📄"),
            "kind": kind,
            "from": describe(source) if source else label,
            "slots": secret_slots(source) if source else [],
            "file": None,
        }
        if kind in FILE_TYPES:
            group = files.setdefault(
                source["file_name"],
                {"number": len(files), "file_name": source["file_name"], "names": []},
            )
            group["names"].append(table["name"])
            group["waiting"] = group.get("waiting", False) or rows is None
            item["file"] = group
        inputs.append(item)
    return inputs


def _stamp(version: WorkspaceVersion) -> str:
    return f"{version.pk}:{version.saved_at.isoformat() if version.saved_at else ''}"


@require_http_methods(["GET", "POST"])
@company_required(upload=True)
def workspace_update(request, pk: int):
    """⟳ Update data: pick the inputs to read again (company data, a database, an API) and
    the new files; the steps and errors & flags run again on them."""
    workspace = _own(request, pk)
    if refused := _editor(request, workspace, "update the data"):
        return refused
    version = workspace.current
    inputs = _inputs(version.state or {})
    if request.method == "POST":
        if request.POST.get("stamp") != _stamp(version):
            logger.info("Workspace %s update refused: changed since the page opened", pk)
            messages.error(request, "The workspace changed since this page opened: look again.")
            return redirect("findata:workspace_update", pk=pk)
        chosen, files, problems = _chosen(request, inputs)
        if problems:
            for problem in problems:
                logger.info("Workspace %s update refused: %s", pk, problem)
                messages.error(request, problem)
        elif not chosen:
            messages.info(request, "Nothing to update: tick Refresh or add a new file.")
        else:
            try:
                summary, warnings = saved.update_data(request, workspace, version, chosen, files)
            except (saved.UpdateFailed, WorkspaceGone) as error:
                logger.info("Workspace %s update failed: %s", pk, error)
                messages.error(request, f"Nothing was changed: {error}")
            except (duckdb.Error, OSError):  # another server process holds the file
                logger.exception("Workspace %s update: saved copy busy", pk)
                messages.error(request, f"Nothing was changed: {saved.BUSY}")
            else:
                messages.success(request, f"Data updated. {summary}")
                for warning in warnings:
                    messages.warning(request, warning)
                return redirect(open_url(workspace))
        return redirect("findata:workspace_update", pk=pk)
    groups = {id(item["file"]): item["file"] for item in inputs if item["file"]}
    return render(
        request,
        "findata/workspace_update.html",
        {
            "base_template": conf.get("BASE_TEMPLATE"),
            "company": request.findata_company,
            "workspace": workspace,
            "version": version,
            "inputs": inputs,
            "files": list(groups.values()),
            "others": [item for item in inputs if not item["file"]],
            "stamp": _stamp(version),
            "back_url": open_url(workspace),
            "max_mb": core_conf.get("MAX_FILE_MB"),
        },
    )


def _chosen(request, inputs: list[dict]) -> tuple[list[dict], dict, list[str]]:
    """(recipe tables to read again, new files by saved file name, problems)."""
    chosen, files, problems = [], {}, []
    limit = core_conf.get("MAX_FILE_MB") * 1024 * 1024
    for item in inputs:
        group = item["file"]
        if group is not None:
            uploaded = request.FILES.get(f"file-{group['number']}")
            if uploaded is None:
                continue
            if uploaded.size > limit:
                problems.append(f"{uploaded.name} is over {core_conf.get('MAX_FILE_MB')} MB.")
                continue
            if group["file_name"] not in files:
                files[group["file_name"]] = (uploaded.name, uploaded.read())
            chosen.append(item["table"])
            continue
        if not item["kind"] or f"refresh-{item['index']}" not in request.POST:
            continue
        values = {
            slot: request.POST.get(f"secret-{item['index']}-{slot}", "")
            for slot, _ in item["slots"]
        }
        empty = [label for slot, label in item["slots"] if not values[slot].strip()]
        if empty and item["kind"] != "database":  # a database may have no password
            problems.append(
                f"“{item['name']}”: give {', '.join(empty)} (it is never saved), or untick Refresh."
            )
            continue
        chosen.append({**item["table"], "source": fill_secrets(item["table"]["source"], values)})
    return chosen, files, problems


@require_POST
@company_required(upload=True)
def workspace_undo(request, pk: int):
    """↶ Undo last update: the data from before it comes back."""
    workspace = _own(request, pk)
    if refused := _editor(request, workspace, "undo the update"):
        return refused
    try:
        saved.undo_update(request, workspace, workspace.current)
    except (saved.UpdateFailed, WorkspaceGone) as error:
        logger.info("Workspace %s undo refused: %s", pk, error)
        messages.error(request, str(error))
    except (duckdb.Error, OSError):  # another server process holds the file
        logger.exception("Workspace %s undo: saved copy busy", pk)
        messages.error(request, saved.BUSY)
    else:
        messages.success(request, "The data from before the last update is back.")
    return redirect(open_url(workspace))
