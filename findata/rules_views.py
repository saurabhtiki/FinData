"""Errors & Flags screens (Phase 17): a dataset's rules, making a rule (Pick a check or Ask AI),
preview, save, run, and each rule's findings.

Viewing is open to everyone of the company. Making, changing and deleting rules needs the right
to edit definitions; running rules and waiving findings needs the right to upload.
"""

import json
import logging
import math
from urllib.parse import urlencode

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import NoReverseMatch, reverse
from django.utils.html import format_html
from django.views.decorators.http import require_GET, require_POST
from django_datatable.datatable import CHOICE, DATE, NUMBER, Column, RowsTable, table_response

from . import access, actions, approvals
from .browse_views import page_context, row_action_menu
from .models import ROW_ID, Finding, RowPick, Rule
from .rules import ai, checks, engine
from .rules.check_rows import check_formula
from .rules.checks import CheckProblem
from .rules.frames import FrameTarget
from .rules.sources import RuleError
from .rules.sqlguard import SqlRefused, parameters
from .schema_builder import AS_OF
from .views import _own_dataset, company_required

logger = logging.getLogger(__name__)

PREVIEW_SHOWN = 10  # found rows listed in the preview
MAX_HISTORY_TEXT = 60_000  # the Ask AI conversation sent back by the page
MAX_NAME = 200
MAX_RECENT = 5  # recent Ask AI questions shown per dataset (memory only)
SOURCE_CHECK, SOURCE_SQL = "check", "sql"
PREVIEW = "findata/partials/rule_preview.html"


def _user(request) -> str:
    """The login name (get_username: also for hosts whose users log in with email, e.g. CoinErp)."""
    user = getattr(request, "user", None)
    return user.get_username() if user is not None and user.is_authenticated else ""


def _own_rule(request, pk: int, rule_id: int) -> Rule:
    return get_object_or_404(
        Rule, pk=rule_id, dataset_id=pk, company_key=request.findata_company.key
    )


def _ai_settings(request):
    """The AI provider, key and model: one setup for Ask AI and Transform Data, kept in this
    browser's Transform store (memory only). None when not set up or switched off."""
    from .transform import conf as transform_conf
    from .transform.state import registry

    if not transform_conf.get("AI_PROVIDERS"):
        return None
    return registry.ai_settings_for(request)


def _store(request):
    """This browser's Transform store (memory), or None."""
    from .transform.state import registry

    store, _ = registry.for_request(request)
    return store


def _place(dataset) -> str:
    """Where recent questions are kept: per dataset, or per Transform table."""
    if isinstance(dataset, FrameTarget):
        return f"table:{dataset.name}"
    return f"dataset:{dataset.pk}"


def ai_notes(request, dataset) -> str:
    """Notes for AI: saved with a dataset; for a Transform table, kept in memory."""
    if isinstance(dataset, FrameTarget):
        store = _store(request)
        return store.rule_notes.get(dataset.name, "") if store else ""
    return dataset.ai_notes


def _keep_notes(request, dataset, notes: str) -> None:
    if isinstance(dataset, FrameTarget):
        store = _store(request)
        if store is not None:
            store.rule_notes[dataset.name] = notes
    elif notes != dataset.ai_notes:
        dataset.ai_notes = notes
        dataset.save(update_fields=["ai_notes"])  # not a definition change: updated_at stays
        logger.info("Notes for AI of dataset %s changed by %s", dataset.pk, _user(request))


def recent_questions(request, dataset) -> list[str]:
    store = _store(request)
    return list(store.rule_questions.get(_place(dataset), [])) if store else []


def _remember_question(request, dataset, text: str) -> None:
    store = _store(request)
    if store is None:
        return
    earlier = [item for item in store.rule_questions.get(_place(dataset), []) if item != text]
    store.rule_questions[_place(dataset)] = [text, *earlier][:MAX_RECENT]


def ai_setup(request, dataset=None) -> dict:
    """For the Ask AI tab: is the AI ready, where its "Set up AI" box loads from ("" = AI
    switched off here, or Transform Data not installed), and the notes and recent questions."""
    from .transform import conf as transform_conf

    try:
        url = f"{reverse('transform_data:ai_dialog')}?place=rules"
    except NoReverseMatch:
        url = ""
    if not transform_conf.get("AI_PROVIDERS"):
        url = ""
    found = {"ai_ready": bool(url) and _ai_settings(request) is not None, "ai_setup_url": url}
    if dataset is not None:
        found.update(
            ai_notes=ai_notes(request, dataset),
            recent_questions=recent_questions(request, dataset),
            max_notes=ai.MAX_NOTES,
            sample_count=ai.SAMPLE_ROWS,
        )
    return found


