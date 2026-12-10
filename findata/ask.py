"""Ask AI about a workspace (Phase 24): a question in plain words, an answer from the data.

    "Which customer had the highest sales in March?"
      → the AI writes one SELECT → the SQL guard checks it → DuckDB runs it on the workspace's
        tables (as Transform shows them, after the steps) → the AI explains the rows it got.

The AI never sees the tables themselves: only their names, column names and types, the column
descriptions and relationships (Phase 22), the chat so far, and up to ROWS_TO_AI rows of each
answer. A query that fails is sent back once with the reason; a second failure is shown.

Each browser has one chat per workspace, in memory only: a Transform store of its own under the
session key "transform_data_store:ask<id>" (so logout and the idle sweep clear it like any other
store). It reads the current version's saved copy and never takes the edit lock. The provider, key
and model are the browser's one AI setup, shared with Transform and Errors & flags.
"""

import json
import logging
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
from .transform.ai.proposal import parse_reply
from .transform.ai.providers import AiFailed, AiSettings, chat
from .transform.engine.workspace import name_key
from .transform.state import SESSION_KEY, TransformStore, registry
from .transform.workspaces import WorkspaceGone, load_tables, restore

logger = logging.getLogger(__name__)

MAX_QUESTION = 2000
MAX_ROWS = 10_000  # rows kept for the answer's table
ROWS_TO_AI = 50  # rows of each answer the AI sees, to explain them
MAX_CELL = 60  # a long value sent to the AI is cut
MAX_ANSWER = 3000  # characters of the AI's explanation kept
QUERY_SECONDS = 30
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
    lines = ["Tables:"]
    for name, table in tables.items():
        described = next((n for t, n in notes.items() if name_key(t) == name_key(name)), {})
        lines.append(f'Table "{name}" ({len(table.frame):,} rows):')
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
    messages = [*history, {"role": "user", "content": question}]
    sql, problem, result, retried = "", "", None, False
    for attempt in (1, 2):
        reply_text = chat(settings, system, messages, timeout)
        messages.append({"role": "assistant", "content": reply_text})
        try:
            reply = parse_reply(reply_text)
        except AiFailed:
            reply, problem = {}, "your answer was not one JSON object."
        sql = _text(reply.get("sql"))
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
    turn = Turn(
        question,
        _explain(settings, system, messages, result, timeout),
        sql=sql,
        columns=list(result.columns),
        rows=result.rows,
        total=result.total,
        retried=retried,
    )
    logger.info(
        "Ask AI: %s rows found in %.1f s%s", result.total, result.seconds, " (retried)" * retried
    )
    return _keep(store, turn, keep_messages)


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
