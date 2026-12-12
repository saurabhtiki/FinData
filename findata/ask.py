"""Ask AI about a workspace (Phase 24): a question in plain words, an answer from the data.

    "Which customer had the highest sales in March?"
      → the AI writes one SELECT → the SQL guard checks it → DuckDB runs it on the workspace's
        tables (as Transform shows them, after the steps) → the AI explains the rows it got.
    The answer is text, plus the rows as a table, or as a chart when the AI picks one (bar,
    hbar, line, pie, scatter, combo); a chart that does not fit the rows is shown as a table.

The AI never sees the tables themselves: only their names, column names and types, the column
descriptions and relationships (Phase 22), the chat so far, and up to ROWS_TO_AI rows of each
answer. A query that fails is sent back once with the reason; a second failure is shown.

Each browser has one chat per workspace, in memory only: a Transform store of its own under the
session key "transform_data_store:ask<id>" (so logout and the idle sweep clear it like any other
store). It reads the current version's saved copy and never takes the edit lock. The provider, key
and model are the browser's one AI setup, shared with Transform and Errors & flags.

Phase 25: the workspace's notes for the AI (Workspace.ai_notes, e.g. "Amounts are in lakhs")
are added after the built-in rules, and the empty chat suggests questions made from the
workspace's own tables and columns (no AI call).
"""

import json
import logging
import math
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

import duckdb
import pandas as pd

from .core.store import MB, ServerBusy
from .models import Workspace
from .rules import sqlguard
from .rules.frames import NUMBER_TYPES, kind_of
from .transform import company_data
from .transform.ai.proposal import parse_reply
from .transform.ai.providers import AiFailed, AiSettings, chat
from .transform.engine.workspace import name_key
from .transform.state import SESSION_KEY, TransformStore, registry
from .transform.workspaces import WorkspaceGone, load_tables, restore

logger = logging.getLogger(__name__)

MAX_QUESTION = 2000
MAX_NOTES = 2000  # characters of the workspace's notes for the AI
SAMPLE_ROWS = 1000  # rows read to tell a column's type for the suggested questions
MAX_ROWS = 10_000  # rows kept for the answer's table
ROWS_TO_AI = 50  # rows of each answer the AI sees, to explain them
MAX_CELL = 60  # a long value sent to the AI is cut
MAX_ANSWER = 3000  # characters of the AI's explanation kept
QUERY_SECONDS = 30
CHART_TYPES = ("bar", "hbar", "line", "pie", "scatter", "combo")
MAX_POINTS = 500  # more rows than this: a table, not a chart
MAX_SERIES = 8  # value columns in one chart (the palette has 8 colours)
MAX_SLICES = 8  # a pie with more slices is drawn as bars
MAX_BARS = 100  # sideways bars, one label each: more than this can't be read
CHART_MISFIT = "The AI's chart did not fit this answer, so here are the rows as a table."
BUSY = (
    "The saved copy is busy just now (it may be being saved by someone else). Try again in a "
    "moment."
)

INSTRUCTIONS = """You answer questions about the user's business data. You see the tables'
names, columns and descriptions, never their rows. To answer, you write ONE DuckDB SELECT; the
app runs it and shows the rows to the user.
Answer with ONE JSON object and nothing else:
  {"sql": "<one DuckDB SELECT>"}
If the question is unclear (e.g. which column holds the sales), answer
  {"question": "<one short question back>"}
If no query is needed (e.g. what a column means), or these tables can't answer it, answer
  {"answer": "<a short plain answer, saying what is missing if anything>"}

SQL rules:
- Read only the tables below, by name in double quotes, e.g. FROM "Sales". Always put column
  names in double quotes. Never read files or other tables; never change anything.
- Name every result column clearly with AS, e.g. SUM("Amount") AS "Total sales".
- Put the rows in the order the user expects (biggest first for "highest" or "top"), and use
  LIMIT when the user asks for a number of rows. Round money to 2 decimals.
- Use the relationships below to join tables.
- A follow-up question builds on the earlier ones: keep what the user did not ask to change.

To show the rows as a chart, add "chart" next to "sql", e.g.
  {"sql": "...", "chart": {"type": "line", "x": "Month", "y": ["Total sales"]}}
- type: "bar" (compare a few groups), "hbar" (bars sideways, for long names or many groups),
  "line" (change over time), "pie" (parts of a whole: one y, at most 8 rows), "scatter" (two
  numbers against each other: x and y are both numbers), "combo" (bars for the first y, lines
  for the others, all on one scale).
- x and y name columns of your SELECT exactly; y columns hold numbers. Sort time in order.
- Add a chart when the user asks for one, or when it clearly helps (a trend over time, a
  comparison of several groups). Never for one value, never above 500 rows. If the user asks
  for a table, give no chart.
"""

