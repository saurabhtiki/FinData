"""Run a saved recipe on new tables, without the page (no Django here).

A host app (e.g. FinData) keeps the recipe and next month's tables, and calls:

    output = run_recipe(recipe, {"Salary master": master_df, "Attendance": attendance_df})

Inputs are matched by the recipe's **table names** (ignoring capitals and spaces), never by
file name, so `may_salary.xlsx` replays a recipe made on `april_salary.xlsx`.
The recipe must have exactly one output table; that table is returned.

A recipe with several outputs (e.g. from My Insights) gives them all:

    tables = run_recipe_tables(recipe, inputs)   # {"sales_clean": df, "customers": df}
"""

import json
import logging

import pandas as pd

from .engine.exceptions import PipelineStorageError, TransformError
from .engine.pipeline import apply_steps_with_report
from .engine.template import SavedPipeline, from_json
from .engine.workspace import NamedFrame, name_key

logger = logging.getLogger(__name__)


class RecipeFailed(Exception):
    """A recipe that can't give its output. `step` is the 1-based failed step, or None."""

    def __init__(self, message: str, step: int | None = None):
        super().__init__(message)
        self.step = step


def read(recipe: dict) -> SavedPipeline:
    """The recipe as a SavedPipeline. Raises RecipeFailed with a plain message."""
    try:
        return from_json(json.dumps(recipe), name=str(recipe.get("name", "")))
    except (PipelineStorageError, TypeError, ValueError, AttributeError) as error:
        logger.info("Recipe unreadable: %s", error)
        raise RecipeFailed(f"The recipe can't be read ({error}).") from error


def input_names(recipe: dict) -> list[str]:
    """The tables the recipe expects, e.g. ["Salary master", "Attendance"]."""
    return [table.name for table in read(recipe).tables]


def output_name(recipe: dict) -> str:
    """The one output table's name. Raises RecipeFailed when there isn't exactly one."""
    outputs = read(recipe).outputs
    if len(outputs) != 1:
        logger.info("Recipe has %s outputs", len(outputs))
        raise RecipeFailed(
            f"The recipe must have exactly one output table (it has {len(outputs)})."
        )
    return outputs[0]


def run_recipe(recipe: dict, inputs: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """Every step on `inputs` (label → table); returns the output table.

    Raises RecipeFailed: a missing input, a step that stops ("Step 4 stopped: …", step=4),
    or an output the steps did not make.
    """
    wanted = output_name(recipe)
    return _run(recipe, inputs, [wanted])[wanted]


def run_recipe_tables(recipe: dict, inputs: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    """Every step on `inputs`; returns each of the recipe's outputs (name → table).
    Raises RecipeFailed, as run_recipe does (also when the recipe has no outputs)."""
    outputs = read(recipe).outputs
    if not outputs:
        logger.info("Recipe has no outputs")
        raise RecipeFailed("The recipe has no output tables.")
    return _run(recipe, inputs, outputs)


def _run(recipe: dict, inputs: dict, wanted: list[str]) -> dict[str, pd.DataFrame]:
    pipeline = read(recipe)
    given = {name_key(label): (label, frame) for label, frame in inputs.items()}
    missing = [table.name for table in pipeline.tables if name_key(table.name) not in given]
    if missing:
        logger.info("Recipe run refused, missing inputs: %s", missing)
        raise RecipeFailed("The recipe needs these tables: " + ", ".join(missing) + ".")
    workspace = {}
    for table in pipeline.tables:  # the recipe's spelling, so every step finds its table
        _, frame = given[name_key(table.name)]
        workspace[table.name] = NamedFrame(
            name=table.name, frame=frame, origin="upload", source_label=table.name
        )
    try:
        result, outcomes = apply_steps_with_report(workspace, pipeline.steps)
    except TransformError as error:  # an operation this version doesn't know
        logger.info("Recipe run refused: %s", error)
        raise RecipeFailed(f"The recipe can't run here ({error}).") from error
    failed = next((outcome for outcome in outcomes if not outcome.ok), None)
    if failed is not None:
        number = failed.index + 1
        logger.info("Recipe step %s stopped: %s", number, failed.message)
        raise RecipeFailed(f"Step {number} stopped: {failed.message}", number)
    made = {}
    for output in wanted:
        table = next((t for name, t in result.items() if name_key(name) == name_key(output)), None)
        if table is None:
            logger.info("Recipe output %r not made", output)
            raise RecipeFailed(f"The steps didn't make the output table “{output}”.")
        made[output] = table.frame.copy()
    return made
