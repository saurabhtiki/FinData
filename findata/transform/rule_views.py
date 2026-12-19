"""Errors & flags on the Transform page (Phase 17): the panel under the preview, the New rule
page (the same Pick a check / Ask AI screens as a dataset's), keep and remove a rule.

Rules live on the session's store, in memory, and go into the recipe; nothing is saved here.
The forms post to …?table=<name>, the table the rule checks.
"""

import logging

from django.contrib import messages
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET, require_POST
from django_datatable.datatable import CHOICE, NUMBER, TEXT, Column, RowsTable, table_response

from .. import rules_views as shared
from ..models import RowPick, Rule
from ..rules.sources import RuleError
from . import conf, row_actions, workspaces
from . import rules as transform_rules
from .state import TransformStore, home_url, registry, space_of

logger = logging.getLogger(__name__)

ALL_TABLE_ID = "transform-found-rows"
RULES_TABLE_ID = "transform-rules-list"
RULE_TABLE_ID = "transform-rule-rows"


def _store(request) -> TransformStore | None:
    store, _ = registry.for_request(request)
    return store


def _home(request, table: str = "") -> HttpResponse:
    return redirect(home_url(request, table))


def _target(request):
    """(store, the table the rule checks) or raises RuleError with a message for the user."""
    store = _store(request)
    if store is None or not store.result:
        logger.info("Transform rule screen: the tables are gone")
        raise RuleError("Your tables are gone (not used for a while). Upload them again.")
    try:
        return store, transform_rules.target(store, request.GET.get("table", ""))
    except RuleError as error:
        logger.info("Transform rule screen: %s", error)
        raise


PANEL_VIEWS = ("all", "rules", "rule")  # All found rows · Rules · one rule's found rows
KIND_LABELS = dict(Rule.KIND_CHOICES)


def _row_number(key: str) -> int | None:
    """5 for row "5"; None for a group's key (e.g. a missing invoice number)."""
    return int(key) if key.isdigit() else None


def _found_lines(results) -> list[dict]:
    """Every row every rule found, one line each (a rule that can't run: one line saying so)."""
    lines = []
    for result in results:
        rule = result.rule
        base = {"kind": rule["kind"], "rule": rule["name"], "table": rule["table"]}
        if result.problem:
            lines.append(
                {
                    **base,
                    "row": None,
                    "message": f"Could not run: {result.problem}",
                    "details": "",
                    "amount": None,
                }
            )
            continue
        for key, values in result.rows():
            group = "" if key.isdigit() else f"{key} · "
            lines.append(
                {
                    **base,
                    "tick": f"{rule['id']}:{key}",  # for Actions ▾ (row_actions)
                    "row": _row_number(key),
                    "message": values["message"],
                    "details": f"{group}{values['details']}".strip(" ·"),
                    "amount": _whole(values["amount"]),
                }
            )
    return lines


def _choices(values) -> dict:
    return {value: value for value in sorted(set(values), key=str.casefold)}


def _all_table(request, results, params=None) -> RowsTable:
    lines = _found_lines(results)
    amounts = any(line["amount"] is not None for line in lines)
    return RowsTable(
        request if params is None else params,
        lines,
        [
            Column("kind", "Kind", type=CHOICE, choices=KIND_LABELS),
            Column("rule", "Rule", type=CHOICE, choices=_choices(r.rule["name"] for r in results)),
            Column(
                "table", "Table", type=CHOICE, choices=_choices(r.rule["table"] for r in results)
            ),
            Column("row", "Row", type=NUMBER),
            Column("message", "What is wrong"),
            *([Column("amount", "At stake", type=NUMBER)] if amounts else []),
            Column("details", "Details"),
        ],
        table_id=ALL_TABLE_ID,
        base_url=request.path,
        keep=("view",),
        push_url=False,  # the table lives inside the Transform page
        default_sort=(),
        search_fields=("rule", "table", "message", "details"),
        search_placeholder="Find a row, e.g. Mumbai",
        noun="rows",
        highlights=False,
    )