def rule_urls(dataset) -> dict:
    """Where the rule maker's forms go. The shared templates are also used by Transform Data,
    whose table (a FrameTarget) travels in the query string: …/rules/preview/?table=Sales."""
    names = ("check_form", "formula_check", "preview", "ask", "save")
    if isinstance(dataset, FrameTarget):
        query = urlencode({"table": dataset.name})
        urls = {name: f"{reverse(f'transform_data:rule_{name}')}?{query}" for name in names}
        return {**urls, "transform": True, "table_query": query}
    return {name: reverse(f"findata:rule_{name}", args=[dataset.id]) for name in names}


# ---------- the list ----------


@require_GET
@company_required()
def rules(request, pk: int):
    dataset = _own_dataset(request, pk)
    found = dataset.rules.annotate(
        open_count=Count(
            "findings",
            filter=Q(findings__status=Finding.OPEN) & ~Q(findings__approval=Finding.APPROVED),
        ),
    ).order_by("name")
    lists = [
        {
            "kind": kind,
            "title": label + "s",
            "help": Rule.KIND_HELP[kind],
            "rules": [rule for rule in found if rule.kind == kind],
        }
        for kind, label in Rule.KIND_CHOICES
    ]
    context = {
        **page_context(request, dataset, "rules"),
        "lists": lists,
        "can_run": access.can_change(request, access.DATASET, dataset.pk),
    }
    return render(request, "findata/rules.html", context)


@require_POST
@company_required(upload=True)
def run_all(request, pk: int):
    dataset = _own_dataset(request, pk)
    runs = engine.run_rules(dataset.rules.filter(active=True))
    failed = sum(1 for run in runs if not run.ok)
    if not runs:
        messages.info(request, "There are no active rules to run.")
    elif failed:
        messages.error(request, f"Ran {len(runs)} rules; {failed} could not run (see each rule).")
    else:
        messages.success(request, f"Ran {len(runs)} rule{'s' if len(runs) != 1 else ''}.")
    return redirect("findata:rules", dataset.id)


# ---------- making a rule ----------


def _check_values(post, kind: str) -> dict:
    """The check form as sent: plain values, lists for column ticks, ticks as True/False."""
    form = {}
    for item in checks.form_fields(checks.CHECKS[kind]):
        if item.kind == "columns":
            form[item.name] = [value for value in post.getlist(item.name) if value]
        elif item.kind == "tick":
            form[item.name] = post.get(item.name) == "on"
        elif item.kind == "pairs":  # "Match rows on": this column = that column
            form[item.name] = [
                [mine, theirs]
                for mine, theirs in zip(
                    post.getlist(f"{item.name}_main"),
                    post.getlist(f"{item.name}_other"),
                    strict=False,
                )
                if mine or theirs
            ][: checks.MAX_PAIRS]
        else:
            form[item.name] = post.get(item.name, "").strip()
    # one list per box of the lines; filter_group says which box: "any" = "Any one of these"
    columns = post.getlist("filter_column")
    lists = [
        post.getlist(name)
        for name in ("filter_op", "filter_value", "filter_value2", "filter_group")
    ]
    lists = [values + [""] * (len(columns) - len(values)) for values in lists]
    form["filters"] = [
        {"column": column, "op": op, "value": value, "value2": value2, "any": group == "any"}
        for column, op, value, value2, group in zip(columns, *lists, strict=False)
        if column
    ][: checks.MAX_FILTERS]
    return form


def _filter_rows(form: dict) -> list[dict]:
    """The form's filled-in "Only rows where" lines (the box fixes a test the column lacks)."""
    return [
        {
            "column": str(line.get("column") or ""),
            "op": str(line.get("op") or ""),
            "value": str(line.get("value") or ""),
            "value2": str(line.get("value2") or ""),
            "any": bool(line.get("any")),
        }
        for line in list(form.get("filters") or [])[: checks.MAX_FILTERS]
        if isinstance(line, dict) and line.get("column")
    ]


