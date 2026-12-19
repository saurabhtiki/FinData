"""Saved Transform workspaces of a company (Phase 21), the hook of TRANSFORM_DATA["WORKSPACES"].

A workspace ("Bank recon") has versions; each version's input tables are one DuckDB file under
FINDATA["WORKSPACE_DIR"] (co_acme/ws12/v1.duckdb), its steps, rules and notes are JSON in
WorkspaceVersion.state. Transform keeps working in memory; every change is saved right after
it runs (findata.transform.workspaces.gate).

One person edits at a time: the lock is the editor's browser (a hash of its session) and the
time of their last click. After LOCK_MINUTES without a click anyone allowed to upload can take
it. Everyone else, and view-only users, read.

Versions: one is current (editable); older ones are frozen (read-only) until "Make current".
"+ New version" copies the steps, rules and notes with every input waiting for new data (company
data, and web APIs that need no key, fill themselves). "Update data" reads chosen inputs again
the way they were read; the data before it stays in v1.undo.duckdb for "Undo last update".
"""

import hashlib
import logging
import os
import re
import shutil
import weakref
from datetime import timedelta
from pathlib import Path

import duckdb
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format

from . import access, conf
from . import company as companies
from .core.loading import UploadRejected
from .core.store import ServerBusy
from .models import Workspace, WorkspaceVersion
from .transform.engine.workspace import NamedFrame, name_key
from .transform.inputs import FILE_TYPES, InputFailed, read_inputs, secret_slots
from .transform.recipes import RecipeFailed
from .transform.state import TransformStore, is_view_space, space_of, version_number_of
from .transform.workspaces import (
    Opened,
    WorkspaceGone,
    counts_of,
    load_tables,
    lock_for,
    recipe_table,
    restore,
    save_tables,
    state_of,
)

logger = logging.getLogger(__name__)

BUSY = (
    "The saved copy is busy just now (it may be being saved by someone else). Try again in a "
    "moment."
)
LOCK_MINUTES = 30
FROZEN = "this is an older version, kept as it was (make it current to change it)"
VIEWING = "you opened it to view"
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


def undo_file(version: WorkspaceVersion) -> Path:
    """The data from before the last "Update data" (one level)."""
    return workspace_folder(version.workspace) / f"v{version.number}.undo.duckdb"


class UpdateFailed(Exception):
    """New data could not be read or kept. Shown as it is; nothing was changed."""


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