NOTES = """
Notes from the people who use this workspace (follow them; the rules above always come first):
{notes}
"""

FIX = (
    "That did not work: {problem}\n"
    "Answer again with ONE JSON object: the SQL fixed, or a question, or an answer."
)

EXPLAIN = """The query found {total} row{s}.{shown}
{rows}
Now answer my question in 1 to 3 plain sentences, using these numbers. No SQL, no JSON, no
table. If nothing was found, say what was looked for and that nothing matched."""


class AskProblem(Exception):
    """The question could not be answered. The message is shown as it is; `sql` is the last
    query tried, if any (shown folded)."""

    def __init__(self, message: str, sql: str = ""):
        super().__init__(message)
        self.sql = sql


@dataclass
class Turn:
    """One question and its answer."""

    question: str
    answer: str
    sql: str = ""
    columns: list[str] = field(default_factory=list)
    rows: list[tuple] = field(default_factory=list)
    total: int = 0
    retried: bool = False
    chart: dict | None = None  # ready to draw (see chart_for); the rows stay a click away
    chart_spec: dict | None = None  # what the AI asked for, sent back with follow-ups
    chart_note: str = ""  # why a chart the AI asked for is shown as a table
    turn_id: str = field(default_factory=lambda: uuid.uuid4().hex[:10])

    @property
    def shows_table(self) -> bool:
        """A table when the answer has more than one row or more than one column."""
        return bool(self.sql) and bool(self.rows) and (len(self.rows) > 1 or len(self.columns) > 1)

    @property
    def cut(self) -> bool:
        return self.total > len(self.rows)

    def for_ai(self) -> list[dict]:
        """The turn as it is sent back to the AI with the next question."""
        said = {"sql": self.sql, "answer": self.answer} if self.sql else {"answer": self.answer}
        if self.chart_spec:
            said["chart"] = self.chart_spec
        return [
            {"role": "user", "content": self.question},
            {"role": "assistant", "content": json.dumps(said, ensure_ascii=False)},
        ]


# ---------- the workspace's tables, in this browser's chat store ----------


def session_key(workspace_pk: int) -> str:
    return f"{SESSION_KEY}:ask{workspace_pk}"


def chat_store(request, workspace: Workspace) -> TransformStore:
    """This browser's chat store for the workspace, holding the current version's tables
    (read again when someone saved since). Raises AskProblem."""
    from .transform_workspaces import version_file

    key = session_key(workspace.pk)
    store = registry.get(request.session.get(key))
    if store is None:
        try:
            registry.check_capacity()  # the tables are about to come into memory
        except ServerBusy as error:
            raise AskProblem(str(error)) from error
        store_id, store = registry.create()
        store.ask_turns = []
        request.session[key] = store_id
    version = workspace.current
    if version is None:
        raise AskProblem("This workspace has no version yet. Open it once, then ask.")
    stamp = (version.pk, version.saved_at)
    if getattr(store, "workspace_stamp", None) == stamp:
        return store
    state = version.state or {}
    try:
        frames = load_tables(version_file(version), state)
    except WorkspaceGone as error:
        raise AskProblem(str(error)) from error
    except (duckdb.Error, OSError) as error:  # another server process holds the file
        logger.exception("Ask AI: workspace %s saved copy not read", workspace.pk)
        raise AskProblem(BUSY) from error
    restore(store, frames, state)
    with store.lock:
        _connect(store)
        store.workspace_stamp = stamp
        store.ask_version = version.name
    store.ask_suggestions = suggestions(store)
    logger.info("Ask AI: workspace %s (%s) read for a chat", workspace.pk, version.name)
    return store


def forget(request, workspace_pk: int) -> None:
    """Drop the chat store (the workspace was deleted)."""
    registry.discard(request.session.pop(session_key(workspace_pk), None))


