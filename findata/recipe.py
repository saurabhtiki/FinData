"""Clean an upload with a Transform Data recipe before mapping (Phase 10).

Example (Salary report, inputs "Salary master" = a file, "Attendance" = Tally server):
1. The run page takes this month's inputs: the file is kept in <upload id>.inputs/, the
   database is read once (password typed now, never saved) into a small SQLite snapshot there,
   an API reply is kept there as .json.
2. `load_inputs` turns each into a pandas table, using the input's remembered sheet, header
   row and bottom rows. Anything that doesn't fit (no such sheet, no expected column) is an
   "issue": the fix page asks, and the answer is remembered for next month.
3. `run_recipe` (findata.transform) replays the steps; the one output is written as a CSV, the
   upload's own file. From there mapping → check → preview → confirm are a normal upload's.
   A failed step opens Transform Data instead, with these tables and the recipe.
"""

import io
import logging
import shutil
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

import openpyxl
import pandas as pd

from findata.core import conf as core_conf
from findata.core import databases
from findata.core.api_fetch import ApiRequest
from findata.core.fixes import FixRejected, bad_values, convert_column
from findata.core.frames import dataset_frame
from findata.core.loading import UploadRejected, load_file, preview_file
from findata.core.store import DataStore
from findata.transform.recipes import RecipeFailed, run_recipe
from findata.transform.screens import sheet_blocks

from . import api_source, db_source
from .models import Recipe, RecipeInput, Upload
from .upload import READ_STORE_MB, UploadProblems, file_path, problem

logger = logging.getLogger(__name__)

FILE_TYPES = (".csv", ".xlsx", ".xlsm")
SNAPSHOT = "snapshot"


ROWS, ODD, OTHER = "rows", "odd", "other"
ODD_INPUT_CHOICES = ("blank", "zero", "keep")
ANY_COLUMN = "*"  # odd_choices key: the answer for columns never asked about


@dataclass
class Issue:
    """An input that needs an answer before the recipe can use it.

    kind ROWS: month 1, or the remembered rows don't fit (no sheet "Apr", header moved):
        `blocks` = the row picker, one per sheet (findata.transform.screens.sheet_blocks).
    kind ODD:  a mostly-number column with a few "N/A" cells, never answered before:
        `odd` = [{"column": "Days", "kind": "number", "bad_values": [("N/A", 5)]}].
    kind OTHER: e.g. the input is missing; only the text is shown.
    """

    input: RecipeInput
    text: str
    kind: str = OTHER
    blocks: list[dict] = field(default_factory=list)
    odd: list[dict] = field(default_factory=list)


def inputs_folder(upload: Upload) -> Path:
    return file_path(upload).parent / f"{upload.id}.inputs"


def remove_inputs(upload: Upload) -> None:
    shutil.rmtree(inputs_folder(upload), ignore_errors=True)


def _input_file(upload: Upload, recipe_input: RecipeInput) -> Path | None:
    found = sorted(inputs_folder(upload).glob(f"{recipe_input.id}--*"))
    return found[0] if found else None


def _file_name(path: Path) -> str:
    """The name the user's file had, e.g. may_salary.xlsx."""
    return path.name.split("--", 1)[1]


# ---------- 1. take this month's inputs ----------


def save_file(upload: Upload, recipe_input: RecipeInput, uploaded) -> None:
    """A file dropped in the input's box. Raises UploadProblems for a wrong type."""
    name = Path(uploaded.name).name
    max_mb = core_conf.get("MAX_FILE_MB")
    text = ""
    if Path(name).suffix.lower() not in FILE_TYPES:
        text = f"{recipe_input.label}: {name} is not a CSV or Excel (.xlsx) file."
    elif uploaded.size > max_mb * 1024 * 1024:
        text = f"{recipe_input.label}: {name} is larger than the {max_mb} MB limit."
    if text:
        logger.info("Recipe input refused: %s", text)
        raise UploadProblems([problem(text)])
    with _path(upload, recipe_input, name).open("wb") as target:
        for chunk in uploaded.chunks():
            target.write(chunk)