# "Start from" buttons of the Should equal box: (label, formula, tooltip). The [A?] blanks get
# selected one by one, so clicking a column chip fills them (formula_script.html).
FORMULA_STARTERS = (
    ("A + B", "[A?] + [B?]", "A sum, e.g. Total = [Amount] + [Tax]. Then click a column to replace A, then B."),
    ("A × rate %", "[A?] * [Rate?] / 100", "A % of a column, e.g. Tax = [Amount] * [Tax rate] / 100. Then click columns to replace A and Rate."),
    ("Rate by type", '[A?] * IFS([Type?] = "X", 5, [Type?] = "Y", 10, 2) / 100', "A different rate per type, e.g. commission 5% for product X, 10% for Y, else 2%. Click columns to replace A and Type, then type your values and rates."),
)  # fmt: skip
FORMULA_KIND_OF = {checks.NUMBER: "number", checks.TEXT: "text", checks.DATE_KIND: "date", checks.OTHER: "yes/no"}  # fmt: skip


def _formula_box(pickers: list) -> dict:
    """What the Should equal box shows: the columns as chips (by their labels, which the
    formula accepts), signs, functions, starters, and each column's kind for the IF builder."""
    from .core.formula import AGGREGATES, FUNCTION_SAMPLES, FUNCTIONS
    from .transform.views import FORMULA_KIND_ICONS, FORMULA_SIGNS

    kinds = {picker.label: FORMULA_KIND_OF[picker.kind] for picker in pickers}
    return {
        "starters": FORMULA_STARTERS,
        "chips": [(label, *FORMULA_KIND_ICONS[kind]) for label, kind in kinds.items()],
        "kinds": kinds,
        "columns": list(kinds),
        "signs": FORMULA_SIGNS,
        "functions": [
            (name, help_text, FUNCTION_SAMPLES.get(name, name + "("))
            for name, help_text in FUNCTIONS.items()
            if name not in AGGREGATES
        ],
    }


def check_context(dataset, kind: str, form: dict | None = None) -> dict:
    check = checks.CHECKS[kind]
    form = form or {}
    pickers = list(checks.pickers(dataset).values())
    other_names = checks.others(dataset)
    picked_other = str(form.get("other") or "")
    theirs = list(checks.other_pickers(dataset, picked_other).values())
    fields = []
    for item in checks.form_fields(check):
        value = form.get(item.name, item.default)
        offered = theirs if item.source == "other" else pickers
        row = {
            "field": item,
            "value": "" if value is None else value,
            "options": [
                picker for picker in offered if item.columns == "any" or picker.kind == item.columns
            ],
        }
        if item.source == "other" and not theirs:
            continue  # its columns show once the other data is picked
        if item.kind == "other_dataset":
            row["options"] = other_names
        elif item.kind == "pairs":
            lines = [list(line) for line in (value or []) if isinstance(line, list | tuple)]
            lines = [line + [""] * (2 - len(line)) for line in lines][: checks.MAX_PAIRS]
            row["pairs"] = lines + [["", ""]] * (checks.MAX_PAIRS - len(lines))
            row["other_options"] = theirs
        elif item.kind == "formula":
            row.update(_formula_box(pickers))
        fields.append(row)
    watched = {item.show_kind[0] for item in checks.form_fields(check) if item.show_kind}
    return {
        "dataset": dataset,
        "rule_urls": rule_urls(dataset),
        "check": check,
        "fields": fields,
        # the "Only rows where" box (Alpine): columns, tests, and the lines filled in so far
        "filter_config": {
            "columns": [
                {
                    "name": item.name,
                    "label": item.label + (" (linked)" if item.linked else ""),
                    "kind": item.kind,
                }
                for item in pickers
            ],
            "ops": checks.FILTER_TESTS,
            "rows": _filter_rows(form),
            "max": checks.MAX_FILTERS,
        },
        # Alpine state for "shown only when": every choice's current value, and the columns
        # picked in boxes whose kind (number, text, date) shows or hides other boxes
        "choice_state": json.dumps(
            {
                row["field"].name: str(row["value"])
                for row in fields
                if row["field"].kind == "choice" or row["field"].name in watched
            }
        ),
        "watched": watched,
        "column_kinds": json.dumps({picker.name: picker.kind for picker in pickers}),
        "other_names": other_names,
        "filter_label": check.filter_label,
    }


