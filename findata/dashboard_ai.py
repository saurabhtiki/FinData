"""Make and fine-tune a dashboard with the AI in the app (Phase 29).

    "Monthly sales with a Region filter"   → the AI writes a whole page (HTML + named SQL, the
                                              same format as an uploaded dashboard)
    "Make the bars green"                  → the AI sends only the changes:
                                              {"find": "#3b82f6", "replace": "#16a34a"}

Every page the AI makes is checked like an upload (dashboards.parse_queries and check). A page
that fails goes back to the AI once with the problems (Q8); changes that can't be applied (the
"find" text is not in the page, or is there twice) make the app ask once for the whole page
(Q4). Nothing is saved until 💾 Save: the work is a Draft, kept in this browser's Ask AI store of
the workspace (ask.chat_store), with up to MAX_UNDO steps of ↶ Undo (Q6).

The AI works in a background thread (Q5): a page takes minutes, longer than a web request may
take. The page asks for the draft every 2 seconds; Cancel stops waiting and drops the answer.
The thread never touches the Django database: everything it needs is passed in.

What the AI gets (Q3, Q9): the kit's rules (README) with the 🎨 house style, the schema, the
notes for the AI and the kit's example page; 5 sample rows per table only when ticked; the
current page and the last KEEP_REQUESTS requests of this draft (text only).
"""

import logging
import threading
import uuid
from dataclasses import dataclass, field, replace
from time import monotonic

from django.template.loader import render_to_string

from . import ask, dashboards
from .transform.ai.proposal import parse_reply
from .transform.ai.providers import AiCutOff, AiFailed, AiSettings, chat

logger = logging.getLogger(__name__)

MAX_REQUEST = 2000  # characters of one request
MAX_UNDO = 20  # pages kept for ↶ Undo
KEEP_REQUESTS = 10  # earlier requests sent to the AI (Q9)
SAMPLE_ROWS = 5  # rows per table when "Send 5 sample rows per table" is ticked
MAX_DRAFTS = 5  # drafts kept per workspace in one browser (the oldest goes)
AI_SECONDS = 300  # the wait for one AI answer (Q11)
ANSWER_TOKENS = 16_000  # an answer's length limit (Q11): a whole page fits
MAX_CALLS = 3  # AI calls for one request: the answer, the whole page, one fix
MAX_NAME = dashboards.MAX_NAME
CUT_OFF = "The dashboard got too big for one answer. Ask for fewer things at a time."

INSTRUCTIONS = """You build and change dashboards inside FinData, a finance app. A dashboard is
ONE HTML file with named SQL queries; FinData runs the queries and gives the rows to the page.

The rules below were written for people who download a kit. Here there is no kit:
- "schema.md" means the "Data" part at the end of this message.
- There are no sample files. {rows}
- The logo (when the house style asks for one) is the data: address in
  window.FINDATA_INFO.logo: set an <img>'s src to it in your script.
- "example-dashboard.html" is the example at the end of this message.

Answer with ONE JSON object and nothing else.
A new page, or a big change:
  {{"note": "<one short sentence: what you made>", "name": "<a short dashboard name>",
    "html": "<the whole page>"}}
A small change to the current page: send only the parts that change.
  {{"note": "<one short sentence: what you changed>",
    "changes": [{{"find": "<exact text of the current page>", "replace": "<new text>"}}]}}
  - "find" is copied exactly from the current page (spaces and line breaks too), is long
    enough to appear only once, and the changes are applied in order.
If the request is unclear, ask back instead:
  {{"question": "<one short question>"}}

=== Rules for the page ===
{readme}
=== Data ===
{schema}
{notes}{samples}
=== Example page ===
{example}
"""

ROWS_NO = "You see no data rows: the queries find the values when the page is opened."
ROWS_YES = "A few sample rows of each table are in the Data part, to show what values look like."

NOTES = """
Notes from the people who use this workspace (follow them; the rules above come first):
{notes}
"""

MAKE = "Make this dashboard: {request}"
CHANGE = """Earlier requests for this page (already done):
{earlier}
The current page:
```html
{page}
```
Change it: {request}"""
WHOLE = (
    "These changes could not be applied: {problems} Send the whole page instead, as "
    '{{"note", "html"}}.'
)
FIX = (
    "The page you made does not pass FinData's check: {problems} Fix it: send changes to the "
    'page you just made ({{"note", "changes"}}) or the whole page ({{"note", "html"}}).'
)


class DraftProblem(Exception):
    """Plain message, shown as it is."""


