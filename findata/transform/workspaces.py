"""Saved workspaces: a host keeps Transform work (Phase 21). Optional hook:

    TRANSFORM_DATA = {"WORKSPACES": "myapp.transform_workspaces", ...}

The module gives:
    list_url(request) -> str                 the host's workspace list (the "own" space goes there)
    open_workspace(request, workspace_id, store) -> Opened   check the user may open it, fill `store` from
                                             the saved copy when it is new or out of date, and
                                             say whether this user edits or only reads
    save(request, workspace_id, store)       keep the store's work (after every change)
Raises WorkspaceGone (shown as it is) when the workspace can't be opened.

A page works on a workspace when its space is "w<id>" (state.space_of). This module wraps the
Transform views (urls.py): each request opens the workspace first; a change is refused while
read-only and saved right after it runs. Without the hook nothing changes.

It also turns a store into what is saved and back: the input tables go into a DuckDB file
(save_tables / load_tables); the steps, rules and notes are plain JSON (state_of / restore).
"""

import logging
import threading
import weakref
from dataclasses import dataclass, field
from functools import wraps
from importlib import import_module
from pathlib import Path

import duckdb
import pandas as pd
from django.contrib import messages
from django.http import HttpResponse
from django.shortcuts import redirect

from . import conf
from .downloads import recipe_column_notes, recipe_dict, recipe_relationships
from .engine.workspace import NamedFrame, name_key
from .inputs import blank_source
from .recipes import RecipeFailed, read
from .state import TransformStore, registry, space_of, workspace_id_of

logger = logging.getLogger(__name__)

# The views that change the work: refused while read-only, saved after they run.
CHANGES = frozenset(
    {
        "upload",
        "upload_load",
        "upload_fix",
        "db_load",
        "api_fetch",
        "company_load",
        "remove_table",
        "start_over",
        "step_save",
        "step_undo",
        "steps_clear",
        "ai_accept",
        "recipe_load",
        "recipe_open",
        "rule_save",
        "rule_remove",
        "column_note_save",
        "relationship_add",
        "relationship_remove",
    }
)
SAVED_ONLY = frozenset({"rule_ask"})  # keeps the Notes for AI; fine to try while read-only
_file_locks: dict[str, threading.Lock] = {}
_file_locks_guard = threading.Lock()


class WorkspaceGone(Exception):
    """The workspace can't be opened (deleted, another company's, …). Shown as it is."""


@dataclass
class Opened:
    """What the page shows about the open workspace."""

    id: int
    name: str
    version: str
    saved_at: object = None  # a datetime, or None before the first save
    read_only: str = ""  # why this user can't change it, e.g. "Priya is editing it since 10:40"
    viewing: bool = False  # opened with 👁 View: read-only by choice, no edit lock
    edit_url: str = ""  # "✏️ Switch to edit" (viewing, for someone who may edit)
    list_url: str = ""
    done_url: str = ""  # "Done editing": frees the lock (shown to the editor only)
    # Versions (all optional): [{"name": "March", "url": …, "current": False, "here": True}]
    versions: list = field(default_factory=list)
    frozen: bool = False  # an older version: read-only until "Make current"
    current_url: str = ""  # the current version's page (shown on a frozen one)
    new_version_url: str = ""  # POST name → a new version (editor only)
    update_url: str = ""  # the "Update data" page (editor of the current version only)
    undo_url: str = ""  # POST → put back the data from before the last update
    make_current_url: str = ""  # POST (on a frozen version, for someone who may edit)
    last_update: str = ""  # e.g. "Bank statement: 1,200 → 1,260 rows · Flags: 14 → 9"


def provider():
    """The host's module, or None when workspaces are off."""
    path = conf.get("WORKSPACES")
    return import_module(path) if path else None


def opened(request) -> Opened | None:
    """The workspace this request works on (set by `gate`), or None."""
    return getattr(request, "transform_workspace", None)


# ---------- each request ----------