def editor_context(request, dataset, rule: Rule | None = None) -> dict:
    """The rule maker, for a dataset or a Transform table: the check picker (?tab=check), one
    check's form (?check=limit, or the rule being changed), or Ask AI (?tab=ai)."""
    tab = request.GET.get("tab") or ("ai" if rule and not rule.check_kind else "check")
    context = {
        "rule": rule,
        "tab": "ai" if tab == "ai" else "check",
        "check_groups": checks.grouped_checks(),
        **ai_setup(request, dataset),
        "kind_help": Rule.KIND_HELP,
        "rule_urls": rule_urls(dataset),
    }
    kind = request.GET.get("check", "")
    if kind not in checks.CHECKS and rule and not request.GET.get("pick"):
        kind = rule.check_kind
    if context["tab"] == "check" and kind in checks.CHECKS:
        own = rule.check_form if rule and rule.check_kind == kind else None
        context.update(check_context(dataset, kind, own))
    if context["tab"] == "ai":  # the @ list: names and kinds only
        context["mention_data"] = ai.mention_groups(dataset)
    if rule and not rule.check_kind:
        context["history"] = json.dumps(
            [[rule.prompt, json.dumps({"sql": rule.sql, "settings": rule.settings})]]
            if rule.prompt
            else []
        )
    return context


@require_GET
@company_required(setup=True)
def rule_new(request, pk: int):
    """New rule (or ?rule=<id> to change one): Pick a check (picker, then a form) or Ask AI."""
    dataset = _own_dataset(request, pk)
    rule = None
    if request.GET.get("rule"):
        rule = _own_rule(
            request, pk, int(request.GET["rule"]) if request.GET["rule"].isdigit() else 0
        )
    context = {**page_context(request, dataset, "rules"), **editor_context(request, dataset, rule)}
    return render(request, "findata/rule_new.html", context)


@require_GET
@company_required(setup=True)
def check_form(request, pk: int):
    """The form of one check (htmx)."""
    return check_form_response(request, _own_dataset(request, pk))


def check_form_response(request, dataset) -> HttpResponse:
    """One check's form, on a dataset or a Transform table. ?reload=1: again with the values
    typed so far (sent by the form when "Other data" changes, to offer its columns)."""
    kind = request.GET.get("kind") or request.GET.get("check_kind", "")
    if kind not in checks.CHECKS:
        logger.info("Check form asked for an unknown check %r", kind[:50])
        return problem("Pick one of the checks.")
    form = _check_values(request.GET, kind) if request.GET.get("reload") else None
    context = check_context(dataset, kind, form)
    return render(request, "findata/partials/rule_check_form.html", context)


@require_POST
@company_required(setup=True)
def rule_formula_check(request, pk: int):
    return formula_check_response(request, _own_dataset(request, pk))


def formula_check_response(request, dataset) -> HttpResponse:
    """The live ✓ / ✗ under the Should equal box (Wrong calculation), on a dataset or a
    Transform table: does the formula work, and does it give the kind of the column to check."""
    from .core.formula import KIND_WORDS

    text = request.POST.get("expected", "").strip()  # the Wrong calculation box's name
    context = {}
    if text:
        available = checks.pickers(dataset)
        picked = available.get(request.POST.get("check_column", ""))
        try:
            compiled, _ = check_formula(text, available, picked)
        except CheckProblem as error:
            context["error"] = str(error)
        else:
            context.update(ok=True, kind=KIND_WORDS.get(compiled.kind, compiled.kind))
    return render(request, "transform_data/partials/formula_check.html", context)


def _preview(request, dataset, carried: dict, **values) -> HttpResponse:
    """Run the SQL on the saved rows and show what it finds, with the save form."""
    context = {
        "dataset": dataset,
        "rule_urls": rule_urls(dataset),
        "kind_choices": Rule.KIND_CHOICES,
        "kind_help": Rule.KIND_HELP,
        **carried,
        **values,
    }
    try:
        found = engine.find(dataset, values["sql"], values["settings"])
    except (SqlRefused, RuleError) as error:
        logger.info("Rule preview on dataset %s failed: %s", dataset.pk, error)
        context["problem"] = str(error)
    else:
        rows = sorted(found.rows.items(), key=lambda item: engine.row_order(item[0]))[
            :PREVIEW_SHOWN
        ]
        context.update(
            found=found,
            found_count=len(found.rows),
            shown=[{"key": key, **values} for key, values in rows],
        )
    return render(request, PREVIEW, context)


