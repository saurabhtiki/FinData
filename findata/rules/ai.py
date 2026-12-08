"""Ask AI: a sentence in, a rule out ("customers over their credit limit" → SQL).

The AI sees column names and types, the user's Notes for AI, and the first few rows only when
"Send sample rows" is ticked. Its answer is one JSON object; the SQL
is run once on the real data to be sure it works, and if the SQL guard or DuckDB refuses it, the
AI is told why and gets one more try. Provider, key and model come from `AiSettings` (the same
ones Transform uses); this module does not store them.
"""

import json
import logging
import re
from dataclasses import dataclass, field

from ..models import Dataset, Rule
from ..transform.ai.proposal import parse_reply
from ..transform.ai.providers import AiFailed, AiSettings, chat
from . import engine, frames, sources
from .sqlguard import SqlRefused, parameters, quote

logger = logging.getLogger(__name__)

MAX_HISTORY = 6  # earlier messages of one conversation kept (ask + refinements)
MAX_REQUEST = 2000
MAX_NOTES = 1000  # Notes for AI
SAMPLE_ROWS = 5  # rows sent when "Send sample rows" is ticked
MAX_CELL = 60  # a long sample value is cut
SETTING_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,30}$")
TYPE_WORDS = {
    "text": "text",
    "integer": "whole number",
    "decimal": "number",
    "date": "date",
    "datetime": "date and time",
    "boolean": "yes/no",
}

INSTRUCTIONS = """You write DuckDB SQL that finds rows of the user's data that break a rule.
A rule is an ERROR (a hard condition is broken, e.g. cash balance below 0) or a FLAG (a soft alert
about a possible mistake, e.g. the 5 sales with the lowest margin).
Answer with ONE JSON object and nothing else:
{
  "sql": "<one DuckDB SELECT>",
  "kind": "error" or "flag",
  "name": "<short title, under 60 characters>",
  "explanation": "<2 or 3 plain sentences: what is found, compared with what>",
  "settings": {"<name>": <number or text the user may want to change>}
}
If the request is unclear (e.g. which column holds the price), answer {"question": "<one short question>"}.
If it cannot be done with these datasets, answer {"error": "<short reason naming what is missing>"}.

SQL rules:
- One SELECT (a WITH block is fine). Read only the datasets below, by name in double quotes,
  e.g. FROM "Sales". Always put column names in double quotes. Never read files or other tables.
- Return one row per broken row. Required column: row_key (text). For a rule about single rows use the
  dataset's "_row_key" column: _row_key AS row_key. For a rule about a group (e.g. a customer's total)
  use the group's value as row_key and add TRUE AS is_group.
  Optional columns: message (text, a short reason with the numbers, e.g. 'Margin 2% (limit 5%)'),
  amount (number, the money at stake), details (text).
- Columns of linked datasets are already on the main dataset, named like "customer_id.credit_limit"
  (link column, a dot, the column in the linked dataset). Use them without a join.
  Linked datasets can also be read by their own names.
- Numbers the user may want to change (limits, percentages, N) go in "settings" and are used in the SQL
  as $name, e.g. "amount" > $limit. Never type such a number into the SQL.
- The user may point at a column as @Dataset.column (names with spaces in double quotes), e.g.
  @Sales.amount or @"Sales 2026"."Bill no": that is exactly that column of that dataset.
- A follow-up message changes your previous rule: keep everything the user did not ask to change.
"""


class AskProblem(Exception):
    """The AI could not make a rule. The message is shown to the user as it is."""


@dataclass
class Draft:
    """The AI's answer: a rule to preview and save, or a question to answer first."""

    sql: str = ""
    kind: str = Rule.FLAG
    name: str = ""
    explanation: str = ""
    settings: dict = field(default_factory=dict)
    question: str = ""
    answer_json: str = ""  # the AI's answer as sent back to it in a follow-up
    found: engine.Found | None = None  # the SQL's result on the real data