def holds(request, workspace: Workspace) -> bool:
    """This browser holds the lock, or the same signed-in user does from an older session
    (a new login changes the session key: the user must not be locked out by themselves)."""
    if workspace.lock_session and workspace.lock_session == browser_of(request):
        return True
    user = getattr(request, "user", None)
    return bool(
        user is not None
        and user.is_authenticated
        and workspace.lock_by
        and workspace.lock_by == user.get_username()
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
    if found is not None and not access.can_view(request, access.WORKSPACE, found.pk):
        logger.warning("%s has no access to workspace %s", request.user, found.pk)
        found = None  # said like a deleted one: the name stays hidden (Phase 39)
    if found is None:
        raise WorkspaceGone(f"This workspace is not in {company.name} (it may have been deleted).")
    if folder() is None:
        raise WorkspaceGone(NOT_SET_UP)
    return found


def open_workspace(request, workspace_id: int, store) -> Opened:
    """Check the user may open it, take or keep the edit lock (current version only), and fill
    the store from the saved copy when it is new here or someone saved since."""
    workspace = _workspace(request, workspace_id)
    current = workspace.current
    if current is None:  # a workspace always has one; repair rather than fail
        current = WorkspaceVersion.objects.create(workspace=workspace)
        logger.warning("Workspace %s had no version; made one", workspace.pk)
    number = version_number_of(space_of(request))
    version = current if number is None else workspace.versions.filter(number=number).first()
    if version is None:
        raise WorkspaceGone(f"“{workspace.name}” has no version {number} any more.")
    frozen = not version.is_current
    viewing = not frozen and is_view_space(space_of(request))
    if frozen:
        read_only = FROZEN
    elif viewing:  # 👁 View: never takes the edit lock
        read_only = VIEWING
    else:
        read_only = _lock(request, workspace)
    stamp = (version.pk, version.saved_at)
    if getattr(store, "workspace_stamp", None) != stamp:
        from .transform.state import registry

        try:
            registry.check_capacity()  # the tables are about to come into memory
            frames = load_tables(version_file(version), version.state)
        except ServerBusy as error:
            raise WorkspaceGone(str(error)) from error
        except (duckdb.Error, OSError) as error:
            logger.exception("Workspace %s: saved copy not read", workspace.pk)
            raise WorkspaceGone(BUSY) from error
        restore(store, frames, version.state)
        store.workspace_saved = {name: weakref.ref(frame) for name, frame in frames.items()}
        store.workspace_stamp = stamp
        logger.info("Workspace %s (%s) opened from its saved copy", workspace.pk, version.name)
    edits = not read_only
    may_edit = access.can_change(request, access.WORKSPACE, workspace.pk)
    return Opened(
        id=workspace.pk,
        name=workspace.name,
        version=version.name,
        saved_at=version.saved_at,
        read_only=read_only,
        viewing=viewing,
        edit_url=open_url(workspace) if viewing and may_edit else "",
        list_url=list_url(request),
        done_url=reverse("findata:workspace_done", args=[workspace.pk]) if edits else "",
        versions=[
            {
                "name": each.name,
                "url": open_url(workspace, None if each.is_current else each.number, viewing),
                "current": each.is_current,
                "here": each.pk == version.pk,
                "created_at": each.created_at,
            }
            for each in workspace.versions.all()
        ],
        frozen=frozen,
        current_url=open_url(workspace, view=True) if frozen else "",
        new_version_url=_url("workspace_version_new", workspace) if edits else "",
        update_url=_url("workspace_update", workspace) if edits else "",
        undo_url=_url("workspace_undo", workspace) if edits and version.undo_state else "",
        make_current_url=(
            reverse("findata:workspace_make_current", args=[workspace.pk, version.number])
            if frozen and may_edit
            else ""
        ),
        last_update=version.last_update if edits else "",
    )


def open_url(workspace: Workspace, number: int | None = None, view: bool = False) -> str:
    """Transform on the workspace: its current version (to edit, or with `view` to look only),
    or version `number` (frozen)."""
    from urllib.parse import urlencode

    from .transform.state import VIEW_MARK

    mark = f"v{number}" if number else (VIEW_MARK if view else "")
    space = f"w{workspace.pk}{mark}"
    return f"{reverse('transform_data:home')}?{urlencode({'space': space})}"


def _url(name: str, workspace: Workspace) -> str:
    return reverse(f"findata:{name}", args=[workspace.pk])


def _lock(request, workspace: Workspace) -> str:
    """Take or keep the lock when allowed; else say why the user only reads ("" = edits)."""
    if not access.can_change(request, access.WORKSPACE, workspace.pk):
        return "you can look at this workspace but not change it"
    mine, now = browser_of(request), timezone.now()
    with transaction.atomic():
        held = Workspace.objects.select_for_update().get(pk=workspace.pk)
        if not holds(request, held) and lock_fresh(held, now):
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
    place = workspace_folder(workspace) if folder() is not None else None
    pk, name = workspace.pk, workspace.name
    workspace.delete()
    if place is not None:
        shutil.rmtree(place, ignore_errors=True)
    from .transform.state import SESSION_KEY, registry

    spaces = re.compile(rf"^{SESSION_KEY}:(w{pk}(v\d+)?|ask{pk})$")  # its tabs and Ask AI chat
    for key in [key for key in list(request.session.keys()) if spaces.match(key)]:
        registry.discard(request.session.pop(key, None))
    logger.info("Workspace %s %r deleted by %s", pk, name, user_name(request))


def editor_refusal(request, workspace: Workspace) -> str:
    """ "" when this browser may change the workspace now (it takes the lock); else why not."""
    return _lock(request, workspace)


def new_version(request, workspace: Workspace, name: str) -> tuple[WorkspaceVersion, list[str]]:
    """A new current version: the same steps, rules and notes, each input waiting for data.
    Company data and keyless web APIs are read at once. Returns it and what to tell the user."""
    current = workspace.current
    state = (current.state if current else None) or {}
    waiting = [recipe_table(state, entry) for entry in state.get("tables", [])]
    waiting += [table for table in state.get("waiting") or [] if isinstance(table, dict)]
    fresh = {
        "tables": [],
        "waiting": waiting,
        "recipe": {**state.get("recipe", {}), "tables": []},
        "rules": state.get("rules", []),
        "rule_notes": state.get("rule_notes", {}),
    }
    with transaction.atomic():
        last = workspace.versions.order_by("-number").values_list("number", flat=True).first()
        workspace.versions.update(is_current=False)
        version = WorkspaceVersion.objects.create(
            workspace=workspace,
            number=(last or 0) + 1,
            name=name,
            is_current=True,
            state=fresh,
            saved_at=timezone.now(),
        )
    logger.info("Workspace %s: version %r made by %s", workspace.pk, name, user_name(request))
    told = []
    by_itself = [
        table
        for table in waiting
        if (table.get("source") or {}).get("type") in ("company", "api")
        and not secret_slots(table["source"])
    ]
    if by_itself:
        try:
            summary, warnings = update_data(request, workspace, version, by_itself, {}, undo=False)
        except UpdateFailed as error:
            told.append(f"Not filled by itself: {error} Use ⟳ Update data.")
        else:
            told += [f"Filled by itself: {summary}", *warnings]
    return version, told


def make_current(request, workspace: Workspace, version: WorkspaceVersion) -> None:
    with transaction.atomic():
        workspace.versions.update(is_current=False)
        WorkspaceVersion.objects.filter(pk=version.pk).update(is_current=True)
    Workspace.objects.filter(pk=workspace.pk).update(
        changed_at=timezone.now(), changed_by=user_name(request)
    )
    logger.info(
        "Workspace %s: %r made current by %s", workspace.pk, version.name, user_name(request)
    )


def update_data(
    request,
    workspace: Workspace,
    version: WorkspaceVersion,
    tables: list[dict],
    files: dict[str, tuple[str, bytes]],
    undo: bool = True,
) -> tuple[str, list[str]]:
    """Read `tables` (recipe tables, secrets filled in) again, put them in the version, run
    the steps and rules again and save. Returns the summary ("Bank statement: 1,200 → 1,260
    rows · Flags: 14 → 9") and warnings. undo: keep the data before it for "Undo last update".
    Raises UpdateFailed (nothing changed) when an input can't be read."""
    state = version.state or {}
    path = version_file(version)
    recipe = {**state.get("recipe", {}), "tables": tables, "steps": [], "outputs": []}
    reader, work = TransformStore(), TransformStore()
    try:
        try:
            result = read_inputs(reader, recipe, files, request)
        except (InputFailed, RecipeFailed, UploadRejected) as error:
            logger.info("Workspace %s update refused: %s", workspace.pk, error)
            raise UpdateFailed(str(error)) from error
        restore(work, load_tables(path, state), state)
        before = counts_of(work)
        rows_before = {name_key(n): len(t.frame) for n, t in work.uploads.items()}
        with work.lock:
            for name, frame in result.tables.items():
                held = next((n for n in work.uploads if name_key(n) == name_key(name)), None)
                table = next(t for t in tables if name_key(t["name"]) == name_key(name))
                source = result.sources[name]
                label = _label(table, source, files, work.uploads[held] if held else None)
                work.uploads[held or name] = NamedFrame(
                    name=held or name,
                    frame=frame,
                    origin="upload",
                    source_label=label,
                    input_source=source,
                )
            work._run()
        after = counts_of(work)
        parts = [
            f"{name}: {_rows(rows_before.get(name_key(name)))} → {len(frame):,} rows"
            for name, frame in result.tables.items()
        ]
        if work.rules:
            parts += [
                f"{label}: {before[key]:,} → {after[key]:,}"
                for key, label in (("errors", "Errors"), ("flags", "Flags"))
            ]
        summary = " · ".join(parts)
        warnings = [*result.problems, *result.notes]
        if work.failed is not None:
            warnings.append(f"Step {work.failed.index + 1} stops now: {work.failed.message}")
        if undo:
            undo_path = undo_file(version)
            with lock_for(path):
                if path.exists():
                    shutil.copyfile(path, undo_path)
                else:
                    undo_path.unlink(missing_ok=True)
        saved = save_tables(path, work, {})
        version.undo_state = state if undo else None
        version.last_update = summary[:500]
        version.state = state_of(work, saved)
        version.saved_at = timezone.now()
        version.save(update_fields=["state", "saved_at", "undo_state", "last_update"])
    finally:
        reader.close()
        work.close()
    Workspace.objects.filter(pk=workspace.pk).update(
        changed_at=version.saved_at, changed_by=user_name(request)
    )
    logger.info("Workspace %s (%s) updated: %s", workspace.pk, version.name, summary)
    return summary, warnings


def _rows(count: int | None) -> str:
    return "waiting" if count is None else f"{count:,}"


def _label(table: dict, source: dict, files: dict, held) -> str:
    """The table's "from …" label: a file's new name; else what it had."""
    if source.get("type") in FILE_TYPES and source.get("file_name") in files:
        new_name = files[source["file_name"]][0]
        part = source.get("part") or source.get("table") or ""
        return f"{new_name} - {part}" if part else new_name
    if held is not None:
        return held.source_label
    return table.get("file_name") or table["name"]


def undo_update(request, workspace: Workspace, version: WorkspaceVersion) -> None:
    """Put back the data from before the last update. Steps, rules and notes stay as now."""
    old = version.undo_state
    if not old:
        raise UpdateFailed("There is no update to undo.")
    path, undo_path = version_file(version), undo_file(version)
    with lock_for(path):
        if undo_path.exists():
            os.replace(undo_path, path)
        else:  # there was no data before the update
            path.unlink(missing_ok=True)
    version.state = {
        **(version.state or {}),
        "tables": old.get("tables", []),
        "waiting": old.get("waiting", []),
    }
    version.undo_state = None
    version.last_update = ""
    version.saved_at = timezone.now()
    version.save(update_fields=["state", "saved_at", "undo_state", "last_update"])
    Workspace.objects.filter(pk=workspace.pk).update(
        changed_at=version.saved_at, changed_by=user_name(request)
    )
    logger.info("Workspace %s (%s): last update undone", workspace.pk, version.name)


def release(request, workspace: Workspace) -> bool:
    """Done editing: free the lock when this browser holds it."""
    held = Workspace.objects.filter(pk=workspace.pk).first()
    if held is None or not held.lock_session or not holds(request, held):
        return False
    Workspace.objects.filter(pk=workspace.pk).update(lock_session="", lock_by="", lock_at=None)
    return True
