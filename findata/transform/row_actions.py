"""Actions ▾ on a saved workspace (Phase 41): tick rows of its table, or of its Errors & flags,
on the current version, and send a copy of them to the host's page (findata/actions.py).

Example: on "Margin check" (v4), Ravi ticks rows 3 and 37 of the table "Result" and picks
Actions ▾ → Send for approval. The host's page opens with ?pick=…; read_pick gives
source "workspace", the rows (label "3", "37") and their values. No badge follows: workspace
rows are numbered and change on every re-run, so the pick is only a copy.

The page carries the workspace's stamp (its version and last save). If someone saved or
re-ran it since the page loaded, the rows on screen may not be the rows in memory any more:
the send is refused and the person ticks again.
"""

import logging
import math

from django.http import QueryDict
from django.shortcuts import redirect
from django.views.decorators.http import require_POST

from .. import actions
from ..models import RowPick, Workspace
from ..row_action_views import _problem
from . import conf, workspaces
from . import rules as transform_rules
from .state import TransformStore, registry

logger = logging.getLogger(__name__)

SCREENS = (RowPick.WS_TABLE, RowPick.WS_FINDINGS)
CHANGED = "The workspace changed since this page loaded (it was saved or re-run). Reload the page and tick the rows again."
NOT_HERE = "Rows can be sent only from a saved workspace's current version. Open it and tick the rows again."


def _workspace(request) -> Workspace | None:
    """The saved workspace this request works on, when it is its current version (an older,
    frozen one has no Actions menu). The gate already checked company and access."""
    opened = workspaces.opened(request)
    if opened is None or opened.frozen:
        return None
    return Workspace.objects.filter(pk=opened.id).first()


def stamp_of(store: TransformStore | None) -> str:
    """The version and last save the store was filled from, and which tables and rules it
    holds now (both are replaced on every change, never changed in place), as text. A change
    whose save failed still changes the stamp."""
    stamp = getattr(store, "workspace_stamp", None)
    if not stamp:
        return ""
    version_id, saved_at = stamp
    saved = saved_at.isoformat() if saved_at else ""
    return f"{version_id}:{saved}:{id(store.result):x}:{id(store.rules):x}"


def menu(request, store: TransformStore | None, screen: str) -> dict:
    """What a workspace table needs for its tick boxes and Actions ▾ ({} = none here)."""
    workspace = _workspace(request) if store is not None else None
    found = actions.workspace_available(request, workspace, screen) if workspace else []
    if not found:
        return {}
    return {
        "row_actions": found,
        "max_pick": actions.MAX_ROWS,
        "pick_screen": screen,
        "pick_stamp": stamp_of(store),
    }


def _unique(names) -> list[str]:
    """Column names, each once: a second "Amount" becomes "Amount (2)"."""
    seen: dict[str, int] = {}
    found = []
    for name in (str(name) for name in names):
        seen[name] = seen.get(name, 0) + 1
        found.append(name if seen[name] == 1 else f"{name} ({seen[name]})")
    return found


def _stored(value):
    """A cell as the pick keeps it: infinity can't go into the database's JSON, so it is text."""
    return str(value) if isinstance(value, float) and not math.isfinite(value) else value


def _numbers(request) -> list[str]:
    return list(dict.fromkeys(request.POST.getlist("rows")))


def _table_rows(request, store: TransformStore) -> tuple[str, list, list[dict]]:
    """(table, columns, entries) for rows ticked on the table (or all that match its filters).
    Only the rows on screen can be sent: the first PREVIEW_ROWS."""
    from .views import _plain, _preview_table

    current = store.table(request.POST.get("table", ""))
    if current is None:
        raise actions.RowActionError("That table is gone. Reload the page and tick again.")
    frame = current.frame.head(conf.get("PREVIEW_ROWS"))
    if request.POST.get("all") == "1":
        params = QueryDict(request.POST.get("filters", ""))
        numbers = [row["tick"] for row in _preview_table(request, current, params).ordered]
    else:
        numbers = [int(text) for text in _numbers(request) if text.isdigit()]
        numbers = [number for number in numbers if 1 <= number <= len(frame)]
    if len(numbers) > actions.MAX_ROWS:
        raise actions.RowActionError(
            f"More than {actions.MAX_ROWS:,} rows match. Narrow the filter and try again."
        )
    names = _unique(frame.columns)
    entries = [
        {
            "key": None,
            "label": str(number),
            "values": {
                name: _stored(_plain(value))
                for name, value in zip(names, frame.iloc[number - 1].tolist(), strict=True)
            },
            "finding": None,
        }
        for number in numbers
    ]
    return current.name, [[name, name] for name in names], entries