def _settings_from_post(post, sql: str) -> dict:
    """The $settings boxes of the preview: numbers stay numbers."""
    found = {}
    for name in parameters(sql):
        text = post.get(f"setting__{name}", "").strip()
        try:
            number = float(text.replace(",", ""))
        except ValueError:
            found[name] = text
        else:
            found[name] = int(number) if number.is_integer() else number
    return found


def problem(text: str) -> HttpResponse:
    """A plain message in the preview area (the form stays as it was)."""
    return HttpResponse(
        format_html(
            '<div role="alert" class="alert alert-soft alert-error"><span>{}</span></div>', text
        )
    )


def rule_fields(request) -> dict:
    """What the preview form carries along: the rule being changed, its words and history."""
    rule_id = request.POST.get("rule_id", "")
    return {
        "rule_id": rule_id if rule_id.isdigit() else "",
        "name": request.POST.get("name", "").strip()[:MAX_NAME],
        "kind": request.POST.get("kind", ""),
        "auto_run": request.POST.get("auto_run", "on") == "on",
        "prompt": request.POST.get("prompt", "")[:2000],
        "history": request.POST.get("history", "[]")[:MAX_HISTORY_TEXT],
    }


@require_POST
@company_required(setup=True)
def rule_preview(request, pk: int):
    """Preview a check's form (source=check) or SQL (source=sql, e.g. after the AI)."""
    return preview_response(request, _own_dataset(request, pk))


def preview_response(request, dataset) -> HttpResponse:
    """The preview of the posted check form or SQL, on a dataset or a Transform table."""
    carried = rule_fields(request)
    if request.POST.get("source") == SOURCE_CHECK:
        kind = request.POST.get("check_kind", "")
        if kind not in checks.CHECKS:
            logger.info("Rule preview asked for an unknown check %r", kind[:50])
            return problem("Pick one of the checks.")
        form = _check_values(request.POST, kind)
        try:
            built = checks.build(kind, form, dataset)
        except CheckProblem as error:
            logger.info("Check form refused: %s", error)
            return problem(str(error))
        return _preview(
            request,
            dataset,
            carried,
            source=SOURCE_CHECK,
            sql=built.sql,
            settings=built.settings,
            explanation=built.explanation,
            check_kind=kind,
            check_form=json.dumps(form),
            name=built.name,  # a suggestion: the page keeps a typed name
            kind=carried["kind"] or built.suggests,
        )
    sql = request.POST.get("sql", "").strip()
    return _preview(
        request,
        dataset,
        carried,
        source=SOURCE_SQL,
        sql=sql,
        settings=_settings_from_post(request.POST, sql),
        explanation=request.POST.get("explanation", "")[:2000],
        kind=carried["kind"] or Rule.FLAG,
    )


def _history(text: str) -> list[tuple[str, str]]:
    try:
        raw = json.loads(text or "[]")
    except ValueError:
        logger.info("Ask AI: the page sent a history that is not JSON; starting afresh")
        return []
    if not isinstance(raw, list):
        return []
    return [
        (str(item[0]), str(item[1])) for item in raw if isinstance(item, list) and len(item) == 2
    ][-ai.MAX_HISTORY :]


@require_POST
@company_required(setup=True)
def rule_ask(request, pk: int):
    """Ask AI: the request (or a change to the last answer) → a preview, or the AI's question."""
    return ask_response(request, _own_dataset(request, pk))