def describe(dataset: Dataset) -> str:
    """Names and types the AI may see: the dataset, its key, and what it links to."""
    if isinstance(dataset, frames.FrameTarget):  # a Transform Data table
        return frames.describe(dataset)
    keys = " + ".join(column.name for column in dataset.own_key_columns()) or "the row number"
    lines = [f'Main dataset "{dataset.name}", _row_key = {keys}:']
    lines += [
        f'  - "{column.name}" ({TYPE_WORDS[column.data_type]})' for column in dataset.columns.all()
    ]
    linked = sources.link_columns(dataset)
    if linked:
        lines.append("Columns from linked datasets, already on the main dataset:")
        lines += [
            f'  - "{item["name"]}" ({TYPE_WORDS[item["data_type"]]}, '
            f"{item['dataset']} › {item['label']})"
            for item in linked
        ]
        names = sorted({item["dataset"] for item in linked})
        lines.append("Linked datasets readable by name: " + ", ".join(f'"{n}"' for n in names))
    return "\n".join(lines)


MENTION_KINDS = {  # the @ list's icons: # number, Aa text, 📅 date, ✓ yes/no
    "text": "text",
    "integer": "integer",
    "decimal": "number",
    "date": "date",
    "datetime": "date",
    "boolean": "boolean",
    "number": "number",
    "other": "text",
}


def mention_groups(dataset: Dataset) -> list[dict]:
    """What the @ list in the Ask AI boxes offers (names and kinds, never values): the checked
    dataset first, then its linked datasets (or, on Transform, the page's other tables), e.g.
    [{"name": "Sales", "fields": [{"name": "amount", "kind": "number", "help": "Amount · number"}]}]."""

    def field_of(name: str, kind: str, label: str = "") -> dict:
        kind = MENTION_KINDS.get(kind, "text")
        shown = f"{label} · {kind}" if label and label != name else kind
        return {"name": name, "kind": kind, "help": shown}

    if isinstance(dataset, frames.FrameTarget):
        groups = []
        for name, frame in dataset.tables.items():  # the checked table first
            fields = [
                field_of(str(column), frames.kind_of(frame[column])) for column in frame.columns
            ]
            groups.insert(
                0 if name == dataset.name else len(groups), {"name": name, "fields": fields}
            )
        return groups

    def dataset_group(item: Dataset) -> dict:
        fields = [
            field_of(column.name, column.data_type, column.label) for column in item.columns.all()
        ]
        return {"name": item.name, "fields": fields}

    groups = [dataset_group(dataset)]
    seen = {dataset.pk}
    for _, target, _ in sources.links(dataset):
        if target.pk not in seen:
            seen.add(target.pk)
            groups.append(dataset_group(target))
    return groups


def _cell(value) -> str:
    text = engine.text_of(value)
    return text if len(text) <= MAX_CELL else text[: MAX_CELL - 1] + "…"


def sample_rows(dataset: Dataset, count: int = SAMPLE_ROWS) -> str:
    """The first `count` rows of the checked dataset (or Transform table), one JSON object per
    row, for "Send sample rows". Linked columns are included. Raises RuleError (no rows yet)."""
    data = engine.load(dataset, f"SELECT * FROM {quote(dataset.name)}")
    try:
        cursor = data.connection.execute(
            f"SELECT * FROM ({data.sources[dataset.name]}) AS main LIMIT {int(count)}"
        )
        names = [item[0] for item in cursor.description]
        rows = cursor.fetchall()
    finally:
        data.connection.close()
    keep = [index for index, name in enumerate(names) if name != sources.ROW_KEY]
    lines = [f"First {len(rows)} rows of “{dataset.name}”:"]
    lines += [
        json.dumps({names[index]: _cell(row[index]) for index in keep}, ensure_ascii=False)
        for row in rows
    ]
    return "\n".join(lines)


def system_text(dataset: Dataset, notes: str = "", samples: bool = False) -> str:
    """What the AI is told before the question: the rules of the answer, the datasets, the
    user's notes, and sample rows only when asked for."""
    system = INSTRUCTIONS + "\nDatasets:\n" + describe(dataset)
    notes = notes.strip()[:MAX_NOTES]
    if notes:
        system += "\n\nThe user's notes (their words for columns, and other hints):\n" + notes
    if samples:
        system += "\n\n" + sample_rows(dataset)
    return system


