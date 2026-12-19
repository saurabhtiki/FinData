"""✨ Make with AI (Phase 29): the page (chat on the left, live preview on the right), Ask,
the 2-second check while the AI works, Cancel, ↶ Undo, 💾 Save, and the preview frame with its
linked queries. Anyone who can open the company's workspaces may use it (like uploading a
dashboard, Phase 26). The logic is in findata.dashboard_ai.

URLs under workspaces/<id>/dashboards/ai/: new/ (POST: start a draft, optionally from a saved
dashboard) → <draft>/ (the page) → ask/, status/, cancel/, undo/, save/, frame/, query/, csv/.
"""

import logging

from django.contrib import messages
from django.db import IntegrityError, transaction
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_GET, require_POST

from . import access, ask, conf, dashboard_ai, dashboards
from .ask_views import _ai_settings
from .dashboard_views import _clean_name, _own, framed, linked_answer, linked_csv, page_info
from .models import Dashboard
from .views import company_required

logger = logging.getLogger(__name__)

PAGE = "findata/workspace_dashboard_ai.html"
CHAT = "findata/partials/dashboard_ai_chat.html"
SAVE = "findata/partials/dashboard_ai_save.html"
EMPTY = "findata/partials/dashboard_ai_empty.html"
GONE = "findata/partials/dashboard_problem.html"
GONE_CHAT = "findata/partials/dashboard_ai_gone.html"


def _store(request, workspace):
    """This browser's store of the workspace (its tables and drafts). Raises AskProblem."""
    return ask.chat_store(request, workspace)


def _draft(request, pk: int, draft_id: str):
    """(workspace, store, draft). Raises AskProblem or DraftProblem (plain messages)."""
    workspace = _own(request, pk, access.EDIT)
    store = _store(request, workspace)
    return workspace, store, dashboard_ai.get_draft(store, draft_id)


def _urls(workspace, draft) -> dict:
    def url(name):
        return reverse(f"findata:dashboard_ai_{name}", args=[workspace.pk, draft.draft_id])

    names = ("page", "ask", "status", "cancel", "undo", "save", "frame", "query", "csv")
    return {f"{name}_url": url(name) for name in names}


def _chat_context(request, workspace, store, draft, **extra) -> dict:
    with store.lock:  # the background job changes the draft
        turns = list(draft.turns)
        job = draft.job
        context = {
            "workspace": workspace,
            "draft": draft,
            "turns": turns,
            "job": job,
            "seconds": job.seconds if job else 0,
            "has_page": bool(draft.page),
            "can_undo": draft.can_undo,
            "undo_left": len(draft.pages) - draft.floor,
            "version": draft.version,
            "warnings": list(draft.warnings),
            "send_rows": draft.send_rows,
        }
    settings = _ai_settings(request)
    if not context["has_page"] and not context["turns"] and not context["job"]:
        context["ideas"] = dashboard_ai.ideas(store)
    return {
        **context,
        **_urls(workspace, draft),
        "ai_settings": settings,
        "dashboard_model": (settings.dashboard_model or settings.model) if settings else "",
        "max_name": dashboards.MAX_NAME,
        "max_request": dashboard_ai.MAX_REQUEST,
        "sample_rows": dashboard_ai.SAMPLE_ROWS,
        **extra,
    }


def _save_context(workspace, draft, **extra) -> dict:
    return {
        "workspace": workspace,
        "draft": draft,
        "has_page": bool(draft.page),
        "max_name": dashboards.MAX_NAME,
        **_urls(workspace, draft),
        **extra,
    }


def _gone(request, workspace, problem: str) -> HttpResponse:
    """The draft (or the workspace's tables) can't be used: say so where the chat was."""
    logger.info("Make with AI on workspace %s: %s", workspace.pk, problem)
    response = render(request, GONE_CHAT, {"workspace": workspace, "problem": problem})
    response["HX-Retarget"] = "#dash-ai-chat"  # also from 💾 Save, which targets its own box
    response["HX-Reswap"] = "outerHTML"
    return response


@require_POST
@company_required()
def dashboard_ai_new(request, pk: int):
    """✨ Make with AI: a new draft (from a saved dashboard when "dashboard" is given)."""
    workspace = _own(request, pk, access.EDIT)
    dashboard, wanted = None, request.POST.get("dashboard", "")
    if wanted:
        dashboard = (
            workspace.dashboards.filter(pk=int(wanted)).first() if wanted.isdigit() else None
        )
        if dashboard is None:
            logger.info("Fine-tune on workspace %s: no dashboard %r", workspace.pk, wanted[:20])
            raise Http404("No such dashboard")
    try:
        store = _store(request, workspace)
    except ask.AskProblem as error:
        logger.info("Make with AI on workspace %s refused: %s", workspace.pk, error)
        messages.error(request, str(error))
        return redirect("findata:workspace_dashboards", pk=workspace.pk)
    draft = dashboard_ai.new_draft(store, dashboard)
    return redirect("findata:dashboard_ai_page", pk=workspace.pk, draft_id=draft.draft_id)


