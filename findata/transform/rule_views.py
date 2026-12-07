"""Errors & flags on the Transform page (Phase 17): the panel under the preview, the New rule
page (the same Pick a check / Ask AI screens as a dataset's), keep and remove a rule.

Rules live on the session's store, in memory, and go into the recipe; nothing is saved here.
The forms post to …?table=<name>, the table the rule checks.
"""

import logging
from urllib.parse import urlencode

from django.contrib import messages
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from .. import rules_views as shared
from ..models import Rule
from ..rules import checks
from ..rules.sources import RuleError
from . import conf
from . import rules as transform_rules
from .state import TransformStore, registry

logger = logging.getLogger(__name__)

ROWS_SHOWN = 20  # found rows listed per rule in the panel; the download has them all


def _store(request) -> TransformStore | None:
    store, _ = registry.for_request(request)
    return store


def _home(table: str = "") -> HttpResponse:
    url = reverse("transform_data:home")
    return redirect(f"{url}?{urlencode({'table': table})}" if table else url)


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
    context = {"lists": lists, "has_rules": bool(results), "rows_shown": ROWS_SHOWN}
    return render(request, "transform_data/partials/rules_panel.html", context)


@require_GET
def rule_new(request):
    try:
        store, target = _target(request)
    except RuleError as error:
        logger.info("Transform rule page refused: %s", error)
        messages.error(request, str(error))
        return _home()
    tab = "ai" if request.GET.get("tab") == "ai" else "check"
    context = {
        "base_template": conf.get("BASE_TEMPLATE"),
        "dataset": target,
        "rule": None,
        "tab": tab,
        "checks": list(checks.CHECKS.values()),
        "ai_ready": store.ai_settings is not None and bool(conf.get("AI_PROVIDERS")),
        "kind_help": Rule.KIND_HELP,
        "rule_urls": shared.rule_urls(target),
        "back_url": f"{reverse('transform_data:home')}?{urlencode({'table': target.name})}",
    }
    return render(request, "transform_data/rule_new.html", context)


@require_GET
def rule_check_form(request):
    try:
        _, target = _target(request)
    except RuleError as error:
        return shared.problem(str(error))
    kind = request.GET.get("kind", "")
    if kind not in checks.CHECKS:
        logger.info("Transform check form asked for an unknown check %r", kind[:50])
        return shared.problem("Pick one of the checks.")
    context = shared.check_context(target, kind)
    return render(request, "findata/partials/rule_check_form.html", context)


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
    url = f"{reverse('transform_data:home')}?{urlencode({'table': target.name})}#transform-rules"
    return shared.hx_redirect(url)


@require_POST
def rule_remove(request):
    store = _store(request)
    gone = transform_rules.remove(store, request.POST.get("id", "")) if store else None
    if gone is None:
        logger.info("Transform rule remove refused: no such rule")
        messages.error(request, "That rule is already gone.")
        return _home()
    logger.info("Transform rule %r removed", gone["name"])
    messages.success(request, f"Removed the rule “{gone['name']}”.")
    return _home(gone["table"])