def gate(view, name: str):
    """Wrap a Transform view: open the request's workspace, refuse a change while read-only,
    save after a change."""

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        hooks = provider()
        workspace_id = workspace_id_of(space_of(request))
        if hooks is None or workspace_id is None:
            return view(request, *args, **kwargs)
        store, _ = registry.for_request(request, create=True)
        try:
            info = hooks.open_workspace(request, workspace_id, store)
        except WorkspaceGone as error:
            logger.info("Workspace %s not opened: %s", workspace_id, error)
            messages.error(request, str(error))
            return _go(request, hooks.list_url(request))
        request.transform_workspace = info
        changes = request.method == "POST" and name in CHANGES
        if changes and info.read_only:
            logger.info("Change %s refused: workspace %s is read-only", name, workspace_id)
            messages.error(request, f"Read-only: {info.read_only}. Nothing was changed.")
            return _go(request, request.get_full_path() if name == "home" else _home(request))
        response = view(request, *args, **kwargs)
        if request.method == "POST" and (changes or name in SAVED_ONLY) and not info.read_only:
            try:
                hooks.save(request, workspace_id, store)
            except WorkspaceGone as error:
                logger.warning("Workspace %s not saved: %s", workspace_id, error)
                messages.error(request, f"Not saved: {error}")
            except Exception:  # the disk or the database: say so, keep the work in memory
                logger.exception("Workspace %s could not be saved", workspace_id)
                messages.error(
                    request,
                    "Your change could not be saved (the server's disk or database). It is "
                    "kept on the page for now; try again in a minute.",
                )
        return response

    return wrapper


def _home(request) -> str:
    from .state import home_url

    return home_url(request)


def _go(request, url: str) -> HttpResponse:
    if request.headers.get("HX-Request"):
        response = HttpResponse(status=204)
        response["HX-Redirect"] = url
        return response
    return redirect(url)


# ---------- the saved form of a store ----------


def state_of(store: TransformStore, tables: list[dict]) -> dict:
    """The JSON part of a saved version: input tables (where each lives in the file and how it
    was read, secrets left out), the inputs still waiting for data (a new version's empty
    slots, as recipe tables), steps, rules and Notes for AI."""
    with store.lock:
        recipe = recipe_dict(store, keep_secrets=False, outputs=[])
        expected = {name_key(table.name) for table in store.recipe_tables}
        loaded = {name_key(name) for name in store.uploads}
        waiting = [
            table
            for table in getattr(store, "workspace_waiting", [])
            if name_key(table["name"]) in expected and name_key(table["name"]) not in loaded
        ]
        return {
            "tables": tables,
            "waiting": waiting,
            "recipe": {key: value for key, value in recipe.items() if key not in ("rules",)},
            "rules": [dict(rule) for rule in store.rules],
            "rule_notes": dict(store.rule_notes),
        }


def restore(store: TransformStore, frames: dict[str, pd.DataFrame], state: dict) -> None:
    """Fill the store from a saved version (what `state_of` and `save_tables` wrote). Inputs
    still waiting for data are listed on the page ("This recipe needs these tables")."""
    steps, expected = [], []
    waiting = [table for table in state.get("waiting") or [] if isinstance(table, dict)]
    if state.get("recipe", {}).get("steps") or waiting:
        try:
            pipeline = read({**state.get("recipe", {}), "tables": waiting, "outputs": []})
            steps, expected = pipeline.steps, pipeline.tables
        except RecipeFailed:
            logger.exception("Saved steps can't be read; the tables open without them")
    with store.lock:
        store.uploads = {
            entry["name"]: NamedFrame(
                name=entry["name"],
                frame=frames[entry["table"]],
                origin="upload",
                source_label=entry.get("source_label", ""),
                input_source=entry.get("input_source"),
            )
            for entry in state.get("tables", [])
            if entry.get("table") in frames
        }
        store.steps = steps
        store.rules = [dict(rule) for rule in state.get("rules", []) if isinstance(rule, dict)]
        store.rule_notes = dict(state.get("rule_notes", {}))
        store.column_notes = recipe_column_notes(state.get("recipe"))
        store.relationships = recipe_relationships(state.get("recipe"))
        store.recipe_tables, store.host = list(expected), None
        store.workspace_waiting = waiting
        store.ai_proposal = None
        store.forget_pending()
        store.forget_staged()
        store._run()