def ask_response(request, dataset) -> HttpResponse:
    """Ask AI on a dataset or a Transform table (the AI set up in Transform Data)."""
    settings = _ai_settings(request)
    if settings is None:
        logger.info("Ask AI on dataset %s: the AI is not set up", dataset.pk)
        return problem("Set up the AI first: pick a provider, key and model above.")
    text = request.POST.get("request", "").strip()
    carried = rule_fields(request)
    history = _history(carried["history"])
    notes = request.POST.get("notes", "").strip()[: ai.MAX_NOTES]
    if "notes" in request.POST:  # an older page without the box must not wipe them
        _keep_notes(request, dataset, notes)
    else:
        notes = ai_notes(request, dataset)
    samples = request.POST.get("samples") == "on"
    from .transform import conf as transform_conf

    try:
        draft = ai.ask(
            settings,
            dataset,
            text,
            history,
            transform_conf.get("AI_TIMEOUT"),
            notes=notes,
            samples=samples,
        )
    except (ai.AskProblem, RuleError) as error:
        logger.info("Ask AI on dataset %s: %s", dataset.pk, error)
        return problem(str(error))
    if text:
        _remember_question(request, dataset, text[: ai.MAX_REQUEST])
    history.append((text, draft.answer_json))
    prompt = text if not carried["prompt"] else f"{carried['prompt']}\nThen: {text}"
    carried.update(history=json.dumps(history[-ai.MAX_HISTORY :]), prompt=prompt[-2000:])
    if draft.question:
        context = {"question": draft.question, **carried, "dataset": dataset}
        return render(request, PREVIEW, {**context, "rule_urls": rule_urls(dataset)})
    return _preview(
        request,
        dataset,
        carried,
        source=SOURCE_SQL,
        sql=draft.sql,
        settings=draft.settings,
        explanation=draft.explanation,
        name=draft.name,  # a suggestion: the page keeps a typed name
        kind=draft.kind,
    )


def hx_redirect(url: str) -> HttpResponse:
    response = HttpResponse(status=204)
    response["HX-Redirect"] = url
    return response


def rule_values(request, dataset, carried: dict) -> dict | HttpResponse:
    """The rule's fields from the save form, checked: a check's SQL is built again here (the
    page's copy is not trusted), and the rule must run. A problem comes back as a response."""
    if not carried["name"]:
        logger.info("Rule not saved on %s: no name", dataset.pk)
        return problem("Give the rule a name, e.g. “Cash balance below zero”.")
    if carried["kind"] not in (Rule.ERROR, Rule.FLAG):
        logger.info("Rule not saved on %s: kind %r", dataset.pk, carried["kind"][:20])
        return problem("Pick Error or Flag.")
    values = {"check_kind": "", "check_form": {}, "prompt": carried["prompt"]}
    if request.POST.get("source") == SOURCE_CHECK:
        kind = request.POST.get("check_kind", "")
        try:
            form = json.loads(request.POST.get("check_form") or "{}")
            built = checks.build(kind, form, dataset)
            # keep only the checked lines: the form is shown again when the rule is changed
            form["filters"] = checks.read_filters(form, checks.pickers(dataset))
        except (ValueError, CheckProblem) as error:
            logger.info("Rule not saved, check form refused: %s", error)
            return problem(
                str(error)
                if isinstance(error, CheckProblem)
                else "The form was lost. Fill it in again."
            )
        values.update(
            sql=built.sql,
            settings=built.settings,
            explanation=built.explanation,
            check_kind=kind,
            check_form=form,
            prompt="",
        )
    else:
        sql = request.POST.get("sql", "").strip()
        values.update(
            sql=sql,
            settings=_settings_from_post(request.POST, sql),
            explanation=request.POST.get("explanation", "")[:2000],
        )
    odd = [
        name
        for name, value in values["settings"].items()
        if isinstance(value, float) and not math.isfinite(value)
    ]
    if odd:  # "nan" or "inf" can't be saved (and means nothing as a limit)
        logger.info("Rule not saved on %s: setting %s is not a number", dataset.pk, odd[0])
        return problem(f"Not saved: type a real number for “{odd[0]}”, e.g. 1000.")
    try:  # a rule is only saved if it runs
        engine.find(dataset, values["sql"], values["settings"])
    except (SqlRefused, RuleError) as error:
        logger.info("Rule not saved, it does not run: %s", error)
        return problem(f"Not saved: {error}")
    return values