def pull_database(upload: Upload, recipe_input: RecipeInput, password: str) -> None:
    """Read the input's table / query once into a SQLite snapshot. Raises UploadProblems."""
    connection = recipe_input.connection
    if connection is None:
        raise UploadProblems(
            [problem(f"{recipe_input.label}: its saved database connection was removed.")]
        )
    if not db_source.servers_allowed():
        raise UploadProblems([problem("Reading from database servers is switched off here.")])
    try:
        select = db_source.select_for(
            recipe_input.source_table,
            recipe_input.own_query,
            None,
            databases.DIALECTS[connection.kind].quote,
        )
        target = _path(upload, recipe_input, f"{recipe_input.label}.sqlite")
        with databases.reading(
            db_source.server_for(connection, password), db_source.limits()
        ) as reader:
            headers, rows = reader.rows(select)
            db_source._write_snapshot(target, headers, rows)
    except (UploadProblems, UploadRejected, sqlite3.DatabaseError) as error:
        text = error.problems[0]["text"] if isinstance(error, UploadProblems) else str(error)
        logger.info("Recipe input %s: database read failed: %s", recipe_input.label, text)
        raise UploadProblems([problem(f"{recipe_input.label}: {text}")]) from error
    logger.info("Upload %s: read %s from %s", upload.id, recipe_input.label, connection.name)


def fetch_api(upload: Upload, recipe_input: RecipeInput, headers: str) -> None:
    """Fetch the input's API once (headers typed now, never saved). Raises UploadProblems."""
    request = ApiRequest(
        url=recipe_input.url,
        method=recipe_input.method,
        headers=headers,
        body=recipe_input.body if recipe_input.method == "POST" else "",
    )
    try:
        data, _ = api_source.read(request, recipe_input.rows_at)
    except UploadProblems as error:
        text = error.problems[0]["text"]
        logger.info("Recipe input %s: API fetch failed: %s", recipe_input.label, text)
        raise UploadProblems([problem(f"{recipe_input.label}: {text}")]) from error
    _write(upload, recipe_input, f"{recipe_input.label}.json", data)


def _path(upload: Upload, recipe_input: RecipeInput, name: str) -> Path:
    folder = inputs_folder(upload)
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob(f"{recipe_input.id}--*"):
        old.unlink()
    safe = "".join(ch if ch.isalnum() or ch in " ._-()" else "_" for ch in name)[:120]
    return folder / f"{recipe_input.id}--{safe}"


def _write(upload: Upload, recipe_input: RecipeInput, name: str, data: bytes) -> None:
    _path(upload, recipe_input, name).write_bytes(data)


# ---------- 2. each input as a table ----------


def expected_columns(recipe: Recipe, label: str) -> list[str]:
    """The columns the input had when the recipe was made ([] before it is built)."""
    for table in recipe.steps.get("tables") or []:
        if str(table.get("name", "")).strip().casefold() == label.strip().casefold():
            return [str(column) for column in table.get("columns") or []]
    return []


def load_inputs(upload: Upload, recipe: Recipe) -> tuple[dict[str, pd.DataFrame], list[Issue]]:
    """{label: table} for every input, and the inputs that need an answer first."""
    frames: dict[str, pd.DataFrame] = {}
    issues: list[Issue] = []
    for recipe_input in recipe.inputs.all():
        path = _input_file(upload, recipe_input)
        if path is None:
            issues.append(Issue(recipe_input, "This input is missing. Start the run again."))
            continue
        is_file = recipe_input.kind == RecipeInput.FILE
        if is_file and not recipe_input.rows_checked:  # month 1: the user picks the rows once
            issues.append(_rows_issue(path, recipe_input, "Click the row with the column names."))
            continue
        expected = expected_columns(recipe, recipe_input.label)
        try:
            if recipe_input.kind == RecipeInput.SERVER:
                frame = _snapshot_frame(path)
            elif recipe_input.kind == RecipeInput.API:
                frame = _api_frame(path, recipe_input)
            else:
                # The header is checked before odd cells: wrong rows give junk columns
                frame, issue = _file_frame(path, recipe_input, expected)
                if issue is not None:
                    issues.append(issue)
                    continue
        except (UploadRejected, sqlite3.DatabaseError) as error:
            logger.info("Recipe input %s unreadable: %s", recipe_input.label, error)
            issues.append(
                _rows_issue(path, recipe_input, str(error))
                if is_file
                else Issue(recipe_input, str(error))
            )
            continue
        if not is_file and _misses_expected(expected, frame.columns):
            logger.info("Recipe input %s: no expected column found", recipe_input.label)
            issues.append(Issue(recipe_input, _misses_text(expected)))
            continue
        frames[recipe_input.label] = frame
    return frames, issues


