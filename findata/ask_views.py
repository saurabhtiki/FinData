"""Ask AI about a workspace (Phase 24): the chat page, Ask, New chat, and each answer's table
(sort, search, pages, CSV) or chart (drawn in the browser by static/findata/ask_chart.js). Anyone who can open the company's workspaces may ask: asking never
changes data and never takes the edit lock. The logic is in findata.ask.
Phase 25: 📝 Notes for the AI, saved with the workspace; anyone who may ask may edit them."""

import logging
from datetime import date, datetime
from decimal import Decimal

from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST
from django_datatable.datatable import CHOICE, DATE, NUMBER, TEXT, YES_NO, Column, RowsTable

from . import access, ask, conf
from .models import Workspace
from .transform import conf as transform_conf
from .transform.ai.providers import AiFailed
from .views import company_required

logger = logging.getLogger(__name__)

PAGE = "findata/workspace_ask.html"
CHAT = "findata/partials/ask_chat.html"
TABLE = "findata/partials/ask_table.html"
NOTES = "findata/partials/ask_notes.html"


def _own(request, pk: int, wanted: str = access.VIEW) -> Workspace:
    """View on the workspace is enough to ask questions and keep its AI notes (Phase 39)."""
    return access.own_workspace(request, pk, wanted)


def _ai_settings(request):
    """The browser's one AI setup (shared with Transform and Errors & flags), or None."""
    from .transform.state import registry

    if not transform_conf.get("AI_PROVIDERS"):
        return None
    return registry.ai_settings_for(request)


def _context(request, workspace: Workspace, **extra) -> dict:
    """The chat: its turns (each with its table), the AI setup and any problem."""
    store, problem = extra.pop("store", None), extra.pop("problem", "")
    if store is None and not problem:
        try:
            store = ask.chat_store(request, workspace)
        except ask.AskProblem as error:
            logger.info("Ask AI page for workspace %s: %s", workspace.pk, error)
            problem = str(error)
    items = [
        {
            "turn": turn,
            "table": _answer_table(request, workspace, turn),
            "chart_id": f"ask-chart-{turn.turn_id}",
        }
        for turn in (ask.turns(store) if store else [])
    ]
    return {
        "base_template": conf.get("BASE_TEMPLATE"),
        "company": request.findata_company,
        "workspace": workspace,
        "version": getattr(store, "ask_version", ""),
        "has_tables": bool(getattr(store, "ask_sources", None)),
        "items": items,
        "ai_settings": _ai_settings(request),
        "ai_setup_url": f"{reverse('transform_data:ai_dialog')}?place=rules",
        "problem": problem,
        "ask_url": reverse("findata:workspace_ask_question", args=[workspace.pk]),
        "new_chat_url": reverse("findata:workspace_ask_new", args=[workspace.pk]),
        "keep_messages": transform_conf.get("AI_CHAT_MESSAGES"),
        "rows_to_ai": ask.ROWS_TO_AI,
        "max_rows": ask.MAX_ROWS,
        "max_question": ask.MAX_QUESTION,
        "suggestions": getattr(store, "ask_suggestions", []),
        "notes_url": reverse("findata:workspace_ask_notes", args=[workspace.pk]),
        "max_notes": ask.MAX_NOTES,
        **extra,
    }


@require_GET
@company_required()
def workspace_ask(request, pk: int):
    workspace = _own(request, pk)
    return render(request, PAGE, _context(request, workspace))


@require_POST
@company_required()
def workspace_ask_question(request, pk: int):
    """Ask: the AI writes a query, it runs, the AI explains. Answers the chat part."""
    workspace = _own(request, pk)
    question = " ".join(request.POST.get("question", "").split())
    settings, store, problem, sql = _ai_settings(request), None, "", ""
    if not question:
        problem = "Type a question in the box first."
    elif len(question) > ask.MAX_QUESTION:
        problem = f"Keep the question under {ask.MAX_QUESTION:,} characters."
    elif settings is None:
        problem = "Set up the AI first: click ⚙ Settings, paste your key and pick a model."
    else:
        try:
            store = ask.chat_store(request, workspace)
            ask.ask(
                store,
                settings,
                question,
                transform_conf.get("AI_TIMEOUT"),
                transform_conf.get("AI_CHAT_MESSAGES"),
                workspace.ai_notes,
            )
            question = ""  # answered: the box is empty again
        except ask.AskProblem as error:
            problem, sql = str(error), error.sql
        except AiFailed as error:  # logged in ai.providers, never the key
            problem = f"{error} Check ⚙ Settings if it keeps happening."
    if problem:
        logger.info("Ask AI on workspace %s refused: %s", workspace.pk, problem)
    return render(
        request,
        CHAT,
        _context(
            request, workspace, store=store, problem=problem, problem_sql=sql, question=question
        ),
    )