@require_POST
@company_required(setup=True)
def rule_save(request, pk: int):
    """Save the previewed rule (new, or a change), then run it once."""
    dataset = _own_dataset(request, pk)
    carried = rule_fields(request)
    values = rule_values(request, dataset, carried)
    if isinstance(values, HttpResponse):
        return values
    check_changed = False
    if carried["rule_id"]:
        rule = _own_rule(request, pk, int(carried["rule_id"]))
        check_changed = (rule.sql, rule.settings) != (values["sql"], values["settings"])
        for name, value in values.items():
            setattr(rule, name, value)
        rule.version += 1
    else:
        rule = Rule(
            company_key=dataset.company_key, dataset=dataset, created_by=_user(request), **values
        )
    rule.name, rule.kind, rule.auto_run = carried["name"], carried["kind"], carried["auto_run"]
    try:
        with transaction.atomic():
            rule.save()
            if check_changed:
                approvals.drop_for_rule(rule)
    except IntegrityError:
        logger.info("Rule name %r already used on dataset %s", rule.name, dataset.pk)
        return problem(f"There is already a rule called “{rule.name}”. Pick another name.")
    run = engine.run_rule(rule)
    logger.info("Rule %s saved by %s (version %s)", rule.pk, _user(request), rule.version)
    messages.success(request, f"Saved “{rule.name}”. {_run_text(run)}")
    return hx_redirect(reverse("findata:rule", args=[dataset.id, rule.id]))


def _run_text(run) -> str:
    if not run.ok:
        return f"It could not run: {run.message}"
    return f"Found {run.found:,} row{'s' if run.found != 1 else ''} ({run.opened:,} new, {run.cleared:,} cleared)."


# ---------- one rule ----------


ROW_COLUMN_PREFIX = "row__"  # findings-table columns holding the found row's values
# The rule page's tabs: key -> (label, which findings, tooltip)
_STILL_BROKEN = Q(status=Finding.OPEN)
FINDING_TABS = {
    Finding.OPEN: ("Open", _STILL_BROKEN & Q(approval=""), "Rows still broken"),
    Finding.WAITING: (
        "Waiting",
        _STILL_BROKEN & Q(approval=Finding.WAITING),
        "Sent for approval: still counted until approved",
    ),
    Finding.APPROVED: (
        "Approved",
        _STILL_BROKEN & Q(approval=Finding.APPROVED),
        "Approved as fine: not counted, until the row changes",
    ),
    Finding.CLEARED: ("Cleared", Q(status=Finding.CLEARED), "Rows that were fixed"),
}


def _row_columns(dataset) -> list[tuple[str, str]]:
    """[(name in the row copy, label)]: Row ID / As of when the dataset has them, then its columns."""
    found = []
    if dataset.has_row_id:
        found.append((ROW_ID, "Row ID"))
    if dataset.is_snapshot:
        found.append((AS_OF, "As of"))
    return found + [(column.name, column.label) for column in dataset.columns.all()]


@require_GET
@company_required()
def rule_detail(request, pk: int, rule_id: int):
    dataset = _own_dataset(request, pk)
    rule = _own_rule(request, pk, rule_id)
    status = request.GET.get("show", Finding.OPEN)  # not "status": that filters the column
    if status not in FINDING_TABS:
        status = Finding.OPEN
    findings = rule.findings.filter(FINDING_TABS[status][1])
    # The found row's own columns, each as a column of the table (its copy from the last run)
    row_columns = _row_columns(dataset)
    data_columns = [Column(f"{ROW_COLUMN_PREFIX}{name}", label) for name, label in row_columns]
    rows = [
        {
            "id": item.id,
            "rule": rule.name,
            "row_key": item.row_key,
            "message": item.message,
            "details": item.details,
            "amount": item.amount,
            "status": item.status,
            "approval_note": item.approval_note,
            "approval_link": item.approval_link,
            "approval_reason": item.approval_reason,
            "first_seen": item.first_seen,
            "last_seen": item.last_seen,
            **{
                f"{ROW_COLUMN_PREFIX}{name}": (item.row_data or {}).get(name, "")
                for name, _ in row_columns
            },
        }
        for item in findings
    ]
    table = RowsTable(
        request,
        rows,
        [
            Column("rule", "Rule"),
            Column("row_key", "Row"),
            Column("message", "What is wrong"),
            Column("amount", "At stake", type=NUMBER),  # the dataset may have its own "Amount"
            *data_columns,
            Column("status", "Status", type=CHOICE, choices=dict(Finding.STATUS_CHOICES)),
            Column("approval_note", "Approval"),
            Column("first_seen", "First found", type=DATE),
            Column("last_seen", "Last found", type=DATE),
        ],
        table_id="findata-findings",
        base_url=request.path,
        default_sort=(),
        search_fields=(
            "row_key",
            "message",
            "details",
            "approval_note",
            *(item.name for item in data_columns),
        ),
        search_placeholder="Find a row",
        noun="rows",
        keep=("show",),
    )
    counts = rule.findings.aggregate(
        **{key: Count("id", filter=where) for key, (_, where, _) in FINDING_TABS.items()}
    )
    can_send = status == Finding.OPEN and approvals.can_send(request, dataset.pk)
    marks = actions.marks_by_label(dataset, [row["row_key"] for row in table.page])
    for row in table.page:
        row["marks"] = marks.get(row["row_key"], [])
    context = {
        **page_context(request, dataset, "rules"),
        **row_action_menu(request, dataset, RowPick.FINDINGS),
        "rule": rule,
        "table": table,
        "status": status,
        "status_tabs": [
            (key, label, counts[key], help_text)
            for key, (label, _, help_text) in FINDING_TABS.items()
        ],
        "can_send": can_send,
        "route": approvals.route(request) if can_send else {},
        "max_send": approvals.MAX_SEND,
        "max_split": approvals.MAX_SPLIT,
        "last_run": rule.runs.first(),
        "can_run": access.can_change(request, access.DATASET, dataset.pk),
        "data_columns": data_columns,
    }
    return table_response(
        request, table, "findata/rule_detail.html", "findata/partials/findings_table.html", context
    )


