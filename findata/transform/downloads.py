"""What the user takes away: the tables as Excel or JSON, and the recipe (steps, no data)."""

import csv
import io
import json
import logging

import pandas as pd

from . import conf, data_notes, rules
from .engine.exceptions import (
    InvalidStepParamsError,
    PipelineStorageError,
    TransformExportError,
)
from .engine.export import build_transform_workbook
from .engine.export_reconcile import build_reconcile_workbook
from .engine.ops_reconcile import summarise
from .engine.template import SavedPipeline, capture, from_json, to_json
from .engine.workspace import NamedFrame, name_key
from .inputs import blank_secrets
from .state import TransformStore

logger = logging.getLogger(__name__)

RECIPE_KIND = "transform-data recipe"


def chosen_tables(store: TransformStore, names: list[str]) -> list[tuple[str, NamedFrame]]:
    """The tables picked for download, in the page's order. Raises TransformExportError."""
    if not names:
        raise TransformExportError("Tick at least one table to download.")
    wanted = {name_key(name) for name in names}
    chosen = [(held, table) for held, table in store.result.items() if name_key(held) in wanted]
    if len(chosen) != len(wanted):
        raise TransformExportError("Some of those tables are gone. Pick again and download.")
    return chosen


RULE_SHEETS = {"error": "Errors", "flag": "Flags"}


def excel_bytes(store: TransformStore, names: list[str], rule_sheets: list[str] = ()) -> bytes:
    """One sheet per table, the Errors / Flags sheets asked for ("error", "flag"), plus a
    sheet listing the steps. With a rule sheet ticked, no table is needed."""
    wanted = [kind for kind in RULE_SHEETS if kind in rule_sheets and store.rules]
    chosen = chosen_tables(store, names) if names or not wanted else []
    extra = []
    if wanted:
        frames = rules.sheet_frames(rules.run_all(store))
        extra = [(RULE_SHEETS[kind], frames[kind]) for kind in wanted]
    return build_transform_workbook(
        store.result, [held for held, _ in chosen], store.steps, extra=extra
    )


def json_bytes(store: TransformStore, names: list[str]) -> bytes:
    """{"table name": [{"column": value, …}, …], …}. Dates as yyyy-mm-dd(Thh:mm:ss)."""
    payload = {}
    for held, table in chosen_tables(store, names):
        text = table.frame.to_json(orient="records", date_format="iso", force_ascii=False)
        rows = json.loads(text)
        # pandas writes dates as 2026-04-01T00:00:00.000; a plain date reads better.
        for column in table.frame.columns:
            if pd.api.types.is_datetime64_any_dtype(table.frame[column]):
                for row in rows:
                    value = row.get(str(column))
                    if isinstance(value, str):
                        row[str(column)] = value.removesuffix("T00:00:00.000").removesuffix(".000")
        payload[held] = rows
    return json.dumps(payload, ensure_ascii=False, indent=1).encode("utf-8")


def default_download_names(store: TransformStore) -> list[str]:
    """Pre-ticked in the Download box: the tables the steps made or changed, else all."""
    touched = {name_key(outcome.output_name) for outcome in store.outcomes if outcome.ok}
    names = [held for held in store.result if name_key(held) in touched]
    return names or list(store.result)


# ---------- reconciliation ----------


def reconcile_step(store: TransformStore, table_name: str) -> tuple[int, dict] | None:
    """The Reconcile step that made this table, as (index, step), when it is still exactly
    what that step made: the last step to write the table, and it ran. Else None."""
    key = name_key(table_name)
    for index in range(len(store.steps) - 1, -1, -1):
        step = store.steps[index]
        if name_key(step["output"]["name"]) != key:
            continue
        ran = index < len(store.outcomes) and store.outcomes[index].ok
        return (index, step) if step["operation"] == "reconcile" and ran else None
    return None


def reconcile_cards(store: TransformStore, table_name: str) -> dict | None:
    """What the summary card shows for this table: {"step": number, "summaries": [...],
    "error": ""}, or None when the table isn't a Reconcile result."""
    found = reconcile_step(store, table_name)
    held = store.table(table_name)
    if found is None or held is None:
        return None
    index, step = found
    try:
        summaries = summarise(held.frame, step["params"])
    except InvalidStepParamsError as error:
        logger.info("Reconcile summary not shown: %s", error)
        return {"step": index + 1, "summaries": [], "error": str(error)}
    return {"step": index + 1, "summaries": summaries, "error": ""}


def reconcile_excel(store: TransformStore, step_number: int) -> tuple[str, bytes]:
    """(file name, .xlsx bytes) for step `step_number` (1-based).

    Raises:
        TransformExportError: not a Reconcile step, or its table has changed since.
    """
    index = step_number - 1
    step = store.steps[index] if 0 <= index < len(store.steps) else None
    name = step["output"]["name"] if step else ""
    found = reconcile_step(store, name) if step else None
    if found is None or found[0] != index or store.table(name) is None:
        logger.info("Reconciliation download refused: step %s", step_number)
        raise TransformExportError(
            "This reconciliation is gone or was changed by a later step. Show the reconciled "
            "table again and download."
        )
    try:
        payload = build_reconcile_workbook(store.table(name).frame, step["params"])
    except InvalidStepParamsError as error:
        logger.info("Reconciliation download refused: %s", error)
        raise TransformExportError(str(error)) from error
    return f"{name} reconciliation.xlsx", payload