@dataclass
class Turn:
    """One line of the draft's chat: a request and what came of it."""

    request: str
    note: str = ""  # the AI's sentence, or the problem
    kind: str = "done"  # done · question · problem · cancelled
    changed: bool = False  # it made a new page
    undone: bool = False  # ↶ Undo took its page back


@dataclass
class Job:
    request: str
    started: float = field(default_factory=monotonic)
    cancelled: bool = False
    thread: threading.Thread | None = None  # tests wait for it

    @property
    def seconds(self) -> int:
        return int(monotonic() - self.started)


@dataclass
class Draft:
    """A dashboard being made or fine-tuned, in memory until 💾 Save."""

    draft_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    dashboard_pk: int | None = None  # fine-tuning a saved dashboard (Save over it)
    dashboard_name: str = ""
    base_changed_at: object = None  # when it was saved, as this draft started (Q7)
    pages: list[str] = field(default_factory=list)  # the last one is shown; Undo pops it
    floor: int = 0  # pages Undo never takes back (the saved dashboard's own page)
    turns: list[Turn] = field(default_factory=list)
    name: str = ""  # the AI's suggestion, for Save
    send_rows: bool = False
    job: Job | None = None
    version: int = 0  # goes up with every new or undone page: the preview reloads
    warnings: list[str] = field(default_factory=list)

    @property
    def page(self) -> str:
        return self.pages[-1] if self.pages else ""

    @property
    def working(self) -> bool:
        return self.job is not None

    @property
    def can_undo(self) -> bool:
        return len(self.pages) > self.floor and not self.working


# ---------- drafts in the browser's store ----------


def drafts(store) -> dict[str, Draft]:
    with store.lock:
        if not hasattr(store, "dashboard_drafts"):
            store.dashboard_drafts = {}
        return store.dashboard_drafts


def new_draft(store, dashboard=None) -> Draft:
    """A new draft; for a saved dashboard it starts from that page (Undo stops there)."""
    draft = Draft()
    if dashboard is not None:
        draft.dashboard_pk, draft.dashboard_name = dashboard.pk, dashboard.name
        draft.base_changed_at, draft.name = dashboard.changed_at, dashboard.name
        draft.pages, draft.floor = [dashboard.html], 1
    held = drafts(store)
    with store.lock:
        idle = [key for key, kept in held.items() if not kept.working]
        while len(held) >= MAX_DRAFTS and idle:
            held.pop(idle.pop(0))
        held[draft.draft_id] = draft
    logger.info("Dashboard draft %s started (dashboard %s)", draft.draft_id, draft.dashboard_pk)
    return draft


def get_draft(store, draft_id: str) -> Draft:
    draft = drafts(store).get(draft_id)
    if draft is None:
        logger.info("Dashboard draft %s is gone", draft_id)
        raise DraftProblem(
            "This draft is gone: drafts are kept only until you log out or the server restarts. "
            "Start again with ✨ Make with AI."
        )
    return draft


def dashboard_settings(settings: AiSettings) -> AiSettings:
    """The setup with the model for dashboards (Q10)."""
    return replace(settings, model=settings.dashboard_model or settings.model)


# ---------- what the AI is told ----------


def system_prompt(store, workspace, company: str, send_rows: bool) -> str:
    """The kit's rules and data, for the AI in the app. Built in the request (it reads the
    database and templates), then handed to the background job."""
    context, tables, _samples = dashboards.kit_context(store, workspace, company)
    notes = context["notes"]
    return INSTRUCTIONS.format(
        rows=ROWS_YES if send_rows else ROWS_NO,
        readme=render_to_string("findata/dashboard_kit/README.md", context),
        schema=context["schema"],
        notes=NOTES.format(notes=notes[: ask.MAX_NOTES]) if notes else "",
        samples=_sample_rows(tables) if send_rows else "",
        example=dashboards.example_html(tables),
    )


def _sample_rows(tables: dict) -> str:
    lines = ["", f"Sample rows (the first {SAMPLE_ROWS} of each table):"]
    for name, frame in tables.items():
        head = frame.head(SAMPLE_ROWS)
        lines.append(f'Table "{name}":')
        lines.append(" | ".join(str(column) for column in head.columns))
        lines += [
            " | ".join(ask._cell(value) for value in row)
            for row in head.itertuples(index=False, name=None)
        ]
    return "\n".join(lines) + "\n"


