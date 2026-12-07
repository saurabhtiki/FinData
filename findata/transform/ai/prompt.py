"""What is sent to the AI: the rules and step types (system), then the tables, the
existing steps, the pinned columns and the request (user message). Never the key."""

import json

import pandas as pd

from ..engine.ops_common import column_kinds
from ..engine.pipeline import TransformStep, step_headline
from ..engine.workspace import NamedFrame
from .catalogue import catalogue_text, formula_text

MAX_CELL_CHARS = 60  # a long note in a sample cell is cut
MAX_COLUMNS = 300  # per table; a wider table is listed in part

_RULES = """You turn a request in plain English into steps for a data app. The app runs the steps;
you never run code. Nothing changes until the user accepts your steps.

Rules:
1. Use only the step types listed below, with their exact operation and param names.
2. Use only the tables and columns in the user's message, spelt exactly. Steps run in order,
   so a later step may use a column or table an earlier step makes.
3. If more than one column could fit and you are not sure which the user means, or the request
   is unclear, ask a question instead of guessing. Give the likely answers as choices.
4. If the steps below can't do it, ask a question that says so and offers what is possible.
5. Pinned columns are the ones the user wants used: prefer them.
6. Add new steps only; don't repeat the existing steps.
7. Use as few steps as possible. Use "in_place" output unless the user asks for a new table or
   the step usually makes one. New column names: short, like the user's words.
8. Earlier messages are the chat so far. If there is a "Current suggestion" and the user asks
   to change it (e.g. "use only DA and HRA"), answer with the whole changed list of steps: it
   replaces the suggestion. A new, unrelated request gets its own steps.
9. Answer with JSON only, no other text, in one of these two forms:
{"steps": [{"operation": "<operation>", "inputs": {"<role>": "<table>"}, "params": {...},
  "output": {"mode": "in_place"} or {"mode": "new", "name": "<new table>"},
  "explain": "<one short sentence for the user>"}],
 "explain": "<one or two short sentences for the user>"}
{"question": "<a short question>", "choices": ["<answer>", "<answer>"]}

Example. Table salary has columns Basic, DA, HRA. Request: total salary = basic + DA + HRA
{"steps": [{"operation": "add_calculated_column", "inputs": {"source": "salary"},
  "params": {"new_column": "Total_Salary", "expression": "[Basic] + [DA] + [HRA]"},
  "output": {"mode": "in_place"}, "explain": "Adds Basic, DA and HRA as Total_Salary."}],
 "explain": "One new column with the total salary."}"""


def system_prompt() -> str:
    return (
        f"{_RULES}\n\n# Step types\n{catalogue_text()}\n\n"
        f"# Functions a formula may use\n{formula_text()}"
    )


def user_message(
    request: str,
    tables: dict[str, NamedFrame],
    steps: list[TransformStep],
    pins: list[tuple[str, str]],
    sample_rows: int,
    suggestion: list[TransformStep] | None = None,
) -> str:
    """The tables as they are now (columns, kinds, and `sample_rows` rows; 0 sends none),
    the existing steps, the suggestion not accepted yet (with the user's edits), the pinned
    (table, column) pairs and the request."""
    parts = ["# Tables now (after the existing steps)"]
    parts += [_table(table, sample_rows) for table in tables.values()]
    parts.append("# Existing steps")
    parts.append(
        "\n".join(step_headline(step, number) for number, step in enumerate(steps)) or "(none)"
    )
    if suggestion:
        parts.append("# Current suggestion (not added yet; the user may ask to change it)")
        parts.append(json.dumps([_step_json(step) for step in suggestion], default=str))
    if pins:
        parts.append("# Pinned columns (use these)")
        parts.append("\n".join(f'- table {table}: "{column}"' for table, column in pins))
    parts.append(f"# Request\n{request}")
    return "\n\n".join(parts)


def fix_message(problems: list[str]) -> str:
    """Sent once when the answer can't be used, so the AI can correct it."""
    listed = "\n".join(f"- {problem}" for problem in problems)
    return (
        f"Your answer can't be used yet:\n{listed}\n"
        "Fix this and send the whole answer again, as JSON only, in one of the two forms."
    )


def _step_json(step: TransformStep) -> dict:
    output = step.get("output", {})
    return {
        "operation": step.get("operation"),
        "inputs": step.get("inputs", {}),
        "params": step.get("params", {}),
        "output": {key: output[key] for key in ("mode", "name") if key in output},
    }


def _table(table: NamedFrame, sample_rows: int) -> str:
    frame = table.frame
    kinds = column_kinds(frame)
    names = [str(column) for column in frame.columns]
    shown = ", ".join(f'"{name}" ({kinds.get(name, "text")})' for name in names[:MAX_COLUMNS])
    if len(names) > MAX_COLUMNS:
        shown += f", … and {len(names) - MAX_COLUMNS} more"
    lines = [f"## {table.name}: {len(frame):,} rows", f"Columns: {shown}"]
    if sample_rows > 0 and len(frame):
        lines.append(f"First {min(sample_rows, len(frame))} rows:")
        for row in frame.head(sample_rows).itertuples(index=False, name=None):
            cells = {
                name: _cell(value) for name, value in zip(names[:MAX_COLUMNS], row, strict=False)
            }
            lines.append(json.dumps(cells, ensure_ascii=False))
    return "\n".join(lines)


def _cell(value) -> str:
    """A sample value as text (dates as dd-mm-yyyy, like the app), cut if long."""
    try:
        if value is None or bool(pd.isna(value)):
            return ""
    except (TypeError, ValueError):  # a list or other odd value in a cell
        pass
    if isinstance(value, pd.Timestamp):
        text = value.strftime("%d-%m-%Y") if value == value.normalize() else str(value)
    elif isinstance(value, float):
        text = f"{value:.10g}"
    else:
        text = str(value)
    return text if len(text) <= MAX_CELL_CHARS else text[: MAX_CELL_CHARS - 1] + "…"