def _connect(store: TransformStore) -> None:
    """A DuckDB of its own reading the tables after the steps (views over the frames, not
    copies), then locked: no files, no network, no settings."""
    old = getattr(store, "ask_duck", None)
    if old is not None:
        old.close()
    duck = duckdb.connect(":memory:")
    duck.execute(f"SET memory_limit = '{max(store.memory_limit_bytes // MB, 64)}MB'")
    duck.execute("SET temp_directory = ''")
    sources = {}
    for number, (name, table) in enumerate(store.result.items()):
        duck.register(f"t{number}", _readable(table.frame))
        sources[name] = f"SELECT * FROM t{number}"
    sqlguard.lock(duck)
    store.ask_duck, store.ask_sources = duck, sources


def _readable(frame: pd.DataFrame) -> pd.DataFrame:
    """The frame as DuckDB reads it well: text column names, numbers held as text read as
    numbers, mixed columns as text. A shallow copy, made only when something changes."""
    fixes = {}
    for position, name in enumerate(frame.columns):
        column = frame.iloc[:, position]
        if column.dtype != object:
            continue
        inferred = pd.api.types.infer_dtype(column, skipna=True)
        if inferred in NUMBER_TYPES:
            fixes[position] = pd.to_numeric(column, errors="coerce")
        elif inferred not in ("string", "empty", "boolean", "date", "datetime"):
            fixes[position] = column.map(lambda value: None if pd.isna(value) else str(value))
    if not fixes and all(isinstance(name, str) for name in frame.columns):
        return frame
    ready = frame.copy(deep=False)
    ready.columns = [str(name) for name in ready.columns]
    for position, values in fixes.items():
        ready.isetitem(position, values)
    return ready


def describe(store: TransformStore) -> str:
    """What the AI may know: tables, columns with types and descriptions, relationships."""
    with store.lock:
        tables = dict(store.result)
        notes = dict(store.column_notes)
        links = list(store.relationships)
        uploads = getattr(store, "uploads", {})  # a bare store of tables has none
        sources = {name_key(n): t.input_source for n, t in uploads.items()}
    lines = ["Tables:"]
    for name, table in tables.items():
        described = next((n for t, n in notes.items() if name_key(t) == name_key(name)), {})
        lines.append(f'Table "{name}" ({len(table.frame):,} rows):')
        filtered = company_data.filters_text(sources.get(name_key(name)))
        if filtered:  # so the AI doesn't call a part "the total" (Phase 30)
            lines.append(f"  (Holds only the rows where {filtered}.)")
        for column in table.frame.columns:
            series = table.frame[column]
            kind = "yes/no" if pd.api.types.is_bool_dtype(series) else kind_of(series)
            note = described.get(str(column), "").strip()
            lines.append(f'  - "{column}" ({kind})' + (f": {note}" if note else ""))
    if links:
        lines.append("Relationships (parent → child; each parent value can have many children):")
        lines += [
            f'  - "{link["parent_table"]}"."{link["parent_column"]}" → '
            f'"{link["child_table"]}"."{link["child_column"]}"'
            for link in links
        ]
    return "\n".join(lines)


def suggestions(store: TransformStore) -> list[str]:
    """Up to 3 example questions made from the tables' own names (no AI call), e.g.
    "Top 5 Customer by total Amount", "Chart of total Amount by month",
    "How many rows are in Sales?". Worked out once per version read (see chat_store), from the
    first SAMPLE_ROWS rows, so big tables don't slow every answer."""
    with store.lock:
        tables = dict(store.result)
    found = []
    for name, table in tables.items():
        sample = table.frame.head(SAMPLE_ROWS)
        kinds = [  # by position: two columns may share a name
            (str(column), kind_of(sample.iloc[:, position]))
            for position, column in enumerate(sample.columns)
        ]
        numbers = [column for column, kind in kinds if kind == "number"]
        texts = [column for column, kind in kinds if kind == "text"]
        dates = [column for column, kind in kinds if kind == "date"]
        where = f" in {name}" if len(tables) > 1 else ""
        if numbers and texts:
            found.append(f"Top 5 {texts[0]} by total {numbers[0]}{where}")
        if numbers and dates:
            found.append(f"Chart of total {numbers[0]} by month{where}")
        if found:
            break
    if tables:
        found.append(f"How many rows are in {next(iter(tables))}?")
    return found[:3]