def lock_for(path: Path) -> threading.Lock:
    with _file_locks_guard:
        return _file_locks.setdefault(str(path), threading.Lock())


def save_tables(path: Path, store: TransformStore, saved: dict) -> list[dict]:
    """Write the store's input tables into the DuckDB file at `path`; only tables changed since
    the last save (`saved`: table → a weak reference to the frame written, updated here; not
    id(), which Python reuses once a frame is freed). Returns the table list for `state_of`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with store.lock:
        uploads = list(store.uploads.values())
    entries, keep = [], set()
    with lock_for(path), duckdb.connect(str(path)) as duck:
        names = {
            row[0] for row in duck.execute("SELECT table_name FROM duckdb_tables()").fetchall()
        }
        for number, table in enumerate(uploads, start=1):
            stored = f"t{number}"
            keep.add(stored)
            written = saved.get(stored)
            if written is None or written() is not table.frame or stored not in names:
                _write_table(duck, stored, table)
                saved[stored] = weakref.ref(table.frame)
            entries.append(
                {
                    "name": table.name,
                    "table": stored,
                    "source_label": table.source_label,
                    "input_source": blank_source(table.input_source)
                    if isinstance(table.input_source, dict)
                    else None,
                    "rows": len(table.frame),
                }
            )
        for gone in names - keep:
            duck.execute(f'DROP TABLE "{gone}"')
            saved.pop(gone, None)
        duck.execute("CHECKPOINT")
    return entries


def _write_table(duck, stored: str, table: NamedFrame) -> None:
    frame = table.frame
    try:
        duck.register("incoming", frame)
        duck.execute(f'CREATE OR REPLACE TABLE "{stored}" AS SELECT * FROM incoming')
    except duckdb.Error as error:  # e.g. a column of numbers and words mixed: keep it as text
        logger.warning("Table %r saved with mixed columns as text: %s", table.name, error)
        mixed = frame.copy()
        for column in mixed.columns[mixed.dtypes == object]:
            mixed[column] = mixed[column].map(lambda value: None if pd.isna(value) else str(value))
        duck.register("incoming", mixed)
        duck.execute(f'CREATE OR REPLACE TABLE "{stored}" AS SELECT * FROM incoming')
    finally:
        duck.unregister("incoming")


def load_tables(path: Path, state: dict) -> dict[str, pd.DataFrame]:
    """The saved input tables (stored name → rows). A missing file gives none."""
    if not path.exists():
        return {}
    wanted = [entry["table"] for entry in state.get("tables", []) if entry.get("table")]
    with lock_for(path), duckdb.connect(str(path), read_only=True) as duck:
        held = {row[0] for row in duck.execute("SELECT table_name FROM duckdb_tables()").fetchall()}
        return {name: duck.table(name).df() for name in wanted if name in held}


def counts_of(store: TransformStore) -> dict:
    """{"errors": 2, "flags": 14}: rows the Errors & Flags rules find now."""
    from . import rules

    found = {"errors": 0, "flags": 0}
    for result in rules.run_all(store):
        found["errors" if result.rule["kind"] == rules.ERROR else "flags"] += result.count
    return found


def recipe_table(state: dict, entry: dict) -> dict:
    """A saved input as a recipe table ({"name", "file_name", "columns", "source"}), for
    reading it again (inputs.read_inputs). Its columns come from the saved recipe."""
    known = next(
        (
            table
            for table in state.get("recipe", {}).get("tables") or []
            if name_key(table.get("name", "")) == name_key(entry["name"])
        ),
        {},
    )
    return {
        "name": entry["name"],
        "file_name": known.get("file_name", ""),
        "sheet_name": known.get("sheet_name"),
        "columns": known.get("columns", []),
        "source": entry.get("input_source") or known.get("source"),
    }