@require_POST
@company_required()
def workspace_ask_new(request, pk: int):
    """New chat: forget the questions and answers (the AI setup stays)."""
    workspace = _own(request, pk)
    try:
        store = ask.chat_store(request, workspace)
    except ask.AskProblem as error:
        return render(request, CHAT, _context(request, workspace, problem=str(error)))
    ask.new_chat(store)
    return render(request, CHAT, _context(request, workspace, store=store))


@require_POST
@company_required()
def workspace_ask_notes(request, pk: int):
    """Save the workspace's notes for the AI. Answers the notes box, saying it was saved."""
    workspace = _own(request, pk)  # read-only people may keep notes too (Phase 25)
    # The browser sends a line break as two characters; its counter and maxlength count one
    notes = request.POST.get("notes", "").replace("\r\n", "\n").strip()
    context = {"workspace": workspace, "max_notes": ask.MAX_NOTES}
    if len(notes) > ask.MAX_NOTES:
        problem = f"Keep the notes under {ask.MAX_NOTES:,} characters (they have {len(notes):,})."
        logger.info("Ask AI notes of workspace %s refused: too long", workspace.pk)
        return render(request, NOTES, {**context, "notes": notes, "problem": problem})
    workspace.ai_notes, workspace.ai_notes_by = notes, str(request.user)
    workspace.save(update_fields=["ai_notes", "ai_notes_by"])
    logger.info("Ask AI notes of workspace %s saved by %s", workspace.pk, request.user)
    return render(
        request,
        NOTES,
        {**context, "notes": notes, "saved": True, "changed_by": workspace.ai_notes_by},
    )


@require_GET
@company_required()
def workspace_ask_rows(request, pk: int, turn_id: str):
    """One answer's table: a click inside it (sort, search, page) or its CSV."""
    workspace = _own(request, pk)
    try:
        store = ask.chat_store(request, workspace)
    except ask.AskProblem as error:
        return render(request, TABLE, {"gone": str(error)})
    turn = next((turn for turn in ask.turns(store) if turn.turn_id == turn_id), None)
    if turn is None:
        logger.info("Ask AI: answer %s of workspace %s is gone", turn_id, workspace.pk)
        gone = "This answer is gone (the chat was cleared). Ask again."
        return render(request, TABLE, {"gone": gone})
    table = _answer_table(request, workspace, turn)
    if table is None:
        return render(request, TABLE, {"gone": "This answer has no table."})
    if table.wants_csv:
        logger.info("Ask AI: CSV of an answer of workspace %s downloaded", workspace.pk)
        return table.csv_response(f"{_file_name(workspace.name)}-answer.csv")
    return render(request, TABLE, {"table": table})


def _file_name(text: str) -> str:
    kept = "".join(char if char.isalnum() else "-" for char in text.lower())
    return "-".join(part for part in kept.split("-") if part)[:60] or "workspace"


def _answer_table(request, workspace: Workspace, turn: ask.Turn) -> RowsTable | None:
    """The answer's rows through django-datatable, or None when it shows no table."""
    if not turn.shows_table:
        return None
    keys = [f"c{index}" for index in range(len(turn.columns))]
    columns = [
        _column(key, name, [row[index] for row in turn.rows])
        for index, (key, name) in enumerate(zip(keys, turn.columns, strict=True))
    ]
    texts = {column.name for column in columns if column.type == TEXT}
    rows = [
        {
            key: _as_text(value) if key in texts else value
            for key, value in zip(keys, row, strict=True)
        }
        for row in turn.rows
    ]
    return RowsTable(
        request.GET,  # the settings stay in the table's links, not the session
        rows,
        columns,
        table_id=f"ask-{turn.turn_id}",
        base_url=reverse("findata:workspace_ask_rows", args=[workspace.pk, turn.turn_id]),
        default_sort=(),
        search_fields=tuple(keys),
        search_placeholder="Search this answer",
        noun="rows",
        push_url=False,
        default_per_page=10,
    )


def _column(key: str, name: str, values: list) -> Column:
    """The column's type from what it holds: numbers, dates (no time), yes / no, or text."""
    filled = [value for value in values if value is not None]
    if filled and all(isinstance(value, bool) for value in filled):
        return Column(key, name, type=CHOICE, choices=YES_NO)
    if filled and all(
        isinstance(value, (int, float, Decimal)) and not isinstance(value, bool) for value in filled
    ):
        return Column(key, name, type=NUMBER)
    if filled and all(
        isinstance(value, date) and not isinstance(value, datetime) for value in filled
    ):
        return Column(key, name, type=DATE)
    return Column(key, name, type=TEXT)


def _as_text(value):
    """A text column's cell: a date with a time as dd-mm-yyyy hh:mm, anything else as text."""
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, datetime):
        return value.strftime("%d-%m-%Y %H:%M")
    if isinstance(value, date):
        return value.strftime("%d-%m-%Y")
    return str(value)