def ideas(store) -> list[str]:
    """Up to 4 starter requests made from the workspace's own columns (no AI call, Q12), e.g.
    "Total Amount by month with a Region filter". Kept on the store per version read, like
    Ask AI's suggestions, so a big table is read once."""
    stamp = getattr(store, "workspace_stamp", None)
    cached = getattr(store, "dashboard_ideas", None)
    if cached and cached[0] == stamp:
        return cached[1]
    with store.lock:
        tables = dict(store.result)
    found = []
    for name, table in tables.items():
        sample = table.frame.head(ask.SAMPLE_ROWS)
        kinds = [
            (str(column), ask.kind_of(sample.iloc[:, position]))
            for position, column in enumerate(sample.columns)
        ]
        numbers = [column for column, kind in kinds if kind == "number"]
        texts = [column for column, kind in kinds if kind == "text"]
        dates = [column for column, kind in kinds if kind == "date"]
        if numbers and dates:
            found.append(
                f"Total {numbers[0]} by month" + (f" with a {texts[0]} filter" if texts else "")
            )
        if numbers and texts:
            found.append(f"Cards for total {numbers[0]} and row count, and the top 10 {texts[0]}")
            found.append(f"A pie of {numbers[0]} by {texts[-1]}")
        found.append(
            f"A table of {name} with a search box" + (f" and a {texts[0]} filter" if texts else "")
        )
        if len(found) >= 4:
            break
    found = list(dict.fromkeys(found))[:4]
    store.dashboard_ideas = (stamp, found)
    return found


def _first_message(draft: Draft, request: str) -> str:
    if not draft.page:
        return MAKE.format(request=request)
    done = [turn.request for turn in draft.turns if turn.changed and not turn.undone]
    earlier = done[-KEEP_REQUESTS:]
    listed = "\n".join(f"{number}. {text}" for number, text in enumerate(earlier, 1)) or "(none)"
    return CHANGE.format(earlier=listed, page=draft.page, request=request)


# ---------- the work (background) ----------


def start(
    store, draft: Draft, settings: AiSettings, system: str, request: str, send_rows: bool = False
) -> None:
    """Start the AI on this request in the background. Raises DraftProblem."""
    with store.lock:
        if draft.working:
            raise DraftProblem("The AI is still working on your last request. Wait, or Cancel.")
        draft.send_rows = send_rows
        job = Job(request)
        draft.job = job
        first = _first_message(draft, request)
        base = draft.page
    worker = threading.Thread(
        target=_run,
        args=(store, draft, job, dashboard_settings(settings), system, first, base),
        name=f"dashboard-ai-{draft.draft_id}",
        daemon=True,
    )
    job.thread = worker
    worker.start()
    logger.info("Dashboard draft %s: the AI started on a request", draft.draft_id)


def _run(store, draft: Draft, job: Job, settings, system, first, base) -> None:
    turn = Turn(job.request)
    page, name = "", ""
    try:
        reply, page = make_page(store, settings, system, first, base)
        turn.note = _text(reply.get("note"))[:500]
        if page:
            turn.changed, name = True, _text(reply.get("name"))[:MAX_NAME]
            turn.note = turn.note or "Done."
        else:
            turn.kind, turn.note = "question", _text(reply.get("question"))[:1000]
    except AiCutOff:
        logger.info("Dashboard draft %s: the AI's answer was cut off", draft.draft_id)
        turn.kind, turn.note = "problem", CUT_OFF
    except (AiFailed, DraftProblem) as error:  # AiFailed is logged in providers, never the key
        logger.info("Dashboard draft %s: %s", draft.draft_id, error)
        turn.kind, turn.note = "problem", str(error)
        if isinstance(error, AiFailed):
            turn.note += " Check ⚙ Settings if it keeps happening."
    except Exception:  # the thread must always free the draft
        logger.exception("Dashboard draft %s: the AI work failed", draft.draft_id)
        turn.kind, turn.note = "problem", "Something went wrong while making the page. Try again."
    with store.lock:
        if draft.job is not job or job.cancelled:
            logger.info("Dashboard draft %s: a cancelled answer was dropped", draft.draft_id)
            return
        draft.job = None
        draft.turns.append(turn)
        if page:
            draft.pages.append(page)
            if len(draft.pages) > MAX_UNDO + 1:  # Undo goes back MAX_UNDO pages
                draft.pages.pop(draft.floor)  # the oldest AI page; a saved dashboard's stays
            draft.version += 1
            draft.warnings = dashboards.outside_links(page)
            if not draft.dashboard_pk and not draft.name:
                draft.name = name