def _rules_table(request, results) -> RowsTable:
    rows = [
        {
            "id": result.rule["id"],
            "kind": result.rule["kind"],
            "name": result.rule["name"],
            "table": result.rule["table"],
            "made": "a check"
            if result.rule.get("check_kind")
            else ("made with AI" if result.rule.get("prompt") else "SQL"),
            "found": None if result.problem else result.count,
            "problem": result.problem,
            "explanation": result.rule.get("explanation", ""),
        }
        for result in results
    ]
    return RowsTable(
        request,
        rows,
        [
            Column("kind", "Kind", type=CHOICE, choices=KIND_LABELS),
            Column("name", "Rule"),
            Column("table", "Table", type=CHOICE, choices=_choices(row["table"] for row in rows)),
            Column("made", "Made as", type=CHOICE, choices=_choices(row["made"] for row in rows)),
            Column("found", "Rows found", type=NUMBER),
        ],
        table_id=RULES_TABLE_ID,
        base_url=request.path,
        keep=("view",),
        push_url=False,
        default_sort=(),
        search_fields=("name", "table", "explanation"),
        search_placeholder="Find a rule",
        noun="rules",
        highlights=False,
    )


def _whole(number: float | None):
    """700.0 → 700 (shown without ".0"); other numbers as they are."""
    return int(number) if isinstance(number, float) and number.is_integer() else number


def _typed(value: str, number: bool):
    """A copied cell (text) back as a number for a number column, so it sorts and filters."""
    if not number or value in ("", None):
        return value if not number else None
    try:
        return _whole(float(value))
    except (TypeError, ValueError):
        return None


def _rule_table(request, store: TransformStore, result, params=None) -> RowsTable:
    """One rule's found rows: Row, What is wrong, Details, then the row's own columns."""
    table = store.table(result.rule["table"])
    names = [str(name) for name in table.frame.columns] if table is not None else []
    kinds = [table.frame.dtypes.iloc[index].kind for index in range(len(names))] if names else []
    # (key, column name, a number column?) by position: two columns may share a name
    columns = [(f"c{index}", name, kinds[index] in "iuf") for index, name in enumerate(names)]
    rows = []
    for key, values in result.rows():
        data = values.get("row_data") or {}
        rows.append(
            {
                "tick": f"{result.rule['id']}:{key}",  # for Actions ▾ (row_actions)
                "row": _row_number(key),
                "message": values["message"],
                "details": values["details"]
                if key.isdigit()
                else f"{key} · {values['details']}".strip(" ·"),
                "amount": _whole(values["amount"]),
                **{key: _typed(data.get(name, ""), number) for key, name, number in columns},
            }
        )
    amounts = any(row["amount"] is not None for row in rows)
    return RowsTable(
        request if params is None else params,
        rows,
        [
            Column("row", "Row", type=NUMBER),
            Column("message", "What is wrong"),
            Column("details", "Details"),
            *([Column("amount", "At stake", type=NUMBER)] if amounts else []),
            *(Column(key, name, type=NUMBER if number else TEXT) for key, name, number in columns),
        ],
        table_id=RULE_TABLE_ID,
        scope=result.rule["id"],  # each rule keeps its own search and filters
        base_url=request.path,
        keep=("view", "rule"),
        push_url=False,
        default_sort=(),
        search_fields=("message", "details", *(key for key, _, _ in columns)),
        search_placeholder="Find a row",
        noun="rows",
        highlights=False,
    )


