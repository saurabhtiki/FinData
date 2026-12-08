"""The AI's answer, read into steps the user reviews before accepting.

    reply = parse_reply(text)                    # the JSON, even inside ```json fences
    proposal = read_proposal(reply, request, tables)
    check_steps(proposal.steps, tables)           # dry run on a copy: errors per step

Each step is built exactly like the "Add a step" form builds one (same defaults, same
checks), so an accepted AI step is an ordinary step.
"""

import json
import logging
import re
import uuid
from dataclasses import dataclass, field

from ..engine.exceptions import TransformError
from ..engine.params import ROW_KINDS, ParamKind, ParamSpec, collect_params, default_value
from ..engine.pipeline import (
    TransformStep,
    apply_steps_with_report,
    describe_step,
    make_step,
    suggested_output_name,
    validate_step,
)
from ..engine.registry import OPERATION_REGISTRY, get_operation
from ..engine.workspace import NamedFrame, columns_of
from .providers import AiFailed

logger = logging.getLogger(__name__)

MAX_STEPS = 20  # more than this in one answer is a runaway reply
MAX_CHOICES = 8
_FENCE = re.compile(r"^```[a-zA-Z]*\s*|\s*```$")
_LIST_KINDS = {ParamKind.COLUMNS, ParamKind.CHOICES}
_SINGLE_KINDS = {ParamKind.COLUMN, ParamKind.CHOICE, ParamKind.TEXT, ParamKind.EXPRESSION}

UNREADABLE = (
    "The AI's answer was not in the form this app needs. Try again, or pick a stronger model "
    "(click Change)."
)


@dataclass
class ProposedStep:
    step: TransformStep | None  # None: the AI named a step type this app doesn't have
    explain: str = ""
    problem: str = ""  # a setting is missing or wrong (Edit fixes it)
    error: str = ""  # why it can't run here (worked out again after every change)
    note: str = ""  # a warning from the dry run, e.g. "3 values were not numbers"

    @property
    def ok(self) -> bool:
        return self.step is not None and not self.problem and not self.error


@dataclass
class Proposal:
    request: str
    steps: list[ProposedStep] = field(default_factory=list)
    explain: str = ""
    question: str = ""
    choices: list[str] = field(default_factory=list)
    proposal_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    # The last dry run: the tables before each step, and the tables it ran on.
    before: list = field(default_factory=list, repr=False)
    checked_on: object = field(default=None, repr=False)
    retried: bool = False  # the first answer was wrong; this is the AI's second try

    @property
    def ready(self) -> bool:
        """Every step can run, so Accept may add them."""
        return bool(self.steps) and all(item.ok for item in self.steps)

    @property
    def problems(self) -> list[str]:
        """ "Step 2: Table “sales” has no column “Revenue”." for each step that can't run."""
        return [
            f"Step {number}: {item.problem or item.error}"
            for number, item in enumerate(self.steps, 1)
            if not item.ok
        ]


@dataclass
class ChatTurn:
    """One message of the chat with the AI."""

    role: str  # "user" or "assistant"
    content: str  # sent to the AI next time: the request words, or the AI's JSON answer
    shown: str  # what the dialog shows
    choices: list[str] = field(default_factory=list)  # an AI question's answers (buttons)


def parse_reply(text: str) -> dict:
    """The JSON object in the AI's answer. Weaker models wrap it in ```json fences or add a
    sentence around it; both are tolerated. Raises AiFailed."""
    text = _FENCE.sub("", text.strip())
    start, end = text.find("{"), text.rfind("}")
    try:
        reply = json.loads(text[start : end + 1]) if start != -1 and end > start else None
    except ValueError:
        reply = None
    if not isinstance(reply, dict):
        logger.info("AI answer was not a JSON object (%s characters)", len(text))
        raise AiFailed(UNREADABLE)
    return reply


def read_proposal(reply: dict, request: str, tables: dict[str, NamedFrame]) -> Proposal:
    """Steps (built and checked on a copy of `tables`) or a question. Raises AiFailed."""
    proposal = Proposal(request=request, explain=_text(reply.get("explain")))
    items = reply.get("steps")
    if isinstance(items, list) and items:
        if len(items) > MAX_STEPS:
            logger.info("AI suggested %s steps; refused", len(items))
            raise AiFailed(
                f"The AI suggested {len(items)} steps at once. Ask for one part of the job."
            )
        proposal.steps = [_proposed(item, tables) for item in items]
        proposal.before = check_steps(proposal.steps, tables)
        return proposal
    question = _text(reply.get("question"))
    if question:
        proposal.question = question
        choices = reply.get("choices")
        if isinstance(choices, list):
            proposal.choices = [_text(choice) for choice in choices if _text(choice)][:MAX_CHOICES]
        return proposal
    logger.info("AI answer had neither steps nor a question")
    raise AiFailed("The AI suggested no steps. Try saying it another way.")


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _proposed(item, tables: dict[str, NamedFrame]) -> ProposedStep:
    if not isinstance(item, dict):
        return ProposedStep(
            step=None, problem="The AI sent this step in a form the app can't read."
        )
    explain = _text(item.get("explain"))
    operation = str(item.get("operation", ""))
    if operation not in OPERATION_REGISTRY or not OPERATION_REGISTRY[operation].ai_ready:
        logger.info("AI suggested an unknown step type %r", operation)
        return ProposedStep(
            step=None,
            explain=explain,
            problem=f"The AI suggested a step this app doesn't have (“{operation[:60]}”).",
        )
    step, problem = build_step(operation, item, tables)
    if problem:
        logger.info("AI step %s has a problem: %s", operation, problem)
    return ProposedStep(step=step, explain=explain, problem=problem)