@require_GET
@company_required()
def dashboard_ai_page(request, pk: int, draft_id: str):
    workspace = _own(request, pk, access.EDIT)
    context = {
        "base_template": conf.get("BASE_TEMPLATE"),
        "company": request.findata_company,
        "workspace": workspace,
        "ai_setup_url": f"{reverse('transform_data:ai_dialog')}?place=rules",
    }
    try:
        store = _store(request, workspace)
        draft = dashboard_ai.get_draft(store, draft_id)
    except (ask.AskProblem, dashboard_ai.DraftProblem) as error:
        return render(request, PAGE, {**context, "problem": str(error)})
    return render(
        request,
        PAGE,
        {
            **context,
            **_chat_context(request, workspace, store, draft),
            **_save_context(workspace, draft),
            "version_name": getattr(store, "ask_version", ""),
        },
    )


@require_POST
@company_required()
def dashboard_ai_ask(request, pk: int, draft_id: str):
    """Send a request: the AI starts in the background; the chat shows "Working…"."""
    workspace = _own(request, pk, access.EDIT)
    try:
        workspace, store, draft = _draft(request, pk, draft_id)
    except (ask.AskProblem, dashboard_ai.DraftProblem) as error:
        return _gone(request, workspace, str(error))
    text = request.POST.get("request", "").replace("\r\n", "\n").strip()
    send_rows = bool(request.POST.get("send_rows"))
    settings, problem = _ai_settings(request), ""
    if not text:
        problem = "Say what the dashboard should show, e.g. “Monthly sales with a Region filter”."
    elif len(text) > dashboard_ai.MAX_REQUEST:
        problem = f"Keep the request under {dashboard_ai.MAX_REQUEST:,} characters."
    elif settings is None:
        problem = "Set up the AI first: click ⚙ Settings, paste your key and pick a model."
    else:
        try:
            system = dashboard_ai.system_prompt(
                store, workspace, request.findata_company.name, send_rows
            )
            dashboard_ai.start(store, draft, settings, system, text, send_rows)
            text = ""
        except (dashboard_ai.DraftProblem, dashboards.DashboardProblem) as error:
            problem = str(error)
    if problem:
        logger.info("Make with AI on workspace %s refused: %s", workspace.pk, problem)
        extra = {"problem": problem, "text": text, "send_rows": send_rows}  # keep the tick
    else:
        extra = {}
    return render(request, CHAT, _chat_context(request, workspace, store, draft, **extra))


@require_GET
@company_required()
def dashboard_ai_status(request, pk: int, draft_id: str):
    """The chat again (asked every 2 seconds while the AI works)."""
    workspace = _own(request, pk, access.EDIT)
    try:
        workspace, store, draft = _draft(request, pk, draft_id)
    except (ask.AskProblem, dashboard_ai.DraftProblem) as error:
        return _gone(request, workspace, str(error))
    return render(request, CHAT, _chat_context(request, workspace, store, draft, polling=True))


@require_POST
@company_required()
def dashboard_ai_cancel(request, pk: int, draft_id: str):
    workspace = _own(request, pk, access.EDIT)
    try:
        workspace, store, draft = _draft(request, pk, draft_id)
    except (ask.AskProblem, dashboard_ai.DraftProblem) as error:
        return _gone(request, workspace, str(error))
    dashboard_ai.cancel(store, draft)
    return render(request, CHAT, _chat_context(request, workspace, store, draft))


@require_POST
@company_required()
def dashboard_ai_undo(request, pk: int, draft_id: str):
    workspace = _own(request, pk, access.EDIT)
    try:
        workspace, store, draft = _draft(request, pk, draft_id)
    except (ask.AskProblem, dashboard_ai.DraftProblem) as error:
        return _gone(request, workspace, str(error))
    problem = ""
    try:
        dashboard_ai.undo(store, draft)
    except dashboard_ai.DraftProblem as error:
        logger.info("Undo on draft %s refused: %s", draft.draft_id, error)
        problem = str(error)
    return render(request, CHAT, _chat_context(request, workspace, store, draft, problem=problem))