@require_GET
def rules_panel(request):
    """The Errors & flags tab's content (htmx), every rule run on the tables as they are now:
    All found rows (a table) · Rules (a table) · one rule's found rows with the row's columns."""
    store = _store(request)
    results = transform_rules.run_all(store) if store else []
    total = sum(result.count for result in results)
    if request.GET.get("badge"):  # the count on the Errors & flags tab
        context = {"total": total, "rules": len(results)}
        return render(request, "transform_data/partials/rules_badge.html", context)
    view = request.GET.get("view", "all")
    view = view if view in PANEL_VIEWS else "all"
    picked = next((r for r in results if r.rule["id"] == request.GET.get("rule", "")), None)
    if view == "rule" and picked is None:
        view = "rules"  # the rule was removed (perhaps in another tab)
    opened = workspaces.opened(request)
    context = {
        "has_rules": bool(results),
        "view": view,
        "picked": picked,
        "counts": {
            kind: sum(r.count for r in results if r.rule["kind"] == kind) for kind in KIND_LABELS
        },
        "failed": sum(1 for result in results if result.problem),
        "read_only": bool(getattr(opened, "read_only", "")),
        # the Errors & flags tab's count, updated with the panel (htmx out-of-band)
        "total": total,
        "rules": len(results),
        "oob": True,
    }
    if not results:
        return render(request, "transform_data/partials/rules_panel.html", context)
    if view != "rules":  # tick boxes and Actions ▾ on found rows (a saved workspace only)
        context.update(row_actions.menu(request, store, RowPick.WS_FINDINGS))
    if view == "rule":
        table = _rule_table(request, store, picked)
        partial = "transform_data/partials/rule_rows_table.html"
    elif view == "rules":
        table = _rules_table(request, results)
        partial = "transform_data/partials/rules_table.html"
    else:
        table = _all_table(request, results)
        partial = "transform_data/partials/rule_rows_table.html"
    context["table"] = table
    return table_response(
        request, table, "transform_data/partials/rules_panel.html", partial, context
    )


@require_GET
def rule_new(request):
    try:
        _, target = _target(request)
    except RuleError as error:
        logger.info("Transform rule page refused: %s", error)
        messages.error(request, str(error))
        return _home(request)
    context = {
        "base_template": conf.get("BASE_TEMPLATE"),
        "dataset": target,
        **shared.editor_context(request, target),
        "back_url": home_url(request, target.name, tab="rules"),
        "space": space_of(request),
    }
    return render(request, "transform_data/rule_new.html", context)


@require_GET
def rule_check_form(request):
    try:
        _, target = _target(request)
    except RuleError as error:
        return shared.problem(str(error))
    return shared.check_form_response(request, target)


@require_POST
def rule_formula_check(request):
    try:
        _, target = _target(request)
    except RuleError as error:
        return shared.problem(str(error))
    return shared.formula_check_response(request, target)


@require_POST
def rule_preview(request):
    try:
        _, target = _target(request)
    except RuleError as error:
        return shared.problem(str(error))
    return shared.preview_response(request, target)


@require_POST
def rule_ask(request):
    try:
        _, target = _target(request)
    except RuleError as error:
        return shared.problem(str(error))
    return shared.ask_response(request, target)


@require_POST
def rule_save(request):
    """Keep the previewed rule on the page (and so in the recipe)."""
    try:
        store, target = _target(request)
    except RuleError as error:
        return shared.problem(str(error))
    carried = shared.rule_fields(request)
    values = shared.rule_values(request, target, carried)
    if isinstance(values, HttpResponse):
        return values
    rule = {"table": target.name, "name": carried["name"], "kind": carried["kind"], **values}
    try:
        kept = transform_rules.add(store, rule)
    except transform_rules.RuleRefused as error:
        logger.info("Transform rule not kept: %s", error)
        return shared.problem(str(error))
    messages.success(
        request,
        f"Added the {kept['kind']} rule “{kept['name']}”. It runs on every change, and is kept "
        "in the recipe when you save one.",
    )
    url = home_url(request, target.name, tab="rules")
    return shared.hx_redirect(url)


@require_POST
def rule_remove(request):
    store = _store(request)
    gone = transform_rules.remove(store, request.POST.get("id", "")) if store else None
    if gone is None:
        logger.info("Transform rule remove refused: no such rule")
        messages.error(request, "That rule is already gone.")
        return _home(request)
    logger.info("Transform rule %r removed", gone["name"])
    messages.success(request, f"Removed the rule “{gone['name']}”.")
    return redirect(home_url(request, gone["table"], tab="rules"))
