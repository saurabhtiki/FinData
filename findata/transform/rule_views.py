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

from .. import rules_views as shared
from ..models import Rule
from ..rules.sources import RuleError
from . import conf
from . import rules as transform_rules
from .state import TransformStore, home_url, registry, space_of

logger = logging.getLogger(__name__)

ROWS_SHOWN = 20  # found rows listed per rule in the panel; the download has them all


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


@require_GET
def rules_panel(request):
    """The Errors & flags card's content (htmx): every rule run on the tables as they are."""
    store = _store(request)
    results = transform_rules.run_all(store) if store else []
    lists = [
        {
            "kind": kind,
            "title": label + "s",
            "results": [result for result in results if result.rule["kind"] == kind],
        }
        for kind, label in Rule.KIND_CHOICES
    ]
    for item in lists:
        item["total"] = sum(result.count for result in item["results"])
    for result in results:
        result.shown_rows = result.shown(ROWS_SHOWN)
    if request.GET.get("badge"):  # the count on the Errors & flags tab
        context = {"total": sum(item["total"] for item in lists), "rules": len(results)}
        return render(request, "transform_data/partials/rules_badge.html", context)
    context = {"lists": lists, "has_rules": bool(results), "rows_shown": ROWS_SHOWN}
    # the Errors & flags tab's count, updated with the panel (htmx out-of-band)
    context.update(total=sum(item["total"] for item in lists), rules=len(results), oob=True)
    return render(request, "transform_data/partials/rules_panel.html", context)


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