def _misses_expected(expected: list[str], columns) -> bool:
    """None of the columns the recipe was made with are here (likely a wrong header row)."""
    return bool(expected) and not set(expected) & {str(column) for column in columns}


def _misses_text(expected: list[str]) -> str:
    return f"None of the expected columns are here ({', '.join(expected[:5])}). Is the header row right?"


def _rows_issue(path: Path, recipe_input: RecipeInput, text: str) -> Issue:
    """The row picker for every sheet of the file, starting on the remembered pick."""
    name = _file_name(path)
    is_csv = path.suffix.lower() == ".csv"
    store = DataStore(memory_mb=READ_STORE_MB)
    try:
        previews = preview_file(store, name, path.read_bytes())
    except UploadRejected as error:  # not even readable: only the message
        return Issue(recipe_input, f"{text} {error}" if str(error) not in text else text)
    finally:
        store.close()
    if not previews:
        return Issue(recipe_input, f"{name} has no rows. Check the file and start the run again.")
    picks = {
        str(number): (
            recipe_input.header_row or preview.suggested_header or 1,
            recipe_input.skip_bottom,
        )
        for number, preview in enumerate(previews)
        if is_csv or preview.name == recipe_input.sheet
    }
    blocks = sheet_blocks(
        [(name, "" if is_csv else preview.name, preview) for preview in previews], picks
    )
    return Issue(recipe_input, text, ROWS, blocks=blocks)


def _snapshot_frame(path: Path) -> pd.DataFrame:
    connection = sqlite3.connect(path)
    try:
        return pd.read_sql_query(f"SELECT * FROM {db_source.SNAPSHOT_TABLE}", connection)
    finally:
        connection.close()


def _api_frame(path: Path, recipe_input: RecipeInput) -> pd.DataFrame:
    store = DataStore(memory_mb=READ_STORE_MB)
    try:
        loaded = load_file(store, "reply.json", path.read_bytes(), rows_at=recipe_input.rows_at)
        return dataset_frame(store, loaded[0])  # the main list (child lists are not used)
    finally:
        store.close()


def _file_frame(
    path: Path, recipe_input: RecipeInput, expected: list[str]
) -> tuple[pd.DataFrame | None, Issue | None]:
    """A CSV, or the remembered sheet of an Excel file (the only sheet if it has one), with
    the remembered fixes for odd cells applied. No expected column → the row picker."""
    name, data = _file_name(path), path.read_bytes()
    header, bottom = recipe_input.header_row, recipe_input.skip_bottom
    store = DataStore(memory_mb=READ_STORE_MB)
    try:
        if path.suffix.lower() == ".csv":
            loaded = load_file(store, name, data, header_row=header, skip_bottom=bottom or 0)
        else:
            sheets = [item.name for item in preview_file(store, name, data, top=1, bottom=0)]
            sheet = recipe_input.sheet if recipe_input.sheet in sheets else ""
            if not sheet and len(sheets) == 1:
                sheet = sheets[0]
            if not sheet:
                text = (
                    f"{name} has no sheet “{recipe_input.sheet}”. Pick the sheet to use."
                    if recipe_input.sheet
                    else f"{name} has {len(sheets)} sheets. Pick the sheet to use."
                )
                return None, _rows_issue(path, recipe_input, text)
            loaded = load_file(
                store,
                name,
                _only_sheet(data, sheet),  # other sheets (notes, totals) are never read
                header_row={sheet: header} if header else None,
                skip_bottom={sheet: bottom} if bottom else None,
            )
            if recipe_input.sheet != sheet:
                recipe_input.sheet = sheet
                recipe_input.save(update_fields=["sheet"])
        found = loaded[0]
        if _misses_expected(expected, [column.name for column in found.columns]):
            logger.info("Recipe input %s: no expected column found", recipe_input.label)
            return None, _rows_issue(path, recipe_input, _misses_text(expected))
        issue = _fix_odd_cells(store, found, recipe_input)
        return (None, issue) if issue else (dataset_frame(store, found), None)
    finally:
        store.close()