@require_POST
@company_required(upload=True)
def rule_run(request, pk: int, rule_id: int):
    rule = _own_rule(request, pk, rule_id)
    run = engine.run_rule(rule)
    (messages.success if run.ok else messages.error)(request, f"“{rule.name}”: {_run_text(run)}")
    back = request.POST.get("back") == "list"
    return redirect("findata:rules", pk) if back else redirect("findata:rule", pk, rule.id)


@require_POST
@company_required(upload=True)
def rule_approval(request, pk: int, rule_id: int):
    """Send the ticked open findings for approval (the host's REQUEST_APPROVAL hook)."""
    rule = _own_rule(request, pk, rule_id)
    try:
        finding_ids = [int(value) for value in request.POST.getlist("findings")]
    except ValueError:
        logger.info("Rule %s approval: bad finding ids", rule.pk)
        messages.error(
            request, "Some ticked rows were not understood. Reload the page and tick again."
        )
        return redirect("findata:rule", pk, rule.id)
    try:
        sent = approvals.send(
            request,
            rule,
            finding_ids,
            request.POST.get("reason", ""),
            request.POST.getlist("approvers"),
            split=request.POST.get("split") == "1",
        )
    except ValidationError as refused:
        logger.info("Rule %s approval not sent: %s", rule.pk, refused.messages)
        messages.error(request, " ".join(refused.messages))
        return redirect("findata:rule", pk, rule.id)
    each = ", one request each" if request.POST.get("split") == "1" and sent > 1 else ""
    messages.success(
        request,
        f"Sent {sent} row{'s' if sent != 1 else ''} for approval{each}. See the Waiting tab.",
    )
    return redirect("findata:rule", pk, rule.id)


@require_POST
@company_required(setup=True)
def rule_switch(request, pk: int, rule_id: int):
    """Turn a rule on or off, or switch "run after every data change" (htmx or a plain post)."""
    rule = _own_rule(request, pk, rule_id)
    name = request.POST.get("switch", "")
    if name not in ("active", "auto_run"):
        logger.info("Rule %s: unknown switch %r", rule.pk, name[:50])
        return HttpResponse("Unknown switch.", status=400)
    setattr(rule, name, request.POST.get("value") == "on")
    rule.save(update_fields=[name, "updated_at"])
    logger.info("Rule %s: %s set to %s by %s", rule.pk, name, getattr(rule, name), _user(request))
    if request.headers.get("HX-Request"):
        return HttpResponse(status=204)
    return redirect("findata:rule", pk, rule.id)


@require_POST
@company_required(setup=True)
def rule_delete(request, pk: int, rule_id: int):
    rule = _own_rule(request, pk, rule_id)
    name = rule.name
    rule.delete()
    logger.info("Rule %s (%s) deleted by %s", rule_id, name, _user(request))
    messages.success(request, f"Deleted the rule “{name}” and its findings.")
    return redirect("findata:rules", pk)