def _settings_from(value) -> dict:
    if not isinstance(value, dict):
        return {}
    found = {}
    for name, setting in value.items():
        name = str(name).lower()
        if not SETTING_NAME.match(name):
            raise AskProblem(f"The AI named a setting “{name}”, which can't be used. Try again.")
        if isinstance(setting, bool) or not isinstance(setting, int | float | str):
            raise AskProblem(f"The AI gave the setting “{name}” a value that is not a number.")
        found[name] = setting
    return found


def read_answer(reply: dict) -> Draft:
    """Take the AI's JSON object into a Draft. Raises AskProblem."""
    if reply.get("error"):
        raise AskProblem(f"The AI says this can't be done: {str(reply['error'])[:300]}")
    if reply.get("question"):
        return Draft(question=str(reply["question"])[:500], answer_json=json.dumps(reply))
    sql = reply.get("sql")
    if not isinstance(sql, str) or not sql.strip():
        raise AskProblem("The AI did not send any SQL. Try again in other words.")
    sql = sql.strip().rstrip(";")
    given = _settings_from(reply.get("settings"))
    used = parameters(sql)
    missing = [name for name in used if name not in given]
    if missing:
        raise AskProblem(f"The AI used ${missing[0]} without giving it a value. Try again.")
    kind = str(reply.get("kind") or "").lower()
    return Draft(
        sql=sql,
        kind=Rule.ERROR if kind == "error" else Rule.FLAG,
        name=str(reply.get("name") or "").strip()[:100],
        explanation=str(reply.get("explanation") or "")[:2000],
        settings={name: given[name] for name in used},  # unused settings are dropped
        answer_json=json.dumps(reply, ensure_ascii=False),
    )


def _messages(history: list[tuple[str, str]], text: str) -> list[dict]:
    messages = []
    for earlier, answer in history[-MAX_HISTORY:]:
        messages += [
            {"role": "user", "content": earlier},
            {"role": "assistant", "content": answer},
        ]
    return [*messages, {"role": "user", "content": text}]


def _ask_once(settings, system, history, text, timeout) -> Draft:
    try:
        reply = parse_reply(chat(settings, system, _messages(history, text), timeout))
    except AiFailed as error:
        raise AskProblem(str(error)) from error
    return read_answer(reply)


def ask(
    settings: AiSettings,
    dataset: Dataset,
    text: str,
    history: list[tuple[str, str]] | None = None,
    timeout: float = 60,
    notes: str = "",
    samples: bool = False,
) -> Draft:
    """Ask the AI for a rule on this dataset and try its SQL on the real data. `history` is
    [(request, AI answer JSON)] of this conversation; add `(text, draft.answer_json)` after.
    `notes`: the user's Notes for AI; `samples`: also send the first few rows.
    Raises AskProblem (or RuleError for data problems, e.g. no rows yet) with a plain message."""
    text = text.strip()
    if not text:
        raise AskProblem("Say what to look for, e.g. “sales above the customer's credit limit”.")
    text = text[:MAX_REQUEST]
    history = history or []
    system = system_text(dataset, notes, samples)
    draft = _ask_once(settings, system, history, text, timeout)
    if draft.question:
        return draft
    try:
        draft.found = engine.find(dataset, draft.sql, draft.settings)
    except SqlRefused as refusal:
        logger.info("AI rule SQL refused (%s): one more try", refusal)
        retry = (
            f"{text}\n\nYour SQL did not work: {refusal}\n"
            "Fix it and answer with the same JSON format."
        )
        draft = _ask_once(settings, system, history + [(text, draft.answer_json)], retry, timeout)
        if draft.question:
            return draft
        try:
            draft.found = engine.find(dataset, draft.sql, draft.settings)
        except SqlRefused as second:
            raise AskProblem(f"The AI's rule did not work: {second} Try other words.") from second
    return draft