def _finding_rows(request, store: TransformStore) -> tuple[str, list, list[dict]]:
    """(table, columns, entries) for rows ticked on Errors & flags: "All found rows" or one
    rule's rows (or all that match the table's filters). The rules run again now."""
    from .rule_views import _all_table, _rule_table

    results = transform_rules.run_all(store)
    found = {}  # "a1b2…:37" -> (rule, row key, what the rule found)
    for result in results:
        for key, values in result.rows():
            found[f"{result.rule['id']}:{key}"] = (result.rule, key, values)
    if request.POST.get("all") == "1":
        params = QueryDict(request.POST.get("filters", ""))
        picked = next((r for r in results if r.rule["id"] == request.POST.get("rule", "")), None)
        if request.POST.get("view") != "rule":
            table = _all_table(request, results, params)
        elif picked is not None:
            table = _rule_table(request, store, picked, params)
        else:
            raise actions.RowActionError("That rule is gone. Reload the page and tick again.")
        ids = [row["tick"] for row in table.ordered if row.get("tick")]
    else:
        ids = _numbers(request)
    chosen = [found[tick] for tick in ids if tick in found]
    if len(chosen) > actions.MAX_ROWS:
        raise actions.RowActionError(
            f"More than {actions.MAX_ROWS:,} rows match. Narrow the filter and try again."
        )
    tables = list(dict.fromkeys(rule["table"] for rule, _, _ in chosen))
    columns: list[str] = []  # the rows' own (the rule's copy names each column once)
    entries = []
    for rule, key, values in chosen:
        row_data = dict(values.get("row_data") or {})
        columns += [name for name in row_data if name not in columns]
        entries.append(
            {
                "key": None,
                "label": key,
                "values": row_data,
                "finding": {
                    "id": f"{rule['id']}:{key}",
                    "rule": rule["name"],
                    "kind": rule["kind"],
                    "table": rule["table"],
                    "message": values["message"],
                    "details": values["details"],
                    "amount": values["amount"],
                },
            }
        )
    return (tables[0] if len(tables) == 1 else ""), [[name, name] for name in columns], entries


@require_POST
def send(request):
    """POST from a workspace's Actions ▾ (opens in a new tab): a copy of the ticked rows goes
    to the host's page with ?pick=…"""
    workspace = _workspace(request)
    if workspace is None:
        logger.warning("%s sent workspace rows outside a current version", request.user)
        return _problem(request, NOT_HERE, 403)
    screen = request.POST.get("screen", "")
    screen = screen if screen in SCREENS else RowPick.WS_TABLE
    wanted = request.POST.get("action", "")
    action = next(
        (a for a in actions.workspace_available(request, workspace, screen) if a.key == wanted),
        None,
    )
    if action is None:
        logger.warning(
            "%s asked for row action %r on workspace %s", request.user, wanted, workspace.pk
        )
        return _problem(request, "That action isn't available to you on this workspace.", 403)
    store, _ = registry.for_request(request)
    if store is None or not request.POST.get("stamp") or request.POST["stamp"] != stamp_of(store):
        logger.info("Workspace %s rows not sent: it changed since the page loaded", workspace.pk)
        return _problem(request, CHANGED, 409)
    try:
        rows_of = _finding_rows if screen == RowPick.WS_FINDINGS else _table_rows
        table, columns, entries = rows_of(request, store)
        pick = actions.make_workspace_pick(
            request,
            workspace,
            workspaces.opened(request).version,
            table,
            action,
            screen,
            columns,
            entries,
        )
    except actions.RowActionError as problem:
        logger.info("Workspace %s rows not sent: %s", workspace.pk, problem)
        return _problem(request, str(problem))
    return redirect(actions.host_url(action, pick))