# ---------- recipes ----------


def recipe_dict(
    store: TransformStore,
    name: str = "",
    outputs: list[str] | None = None,
    keep_secrets: bool | None = None,
) -> dict:
    """The steps as a recipe (no data). `outputs` default: the tables the steps made.
    keep_secrets: None = the RECIPE_KEEP_SECRETS setting (a host keeps them and decides)."""
    pipeline = capture(
        name,
        upload_workspace=store.uploads,
        steps=store.steps,
        outputs=default_download_names(store) if outputs is None else outputs,
    )
    payload = json.loads(to_json(pipeline))
    # A recipe file carries its own name (the Streamlit app kept it in a database column).
    recipe = {"kind": RECIPE_KIND, "name": pipeline.display_name(), **payload}
    if store.rules:  # errors & flags on the result tables travel with the steps
        recipe["rules"] = rules.for_recipe(store)
    if store.column_notes:  # what each column means, for people and (later) the AI
        recipe["column_notes"] = data_notes.for_recipe(store)
    if store.relationships:  # parent → child links between the tables, likewise
        recipe["relationships"] = data_notes.links_for_recipe(store)
    keep = conf.get("RECIPE_KEEP_SECRETS") if keep_secrets is None else keep_secrets
    return recipe if keep else blank_secrets(recipe)


def read_recipe(text: str) -> SavedPipeline:
    """Raises PipelineStorageError with a plain message."""
    try:
        payload = json.loads(text)
    except ValueError as error:
        raise PipelineStorageError("This file is not a recipe (it isn't valid JSON).") from error
    if not isinstance(payload, dict) or "steps" not in payload:
        raise PipelineStorageError("This file is not a Transform Data recipe.")
    return from_json(text, name=str(payload.get("name", "")))


def recipe_rules(recipe: dict | str | None) -> list[dict]:
    """The errors & flags rules a recipe carries (checked), [] for none or an older recipe."""
    if isinstance(recipe, str):
        try:
            recipe = json.loads(recipe)
        except ValueError:
            return []
    return rules.clean(recipe.get("rules")) if isinstance(recipe, dict) else []


def recipe_column_notes(recipe: dict | str | None) -> dict[str, dict[str, str]]:
    """The column descriptions a recipe carries (checked), {} for none or an older recipe."""
    if isinstance(recipe, str):
        try:
            recipe = json.loads(recipe)
        except ValueError:
            return {}
    return data_notes.clean(recipe.get("column_notes")) if isinstance(recipe, dict) else {}


def recipe_relationships(recipe: dict | str | None) -> list[dict[str, str]]:
    """The relationships a recipe carries (checked), [] for none or an older recipe."""
    if isinstance(recipe, str):
        try:
            recipe = json.loads(recipe)
        except ValueError:
            return []
    return data_notes.clean_links(recipe.get("relationships")) if isinstance(recipe, dict) else []


def missing_tables(store: TransformStore, pipeline: SavedPipeline) -> list[str]:
    """Tables the recipe's steps read that aren't loaded now."""
    loaded = {name_key(name) for name in store.uploads}
    return [
        table.name + _source_hint(table.file_name)
        for table in pipeline.tables
        if name_key(table.name) not in loaded
    ]


def _source_hint(file_name: str) -> str:
    """Where a recipe's table came from, read off its label: "orders (from a database)"."""
    if file_name.startswith("sql:"):
        return " (from a database)"
    if file_name.startswith("api:"):
        return " (from a web API)"
    if file_name.startswith("company:"):
        return " (from company data)"
    return ""


def recipe_needs(store: TransformStore) -> list[dict]:
    """The loaded recipe's tables, while one is missing or lacks a column, e.g.
    {"name": "Invoice", "icon": "🗄️", "source": "erp on db1 - Invoice", "loaded": False,
     "columns": [{"name": "Amount", "missing": False}, …]}. [] when all are here."""
    needs, complete = [], True
    for table in store.recipe_tables:
        held = next(
            (t for n, t in store.uploads.items() if name_key(n) == name_key(table.name)), None
        )
        have = {str(column) for column in held.frame.columns} if held is not None else set()
        columns = [
            {"name": column, "missing": held is not None and column not in have}
            for column in table.columns
        ]
        complete &= held is not None and not any(column["missing"] for column in columns)
        label = table.source_label()
        icon, source = "📄", label
        for prefix, prefix_icon in (("sql:", "🗄️"), ("api:", "🌐"), ("company:", "🏢")):
            if label.startswith(prefix):
                icon, source = prefix_icon, label.removeprefix(prefix).strip()
        needs.append(
            {
                "name": table.name,
                "icon": icon,
                "source": source,
                "loaded": held is not None,
                "company": icon == "🏢",  # a dataset that is gone: pick another for it
                "columns": columns,
                "missing_columns": [c["name"] for c in columns if c["missing"]],
            }
        )
    return [] if complete else needs


def header_csv(columns: list[str]) -> str:
    """A CSV with only the header row (with a BOM, so Excel reads non-English names).
    A name starting with = + - @ gets a leading ' so Excel shows it instead of running it
    (a recipe file may come from someone else)."""
    buffer = io.StringIO()
    csv.writer(buffer).writerow(
        f"'{name}" if name[:1] in ("=", "+", "-", "@", "\t", "\r") else name for name in columns
    )
    return "\ufeff" + buffer.getvalue()