# ---------- the chat ----------


def turns(store: TransformStore) -> list[Turn]:
    with store.lock:
        return list(getattr(store, "ask_turns", []))


def new_chat(store: TransformStore) -> None:
    with store.lock:
        store.ask_turns = []


def ask(
    store: TransformStore,
    settings: AiSettings,
    question: str,
    timeout: float,
    keep_messages: int = 10,
    notes: str = "",
) -> Turn:
    """Ask the AI, run its query, have it explain the rows; keep the turn (the last
    keep_messages messages: a question and its answer are two). Raises AskProblem or AiFailed
    (plain messages, never the key)."""
    with store.lock:
        history = [message for turn in getattr(store, "ask_turns", []) for message in turn.for_ai()]
        has_tables = bool(getattr(store, "ask_sources", None))
    if not has_tables:
        raise AskProblem("This workspace has no tables yet. Load a table first, then ask.")
    system = f"{INSTRUCTIONS}\n{describe(store)}"
    if notes.strip():
        system += NOTES.format(notes=notes.strip()[:MAX_NOTES])
    messages = [*history, {"role": "user", "content": question}]
    sql, problem, result, retried, spec = "", "", None, False, None
    for attempt in (1, 2):
        reply_text = chat(settings, system, messages, timeout)
        messages.append({"role": "assistant", "content": reply_text})
        try:
            reply = parse_reply(reply_text)
        except AiFailed:
            reply, problem = {}, "your answer was not one JSON object."
        # A fixed query often leaves the chart out: keep the one asked for first
        sql, spec = _text(reply.get("sql")), reply.get("chart", spec)
        said = _text(reply.get("question")) or _text(reply.get("answer"))
        if not sql and said:
            return _keep(store, Turn(question, said, retried=retried), keep_messages)
        if sql:
            try:
                with store.lock:  # one query at a time on this chat's DuckDB
                    result = sqlguard.run(
                        store.ask_duck, sql, store.ask_sources, {}, QUERY_SECONDS, MAX_ROWS
                    )
                break
            except sqlguard.SqlRefused as error:
                problem = str(error)
        elif not problem:
            problem = 'give "sql", "question" or "answer".'
        if attempt == 1:
            logger.info("Ask AI: the AI's answer can't be used (%s); asking once more", problem)
            messages.append({"role": "user", "content": FIX.format(problem=problem)})
            retried = True
    if result is None:
        logger.info("Ask AI: no working query after a retry: %s", problem)
        raise AskProblem(
            f"The AI could not write a query that works ({problem.rstrip('.')}). "
            "Try asking in another way.",
            sql,
        )
    chart, note = chart_for(spec, list(result.columns), result.rows, result.total)
    turn = Turn(
        question,
        _explain(settings, system, messages, result, timeout),
        sql=sql,
        columns=list(result.columns),
        rows=result.rows,
        total=result.total,
        retried=retried,
        chart=chart,
        chart_spec=spec if chart else None,  # the history says a chart only if one was drawn
        chart_note=note,
    )
    logger.info(
        "Ask AI: %s rows found in %.1f s%s", result.total, result.seconds, " (retried)" * retried
    )
    return _keep(store, turn, keep_messages)


# ---------- charts ----------


