"""Rules on in-memory tables (Transform Data), not on a saved dataset.

The same rule SQL runs here as on a dataset: the main table is read by its name, every table
of the page can be read by its name too, and each row has a _row_key: its row number as text
("1" = the first row). There are no links between these tables, so no "link.column" names.
"""

import logging
from dataclasses import dataclass, field

import duckdb
import pandas as pd

from .. import conf
from .sources import ROW_KEY, RuleData, RuleError

logger = logging.getLogger(__name__)

NUMBER, TEXT, DATE, OTHER = "number", "text", "date", "other"
NUMBER_TYPES = {"integer", "floating", "decimal", "mixed-integer-float"}


@dataclass
class FrameTarget:
    """The table a rule checks (`name`) and every table it may read, by name."""

    name: str
    tables: dict[str, pd.DataFrame] = field(default_factory=dict)
    pk = None  # not a saved dataset (logs print "None")

    @property
    def frame(self) -> pd.DataFrame:
        if self.name not in self.tables:
            raise RuleError(f"There is no table called “{self.name}” any more.")
        return self.tables[self.name]

    def column_kinds(self) -> dict[str, str]:
        """{column: number | text | date | other} of the main table."""
        return {str(name): kind_of(self.frame[name]) for name in self.frame.columns}


def kind_of(series: pd.Series) -> str:
    if pd.api.types.is_bool_dtype(series):
        return OTHER
    if pd.api.types.is_numeric_dtype(series):
        return NUMBER
    if pd.api.types.is_datetime64_any_dtype(series):
        return DATE
    inferred = pd.api.types.infer_dtype(series, skipna=True)
    if inferred in NUMBER_TYPES:
        return NUMBER
    if inferred in ("date", "datetime", "datetime64"):
        return DATE
    if inferred == "boolean":
        return OTHER
    return TEXT


def _ready(frame: pd.DataFrame) -> pd.DataFrame:
    """A copy DuckDB reads well: text column names, numbers in object columns as floats,
    mixed object columns as text, and the row number as _row_key."""
    ready = frame.copy()
    ready.columns = [str(name) for name in ready.columns]
    for name in ready.columns:
        column = ready[name]
        if column.dtype != object:
            continue
        inferred = pd.api.types.infer_dtype(column, skipna=True)
        if inferred in NUMBER_TYPES:
            ready[name] = pd.to_numeric(column, errors="coerce")
        elif inferred not in ("string", "empty", "boolean", "date", "datetime"):
            ready[name] = column.map(lambda value: None if pd.isna(value) else str(value))
    ready[ROW_KEY] = [str(number) for number in range(1, len(ready) + 1)]
    return ready


def load(target: FrameTarget, wanted: set[str] | None = None) -> RuleData:
    """The checked table and the other tables named in `wanted` (lower case; None = all) in a
    fresh DuckDB. The caller closes `data.connection`. Raises RuleError."""
    main = target.frame  # raises when the table is gone
    limit = conf.get("RULE_MAX_ROWS")
    duck = duckdb.connect(":memory:")
    try:
        data = RuleData(connection=duck, row_count=len(main))
        ordered = [target.name] + [
            name
            for name in target.tables
            if name != target.name and (wanted is None or name.casefold() in wanted)
        ]
        for number, name in enumerate(ordered):
            frame = target.tables[name]
            if len(frame) > limit:
                logger.warning("Rule data: table %s has more than %s rows", name, limit)
                raise RuleError(
                    f"“{name}” has more than {limit:,} rows, too many to check at once."
                )
            duck.register("_frame", _ready(frame))
            try:
                duck.execute(f"CREATE TABLE t{number} AS SELECT * FROM _frame")
            except duckdb.Error as error:
                logger.warning("Rule data: table %s could not be read: %s", name, error)
                raise RuleError(f"“{name}” could not be read for checking ({error}).") from error
            finally:
                duck.unregister("_frame")
            data.sources[name] = f"SELECT * FROM t{number}"
        data.plain_select = "SELECT * FROM t0"
        return data
    except Exception:
        duck.close()
        raise


def describe(target: FrameTarget) -> str:
    """Names and types the AI may see (never rows)."""
    lines = [f'Main table "{target.name}", _row_key = the row number ("1" = the first row):']
    lines += [f'  - "{name}" ({kind})' for name, kind in target.column_kinds().items()]
    others = [name for name in target.tables if name != target.name]
    if others:
        lines.append("Other tables, readable by name (their _row_key is also the row number):")
        for name in others:
            columns = ", ".join(f'"{column}"' for column in target.tables[name].columns)
            lines.append(f'  - "{name}": {columns}')
    lines.append("There are no linked columns here: join the other tables yourself if needed.")
    return "\n".join(lines)