@require_POST
@company_required()
def dashboard_ai_save(request, pk: int, draft_id: str):
    """💾 Save: a new dashboard (a name), or over the saved one it came from ("over"), with a
    warning when someone else saved that one after the draft started (Q7). The page is checked
    again: the data may have changed since the AI made it."""
    workspace = _own(request, pk, access.EDIT)
    try:
        workspace, store, draft = _draft(request, pk, draft_id)
    except (ask.AskProblem, dashboard_ai.DraftProblem) as error:
        return _gone(request, workspace, str(error))
    with store.lock:
        page, working = draft.page, draft.working
    over = request.POST.get("mode") == "over" and draft.dashboard_pk is not None
    name = request.POST.get("name", "")
    problem = ""
    if working:
        problem = "Wait until the AI has finished, or Cancel, then save."
    elif not page:
        problem = "There is nothing to save yet: ask the AI to make the dashboard first."
    else:
        problems = dashboard_ai.check_page(store, page)
        if problems:
            problem = "Nothing was saved. " + " · ".join(problems[:5])
    if problem:
        logger.info("Save of draft %s refused: %s", draft.draft_id, problem)
        return render(request, SAVE, _save_context(workspace, draft, problem=problem, name=name))
    user = str(request.user)
    if over:
        dashboard = workspace.dashboards.filter(pk=draft.dashboard_pk).first()
        if dashboard is None:
            problem = "The dashboard was deleted meanwhile. Save it as a new one."
            logger.info("Save over of draft %s refused: dashboard deleted", draft.draft_id)
            return render(request, SAVE, _save_context(workspace, draft, problem=problem))
        if dashboard.changed_at != draft.base_changed_at and not request.POST.get("confirm"):
            logger.info("Save over of draft %s: changed meanwhile, asking", draft.draft_id)
            return render(
                request, SAVE, _save_context(workspace, draft, clash=dashboard, name=name)
            )
    else:
        name, problem = _clean_name(workspace, name)
        if problem:
            logger.info("Save of draft %s refused: %s", draft.draft_id, problem)
            return render(request, SAVE, _save_context(workspace, draft, problem=problem))
        dashboard = Dashboard(workspace=workspace, name=name, created_by=user)
    dashboard.html, dashboard.queries = page, dashboards.parse_queries(page)
    dashboard.source, dashboard.changed_by = "ai", user
    try:
        with transaction.atomic():
            dashboard.save()
    except IntegrityError:
        logger.info("Dashboard name %r taken in workspace %s meanwhile", name, workspace.pk)
        problem = f"“{workspace.name}” already has a dashboard called “{name}”."
        return render(request, SAVE, _save_context(workspace, draft, problem=problem, name=name))
    with store.lock:  # Save again now saves over this one
        draft.dashboard_pk, draft.dashboard_name = dashboard.pk, dashboard.name
        draft.base_changed_at, draft.name = dashboard.changed_at, dashboard.name
    logger.info(
        "Dashboard %s of workspace %s saved from draft %s by %s",
        dashboard.pk, workspace.pk, draft.draft_id, user,
    )  # fmt: skip
    open_url = reverse("findata:workspace_dashboard", args=[workspace.pk, dashboard.pk])
    return render(
        request, SAVE, _save_context(workspace, draft, saved=dashboard, open_url=open_url)
    )


@require_GET
@xframe_options_sameorigin
@company_required()
def dashboard_ai_frame(request, pk: int, draft_id: str):
    """The draft's page with the current data, in the same safety box as a saved dashboard."""
    workspace = _own(request, pk, access.EDIT)
    try:
        workspace, store, draft = _draft(request, pk, draft_id)
        with store.lock:  # the page and its name as they are now (the AI may add one any time)
            page = draft.page
            name = draft.name or draft.dashboard_name or "New dashboard"
        if not page:
            return framed(render(request, EMPTY, {}).content.decode())
        data, notes = dashboards.refresh(store, dashboard_ai.queries_of(page))
        content = dashboards.render(page, data, notes, page_info(workspace, store, name))
    except (ask.AskProblem, dashboard_ai.DraftProblem) as error:
        logger.info("Preview of draft %s not shown: %s", draft_id, error)
        content = render(request, GONE, {"problem": str(error)}).content.decode()
    return framed(content)


@require_POST
@company_required()
def dashboard_ai_query(request, pk: int, draft_id: str):
    workspace, queries = _preview_queries(request, pk, draft_id)
    return linked_answer(request, workspace, queries, f"draft {draft_id}")


@require_POST
@company_required()
def dashboard_ai_csv(request, pk: int, draft_id: str):
    workspace, queries = _preview_queries(request, pk, draft_id)
    return linked_csv(request, workspace, queries, f"draft {draft_id}")


def _preview_queries(request, pk: int, draft_id: str):
    """The draft's queries (none when it is gone: the query is then refused as unknown)."""
    workspace = _own(request, pk, access.EDIT)
    try:
        workspace, store, draft = _draft(request, pk, draft_id)
    except (ask.AskProblem, dashboard_ai.DraftProblem) as error:
        logger.info("Preview query of draft %s refused: %s", draft_id, error)
        return workspace, []
    with store.lock:
        page = draft.page
    return workspace, dashboard_ai.queries_of(page)