def build_step(
    operation: str, item: dict, tables: dict[str, NamedFrame]
) -> tuple[TransformStep, str]:
    """(step, problem) from the AI's {"inputs", "params", "output"}, filled in like the step
    form does it: missing optional settings get their defaults, values get their proper type.
    `problem` = why the settings are not right yet ("'Formula' is needed …"), else ""."""
    spec = get_operation(operation)
    given_inputs = item.get("inputs") if isinstance(item.get("inputs"), dict) else {}
    inputs: dict = {}
    for role in spec.inputs:
        value = given_inputs.get(role.name)
        if role.multi:
            values = value if isinstance(value, list) else [value]
            inputs[role.name] = [str(name) for name in values if isinstance(name, str) and name]
        else:
            if isinstance(value, list):
                value = value[0] if value else ""
            inputs[role.name] = str(value) if isinstance(value, str) else ""
    given = item.get("params") if isinstance(item.get("params"), dict) else {}
    shaped = {
        param.name: _shape(param, given[param.name]) for param in spec.params if param.name in given
    }
    params, problem = _collect(
        spec.params, {param.name: default_value(param, shaped) for param in spec.params}
    )

    output = item.get("output") if isinstance(item.get("output"), dict) else {}
    mode = output.get("mode") if output.get("mode") in ("in_place", "new") else spec.default_output
    if mode == "new":
        name = output.get("name") if isinstance(output.get("name"), str) else ""
        name = name.strip() or suggested_output_name(spec, inputs, tables)
    else:  # in place: the answer replaces the first input table
        first = inputs.get(spec.primary_role)
        name = (first[0] if isinstance(first, list) and first else first) or ""
    return make_step(operation, inputs, params, mode, str(name)), problem


def recheck_settings(item: ProposedStep) -> None:
    """Read the step's settings again after one was changed; sets `problem`."""
    if item.step is None:
        return
    spec = get_operation(item.step["operation"])
    saved = item.step.get("params", {})
    item.step["params"], item.problem = _collect(
        spec.params, {param.name: default_value(param, saved) for param in spec.params}
    )


def _collect(specs, raw: dict) -> tuple[dict, str]:
    """collect_params, but a missing or wrong value keeps the step (to fix with Edit)."""
    try:
        return collect_params(specs, raw), ""
    except TransformError as error:
        return {name: value for name, value in raw.items() if value is not None}, str(error)


def _shape(param: ParamSpec, value):
    """The AI's value in the shape the form would post: a list for a list box, rows of
    text for a rows box, one value for a single box."""
    if value is None:
        return None
    if param.kind in _LIST_KINDS:
        values = value if isinstance(value, list) else [value]
        return [_plain(item) for item in values if _plain(item)]
    if param.kind in ROW_KINDS:
        rows = value if isinstance(value, list) else [value]
        keys = ROW_KINDS[param.kind]
        return [
            {key: _plain(row.get(key, "")) for key in keys} for row in rows if isinstance(row, dict)
        ]
    if param.kind in _SINGLE_KINDS:
        if isinstance(value, list):
            value = value[0] if len(value) == 1 else ", ".join(_plain(item) for item in value)
        return _plain(value)
    if param.kind is ParamKind.BOOLEAN and isinstance(value, str):
        return value.strip().lower() in ("true", "yes", "on", "1")
    return value


def _plain(value) -> str:
    """A cell of a rows box or a list box as text ("is one of" lists become "a, b")."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, list):
        return ", ".join(_plain(item) for item in value)
    return str(value)


def check_steps(
    steps: list[ProposedStep], tables: dict[str, NamedFrame]
) -> list[dict[str, NamedFrame]]:
    """Check and dry-run the steps in order on a copy of `tables` (never the real ones).
    Sets each step's `error` / `note`. Returns the tables as they are before each step."""
    workspace = dict(tables)
    before: list[dict[str, NamedFrame]] = []
    for item in steps:
        before.append(workspace)
        item.error = item.note = ""
        if item.step is None or item.problem:
            continue
        try:
            validate_step(item.step, workspace)
        except TransformError as error:
            item.error = str(error)
            continue
        item.error = missing_columns(item.step, workspace)
        if item.error:  # some steps only warn about a missing column; the AI's must exist
            continue
        result, report = apply_steps_with_report(workspace, [item.step])
        last = report[-1] if report else None
        if last is None or not last.ok:
            item.error = last.message if last else "This step could not run."
            continue
        item.note = last.message
        workspace = result
    return before


def missing_columns(step: TransformStep, workspace: dict[str, NamedFrame]) -> str:
    """'Table “sales” has no column “Revenue”.' for a column the step names that isn't
    there (capitals ignored, as formulas do), else ""."""
    spec = get_operation(step["operation"])
    try:
        needed = spec.required_columns(step.get("params", {}))
    except (TransformError, ValueError, TypeError, KeyError, AttributeError) as error:
        logger.info("Could not list the columns step %s needs: %s", spec.operation, error)
        return ""
    for role, columns in needed.items():
        table = step.get("inputs", {}).get(role)
        if not isinstance(table, str):  # a list of tables (Append): checked by the step
            continue
        have = {str(column).casefold() for column in columns_of(workspace, table)}
        missing = [str(c) for c in columns if str(c).strip() and str(c).casefold() not in have]
        if missing:
            names = ", ".join(f"“{column}”" for column in missing)
            return f"Table “{table}” has no column {names}."
    return ""


def headline(item: ProposedStep) -> str:
    """The step list line without its number, e.g. "Joined sales with customers -> merged"."""
    if item.step is None:
        return "A step the app can't use"
    line = describe_step(item.step)
    if item.step.get("output", {}).get("mode") == "new":
        return f"{line} -> {item.step['output']['name']}"
    return line