def _fix_odd_cells(store: DataStore, loaded, recipe_input: RecipeInput) -> Issue | None:
    """Apply the remembered choice to each mostly-number (or date) column with odd cells.
    Columns never answered → an ODD issue. Example: Days has "N/A" ×5 and the input says
    {"Days": "blank"} → those cells become empty and Days becomes a number column."""
    asked = []
    choices = recipe_input.odd_choices
    for column in loaded.columns:
        if not (column.mixed and column.mixed_kind):
            continue
        # "*": the default for columns never answered (inputs of Phase 10 recipes: "keep")
        choice = choices.get(column.name, choices.get(ANY_COLUMN))
        if choice in ("blank", "zero"):
            try:
                convert_column(store, loaded, column.name, bad_values=choice)
                continue
            except FixRejected as error:  # e.g. "Make 0" on a column that is now dates
                logger.warning(
                    "Recipe input %s: %s can't be converted (%s); asking again",
                    recipe_input.label,
                    column.name,
                    error,
                )
                choice = None
        if choice is None:
            asked.append(
                {
                    "column": column.name,
                    "kind": column.mixed_kind,
                    "bad_values": bad_values(store, loaded, column.name, limit=8),
                }
            )
    if not asked:
        return None
    logger.info(
        "Recipe input %s: odd cells in %s", recipe_input.label, [a["column"] for a in asked]
    )
    return Issue(recipe_input, "A few cells don't fit their column.", ODD, odd=asked)


def _only_sheet(data: bytes, sheet: str) -> bytes:
    """The workbook with just `sheet` (findata.core reads every sheet of a file). data_only keeps
    the values Excel last worked out, so formula cells (Net = Gross - Tax) keep their numbers."""
    book = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
    try:
        for other in [name for name in book.sheetnames if name != sheet]:
            del book[other]
        buffer = io.BytesIO()
        book.save(buffer)
        return buffer.getvalue()
    finally:
        book.close()


# ---------- 3. run the steps, keep the output ----------


def run(upload: Upload, recipe: Recipe, frames: dict[str, pd.DataFrame]) -> None:
    """Replay the recipe and write its output as the upload's file. Raises RecipeFailed."""
    output = run_recipe(recipe.steps, frames)
    write_output(upload, output, recipe.steps)


def write_output(upload: Upload, table: pd.DataFrame, recipe_steps: dict) -> None:
    """The output as the upload's CSV (dates as 2026-04-30, date-times as 2026-04-30 14:05:00)."""
    shown = table.copy()
    for column in shown.columns:
        series = shown[column]
        if pd.api.types.is_datetime64_any_dtype(series):
            plain = series.dropna()
            midnight = (plain == plain.dt.normalize()).all()
            shown[column] = series.dt.strftime("%Y-%m-%d" if midnight else "%Y-%m-%d %H:%M:%S")
    shown.to_csv(file_path(upload), index=False, encoding="utf-8")
    upload.recipe_used = recipe_steps
    upload.save(update_fields=["recipe_used"])
    remove_inputs(upload)  # only the cleaned output is kept
    logger.info("Upload %s: recipe output written (%s rows)", upload.id, len(table))


__all__ = [
    "ODD",
    "ODD_INPUT_CHOICES",
    "OTHER",
    "ROWS",
    "Issue",
    "RecipeFailed",
    "expected_columns",
    "fetch_api",
    "inputs_folder",
    "load_inputs",
    "pull_database",
    "remove_inputs",
    "run",
    "save_file",
    "write_output",
]