def make_page(store, settings, system: str, first: str, base: str) -> tuple[dict, str]:
    """Ask the AI, apply its answer to `base` and check the page: (reply, new page), or
    (reply, "") for a question back. Up to MAX_CALLS calls: changes that don't apply → ask once
    for the whole page; a page that fails the check → send the problems once. Raises
    DraftProblem, AiFailed."""
    messages = [{"role": "user", "content": first}]
    asked_whole = fixed = False
    for _call in range(MAX_CALLS):
        text = chat(settings, system, messages, AI_SECONDS, ANSWER_TOKENS)
        messages.append({"role": "assistant", "content": text})
        try:
            reply = parse_reply(text)
        except AiFailed as error:
            raise DraftProblem(
                "The AI's answer was not in the form FinData needs. Try again, or say it another way."
            ) from error
        if _text(reply.get("question")) and not reply.get("html") and not reply.get("changes"):
            return reply, ""
        try:
            page = apply(base, reply)
        except DraftProblem as error:
            if asked_whole:
                logger.info("Dashboard AI: changes still not applied (%s)", error)
                raise DraftProblem(
                    "The AI's change could not be applied to the page. Try again, or ask for it "
                    "another way."
                ) from error
            asked_whole = True
            logger.info("Dashboard AI: changes not applied (%s); asking for the whole page", error)
            messages.append({"role": "user", "content": WHOLE.format(problems=error)})
            continue
        problems = check_page(store, page)
        if not problems:
            return reply, page
        if fixed:
            raise DraftProblem(
                "The AI could not make a page that passes the check: " + " · ".join(problems[:3])
            )
        fixed, base = True, page
        logger.info("Dashboard AI: the page fails the check; sending the problems back once")
        messages.append({"role": "user", "content": FIX.format(problems=" · ".join(problems[:5]))})
    raise DraftProblem("The AI could not make a working page. Try asking in another way.")


def apply(page: str, reply: dict) -> str:
    """The new page from the AI's answer: its "html", or its "changes" applied in order to
    `page`. Raises DraftProblem naming the change that can't be applied."""
    html = reply.get("html")
    if isinstance(html, str) and html.strip():
        return html.strip()
    changes = reply.get("changes")
    if not page or not isinstance(changes, list) or not changes:
        raise DraftProblem('the answer had no "html" page and no "changes".')
    for number, change in enumerate(changes, 1):
        find = change.get("find") if isinstance(change, dict) else None
        new = change.get("replace") if isinstance(change, dict) else None
        if not isinstance(find, str) or not find or not isinstance(new, str):
            raise DraftProblem(f'change {number} needs "find" and "replace" text.')
        found = page.count(find)
        if found != 1:
            where = "is not in the page" if not found else f"is in the page {found} times"
            raise DraftProblem(f"the find text of change {number} {where}.")
        page = page.replace(find, new, 1)
    return page


def check_page(store, page: str) -> list[str]:
    """What an upload would refuse: too big, no or bad query blocks, queries that don't run."""
    if len(page.encode("utf-8")) > dashboards.MAX_BYTES:
        return [f"the page is over {dashboards.MAX_BYTES // (1024 * 1024)} MB."]
    try:
        queries = dashboards.parse_queries(page)
    except dashboards.DashboardProblem as error:
        return [str(error)]
    return dashboards.check(store, queries)


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


# ---------- the person's buttons ----------


def cancel(store, draft: Draft) -> None:
    with store.lock:
        job = draft.job
        if job is None:
            return
        job.cancelled, draft.job = True, None
        draft.turns.append(Turn(job.request, "Cancelled. Nothing was changed.", kind="cancelled"))
    logger.info("Dashboard draft %s: the AI's work was cancelled", draft.draft_id)


def undo(store, draft: Draft) -> None:
    """Take the last page back (and its request out of what the AI is told)."""
    with store.lock:
        if not draft.can_undo:
            raise DraftProblem("There is nothing to undo.")
        draft.pages.pop()
        draft.version += 1
        draft.warnings = dashboards.outside_links(draft.page) if draft.page else []
        done = [turn for turn in draft.turns if turn.changed and not turn.undone]
        if done:
            done[-1].undone = True
    logger.info("Dashboard draft %s: undo (%s pages left)", draft.draft_id, len(draft.pages))


def queries_of(page: str) -> list[dict]:
    """The page's queries, for the preview ([] when it has none yet or they can't be read)."""
    if not page:
        return []
    try:
        return dashboards.parse_queries(page)
    except dashboards.DashboardProblem as error:
        logger.info("Preview queries not read: %s", error)
        return []
