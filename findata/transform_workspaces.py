"""Saved Transform workspaces of a company (Phase 21), the hook of TRANSFORM_DATA["WORKSPACES"].

A workspace ("Bank recon") has versions; each version's input tables are one DuckDB file under
FINDATA["WORKSPACE_DIR"] (co_acme/ws12/v1.duckdb), its steps, rules and notes are JSON in
WorkspaceVersion.state. Transform keeps working in memory; every change is saved right after
it runs (findata.transform.workspaces.gate).

One person edits at a time: the lock is the editor's browser (a hash of its session) and the
time of their last click. After LOCK_MINUTES without a click anyone allowed to upload can take
it. Everyone else, and view-only users, read.
"""

import hashlib
import logging
import shutil
from datetime import timedelta
from pathlib import Path

from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format

from . import company as companies
from . import conf
from .models import Workspace, WorkspaceVersion
from .transform.workspaces import Opened, WorkspaceGone, load_tables, restore, save_tables, state_of

logger = logging.getLogger(__name__)

LOCK_MINUTES = 30
TOUCH_SECONDS = 30  # the lock's time is written at most this often
NOT_SET_UP = (
    "Workspaces are not set up on this server: ask the administrator to set "
    "FINDATA['WORKSPACE_DIR'] (a folder for the saved tables)."
)


def folder() -> Path | None:
    """WORKSPACE_DIR, or None when it is not set."""
    value = conf.get("WORKSPACE_DIR")
    return Path(value) if value else None


def workspace_folder(workspace: Workspace) -> Path:
    base = folder()
    if base is None:
        raise WorkspaceGone(NOT_SET_UP)
    return base / companies.schema_for(workspace.company_key) / f"ws{workspace.pk}"


def version_file(version: WorkspaceVersion) -> Path:
    return workspace_folder(version.workspace) / f"v{version.number}.duckdb"


def user_name(request) -> str:
    user = getattr(request, "user", None)
    name = user.get_username() if user is not None and user.is_authenticated else ""
    return name or "Someone"


def browser_of(request) -> str:
    """This browser, for the lock: a hash of its session key (the key itself is never saved)."""
    if not request.session.session_key:
        request.session.save()
    return hashlib.sha256(request.session.session_key.encode()).hexdigest()[:32]


def lock_fresh(workspace: Workspace, now=None) -> bool:
    now = now or timezone.now()
    return bool(
        workspace.lock_session
        and workspace.lock_at
        and now - workspace.lock_at < timedelta(minutes=LOCK_MINUTES)
    )


def editing_text(workspace: Workspace) -> str:
    """ "Priya is editing it (last click 10:40)"."""
    when = date_format(timezone.localtime(workspace.lock_at), "H:i")
    return f"{workspace.lock_by or 'Someone'} is editing it (last click {when})"


# ---------- the hook ----------


def list_url(request) -> str:
    return reverse("findata:workspaces")


def _workspace(request, workspace_id: int) -> Workspace:
    company = companies.current_company(request)
    if company is None:
        raise WorkspaceGone("Pick a company first.")
    found = Workspace.objects.filter(pk=workspace_id, company_key=company.key).first()
    if found is None:
        raise WorkspaceGone(f"This workspace is not in {company.name} (it may have been deleted).")
    if folder() is None:
        raise WorkspaceGone(NOT_SET_UP)
    return found


def open_workspace(request, workspace_id: int, store) -> Opened:
    """Check the user may open it, take or keep the edit lock, and fill the store from the saved
    copy when it is new here or someone saved since."""
    workspace = _workspace(request, workspace_id)
    read_only = _lock(request, workspace)
    version = workspace.current
    if version is None:  # a workspace always has one; repair rather than fail
        version = WorkspaceVersion.objects.create(workspace=workspace)
        logger.warning("Workspace %s had no version; made one", workspace.pk)
    stamp = (version.pk, version.saved_at)
    if getattr(store, "workspace_stamp", None) != stamp:
        frames = load_tables(version_file(version), version.state)
        restore(store, frames, version.state)
        store.workspace_saved = {name: id(frame) for name, frame in frames.items()}
        store.workspace_stamp = stamp
        logger.info("Workspace %s (%s) opened from its saved copy", workspace.pk, version.name)
    return Opened(
        id=workspace.pk,
        name=workspace.name,
        version=version.name,
        saved_at=version.saved_at,
        read_only=read_only,
        list_url=list_url(request),
        done_url="" if read_only else reverse("findata:workspace_done", args=[workspace.pk]),
    )


def _lock(request, workspace: Workspace) -> str:
    """Take or keep the lock when allowed; else say why the user only reads ("" = edits)."""
    if not companies.can_upload(request):
        return "you can look at this company's work but not change it"
    mine, now = browser_of(request), timezone.now()
    with transaction.atomic():
        held = Workspace.objects.select_for_update().get(pk=workspace.pk)
        if held.lock_session != mine and lock_fresh(held, now):
            workspace.lock_by, workspace.lock_at = held.lock_by, held.lock_at
            return editing_text(held)
        stale = held.lock_at is None or now - held.lock_at > timedelta(seconds=TOUCH_SECONDS)
        if held.lock_session != mine or stale:
            if held.lock_session != mine:
                logger.info("%s took the lock of workspace %s", user_name(request), held.pk)
            Workspace.objects.filter(pk=held.pk).update(
                lock_session=mine, lock_by=user_name(request), lock_at=now
            )
    return ""


def save(request, workspace_id: int, store) -> None:
    """Keep the store's work in the current version (tables changed since the last save, then
    steps, rules and notes). Refused when someone else holds the lock now."""
    workspace = _workspace(request, workspace_id)
    if _lock(request, workspace):
        raise WorkspaceGone(editing_text(workspace))
    version = workspace.current
    saved = getattr(store, "workspace_saved", None)
    if saved is None:
        saved = store.workspace_saved = {}
    tables = save_tables(version_file(version), store, saved)
    version.state = state_of(store, tables)
    version.saved_at = timezone.now()
    version.save(update_fields=["state", "saved_at"])
    Workspace.objects.filter(pk=workspace.pk).update(
        changed_at=version.saved_at, changed_by=user_name(request)
    )
    store.workspace_stamp = (version.pk, version.saved_at)
    logger.info("Workspace %s saved (%s tables)", workspace.pk, len(tables))


# ---------- for the list page ----------


def create(request, company_key: str, name: str) -> Workspace:
    workspace = Workspace.objects.create(
        company_key=company_key, name=name, created_by=user_name(request)
    )
    WorkspaceVersion.objects.create(workspace=workspace)
    logger.info("Workspace %s %r made by %s", workspace.pk, name, user_name(request))
    return workspace


def delete(request, workspace: Workspace) -> None:
    """The workspace, its versions and its files."""
    place = workspace_folder(workspace)
    pk, name = workspace.pk, workspace.name
    workspace.delete()
    shutil.rmtree(place, ignore_errors=True)
    from .transform.state import SESSION_KEY, registry

    registry.discard(request.session.pop(f"{SESSION_KEY}:w{pk}", None))
    logger.info("Workspace %s %r deleted by %s", pk, name, user_name(request))


def release(request, workspace: Workspace) -> bool:
    """Done editing: free the lock when this browser holds it."""
    freed = Workspace.objects.filter(pk=workspace.pk, lock_session=browser_of(request)).update(
        lock_session="", lock_by="", lock_at=None
    )
    return bool(freed)