def chart_for(spec, columns: list[str], rows: list[tuple], total: int) -> tuple[dict | None, str]:
    """The chart the AI asked for, ready to draw, and a note when it can't be drawn (the rows
    are then shown as a table):

        {"type": "bar", "x": "Region", "y": ["Total sales"]}
          → {"type": "bar", "x_name": "Region", "labels": ["East", "West"],
             "series": [{"name": "Total sales", "values": [120.5, 80.0]}]}

    A scatter's x stays numbers ("x_values"); a pie of more than MAX_SLICES rows (or with
    values below zero) becomes horizontal bars."""
    if not isinstance(spec, dict) or not rows:
        return None, ""
    if total > MAX_POINTS:
        logger.info("Ask AI: %s rows, too many points for a chart", total)
        return None, (
            f"Too many points for a chart ({total:,}; a chart shows up to {MAX_POINTS}), so here "
            "are the rows. Try asking for fewer, e.g. “by month” instead of “by day”."
        )
    kind = _text(spec.get("type")).lower()
    x_name = _text(spec.get("x"))
    y_names = spec.get("y")
    if isinstance(y_names, str):
        y_names = [y_names]
    if (
        kind not in CHART_TYPES
        or x_name not in columns
        or not isinstance(y_names, list)
        or not 0 < len(y_names) <= MAX_SERIES
        or columns.count(x_name) != 1
        or any(not isinstance(name, str) or columns.count(name) != 1 or name == x_name
               for name in y_names)
        or len(set(y_names)) != len(y_names)
        or (kind == "combo" and len(y_names) < 2)
        or (kind in ("pie", "scatter") and len(y_names) != 1)
    ):  # fmt: skip
        logger.info("Ask AI: chart %r does not fit the columns %s", spec, columns)
        return None, CHART_MISFIT
    series = []
    for name in y_names:
        values = _numbers([row[columns.index(name)] for row in rows])
        if values is None:
            logger.info("Ask AI: chart column %r holds no numbers", name)
            return None, CHART_MISFIT
        series.append({"name": name, "values": values})
    x_values = [row[columns.index(x_name)] for row in rows]
    chart = {"type": kind, "x_name": x_name, "series": series}
    if kind == "scatter":
        numbers = _numbers(x_values)
        if numbers is None:
            logger.info("Ask AI: scatter x column %r holds no numbers", x_name)
            return None, CHART_MISFIT
        chart["x_values"] = numbers
        return chart, ""
    chart["labels"] = [_label(value) for value in x_values]
    if kind == "pie" and (
        len(rows) > MAX_SLICES
        or any(value is not None and value < 0 for value in series[0]["values"])
    ):
        chart["type"] = "hbar"
    if chart["type"] == "hbar" and len(rows) > MAX_BARS:
        logger.info("Ask AI: %s sideways bars, too many to read", len(rows))
        return None, (
            f"Too many bars to read ({len(rows):,}; up to {MAX_BARS}), so here are the rows. "
            "Try asking for the top 20, or for bigger groups."
        )
    return chart, ""


def _numbers(values: list) -> list | None:
    """The values as numbers for a chart (blank → None), or None if any is not a number."""
    numbers = []
    for value in values:
        if value is None:
            numbers.append(None)
        elif isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
            return None
        else:
            number = float(value)
            numbers.append(number if math.isfinite(number) else None)
    return numbers if any(number is not None for number in numbers) else None


def _label(value) -> str:
    """An x value as the chart's label."""
    if value is None:
        return "(blank)"
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M")
    return _cell(value)


def _explain(settings, system, messages, result, timeout) -> str:
    """The AI's plain-words answer from the first ROWS_TO_AI rows. If it fails, a plain
    count: the rows are still shown."""
    shown = result.rows[:ROWS_TO_AI]
    note = f" The first {len(shown)} are below." if result.total > len(shown) else ""
    lines = [" | ".join(result.columns)] + [" | ".join(_cell(v) for v in row) for row in shown]
    message = EXPLAIN.format(
        total=f"{result.total:,}", s="" if result.total == 1 else "s", shown=note,
        rows="\n".join(lines),
    )  # fmt: skip
    try:
        text = chat(settings, system, [*messages, {"role": "user", "content": message}], timeout)
    except AiFailed as error:
        logger.info("Ask AI: the explanation failed: %s", error)
        return f"The query found {result.total:,} row{'s' if result.total != 1 else ''}."
    try:  # some models answer in JSON anyway
        reply = parse_reply(text)
        text = _text(reply.get("answer")) or text
    except AiFailed:
        pass
    text = text.strip()
    return text if len(text) <= MAX_ANSWER else text[: MAX_ANSWER - 1] + "…"


def _keep(store: TransformStore, turn: Turn, keep_messages: int) -> Turn:
    keep = max(1, keep_messages // 2)
    with store.lock:
        store.ask_turns = [*getattr(store, "ask_turns", []), turn][-keep:]
    return turn


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _cell(value) -> str:
    """A value as the AI sees it: plain text, cut when long."""
    if value is None:
        return ""
    if isinstance(value, Decimal):
        text = format(value, "f")
    elif isinstance(value, (date, datetime)):
        text = value.isoformat()
    else:
        text = str(value)
    text = " ".join(text.split())
    return text if len(text) <= MAX_CELL else text[: MAX_CELL - 1] + "…"
