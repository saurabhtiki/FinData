"""Bridge between DuckDB datasets and pandas DataFrames, and formulas run on a DataFrame.

    frame = dataset_frame(store, dataset)                    # DuckDB table → pandas
    frame = add_formula_column(frame, "Profit", "[Sales] - [Cost]")
"""

import logging

import duckdb
import pandas as pd
from pandas.api import types

from .formula import Fields, FormulaError, compile_formula
from .loading import display_value, quote_name
from .store import Dataset, DataStore

logger = logging.getLogger(__name__)

FRAME_VIEW = "src_frame"
EXAMPLE_ROWS = 200


def dataset_frame(store: DataStore, dataset: Dataset) -> pd.DataFrame:
    """The dataset's rows as a pandas DataFrame (a copy; the DuckDB table is unchanged)."""
    with store.lock:
        return store.connection.table(quote_name(dataset.table_name)).df()


def column_kind(series: pd.Series) -> str:
    """A pandas column → the profile kind the formula language knows."""
    if types.is_bool_dtype(series):
        return "boolean"
    if types.is_integer_dtype(series):
        return "integer"
    if types.is_numeric_dtype(series):
        return "number"
    if types.is_datetime64_any_dtype(series):
        return "datetime"
    return "text"


def frame_fields(frame: pd.DataFrame) -> Fields:
    return Fields({str(name): column_kind(frame[name]) for name in frame.columns}, {})


def compile_for_frame(frame: pd.DataFrame, formula: str):
    """Compile a per-row formula against the frame's columns. Raises FormulaError."""
    compiled = compile_formula(formula, frame_fields(frame))
    if compiled.is_total:
        raise FormulaError(
            "A new column is worked out row by row, so SUM, AVG, COUNT… can't be used here. "
            "Use a Group step to add up rows."
        )
    return compiled


def _run(frame: pd.DataFrame, select_sql: str) -> pd.DataFrame:
    """Run SQL over the frame (as table `src`) in a throw-away in-memory DuckDB."""
    connection = duckdb.connect(":memory:")
    try:
        connection.execute("SET temp_directory = ''")
        connection.register(FRAME_VIEW, frame)
        return connection.execute(select_sql).df()
    except duckdb.Error as error:
        logger.info("Formula failed on the data: %s", error)
        message = str(error).splitlines()[0][:200]
        raise FormulaError(f"This formula can't be worked out on your data ({message}).") from error
    finally:
        connection.close()


def add_formula_column(frame: pd.DataFrame, name: str, formula: str) -> pd.DataFrame:
    """A copy of the frame with one new column worked out by `formula` for every row.
    Raises FormulaError with a plain-words message."""
    compiled = compile_for_frame(frame, formula)
    result = _run(frame, f"SELECT ({compiled.sql}) AS value FROM {FRAME_VIEW} AS src")
    out = frame.copy()
    out[name] = result["value"].to_numpy()  # by position: the frame's index may have gaps
    return out


def formula_examples(frame: pd.DataFrame, formula: str) -> tuple[str, list[str]]:
    """Try a formula on the first rows: (kind word, up to 3 example answers).
    Raises FormulaError."""
    compiled = compile_for_frame(frame, formula)
    result = _run(
        frame.head(EXAMPLE_ROWS),
        f"SELECT DISTINCT ({compiled.sql}) AS value FROM {FRAME_VIEW} AS src "
        "WHERE value IS NOT NULL LIMIT 3",
    )
    kind_word = {"number": "a number", "text": "text", "date": "a date", "yes/no": "yes / no"}
    return kind_word[compiled.kind], [display_value(value) for value in result["value"].tolist()]
