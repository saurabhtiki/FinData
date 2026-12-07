"""Fix a loaded column that is mostly numbers (or dates, or yes/no) but has a few odd values.

    bad_values(store, dataset, "Amount")              → [("N/A", 15), ("-", 3)]
    convert_column(store, dataset, "Amount")          → odd values become blank; a number column
    convert_column(store, dataset, "Amount", "zero")  → odd values become 0

Only for columns load_file flagged as mixed (profile.mixed), i.e. when it guessed the types.
keep_text loads are never flagged: their callers check values against their own column types.
"""

import logging

from .loading import (
    BOOLEAN_WORDS,
    DATE_FORMATS,
    TRUE_WORDS,
    _date_fits,
    _parse_date,
    fill_samples,
    number_test,
    quote_name,
)
from .store import ColumnProfile, Dataset, DataStore

logger = logging.getLogger(__name__)

MAX_BAD_VALUES = 100
FORMAT_BY_LABEL = {label: date_format for date_format, label in DATE_FORMATS}
CHOICES = ("blank", "zero")


class FixRejected(Exception):
    """The column can't be converted. The message is shown to the user as it is."""


def _rejected(message: str) -> FixRejected:
    logger.info("Column fix refused: %s", message)
    return FixRejected(message)


def _mixed_column(dataset: Dataset, column_name: str) -> ColumnProfile:
    profile = next((column for column in dataset.columns if column.name == column_name), None)
    if profile is None:
        raise _rejected(f"There is no column “{column_name}” in “{dataset.name}”.")
    if not profile.mixed or not profile.mixed_kind:
        raise _rejected(
            f"“{column_name}” is not a mostly-number or mostly-date column, "
            "so there is nothing to convert."
        )
    return profile


def _fits(profile: ColumnProfile, value: str) -> str:
    """SQL test: the cell already fits the column's main kind."""
    if profile.mixed_kind == "number":
        test = number_test(value)
    elif profile.mixed_kind == "date":
        test = _date_fits(value, FORMAT_BY_LABEL[profile.date_format])
    else:
        test = f"lower({value}) IN ({BOOLEAN_WORDS})"
    return f"coalesce({test}, false)"


def bad_values(
    store: DataStore, dataset: Dataset, column_name: str, limit: int = MAX_BAD_VALUES
) -> list[tuple[str, int]]:
    """Each value that doesn't fit, with how many times it appears, most common first."""
    profile = _mixed_column(dataset, column_name)
    value = quote_name(column_name)
    with store.lock:
        rows = store.connection.execute(
            f"SELECT {value}, count(*) AS times FROM {dataset.table_name} "
            f"WHERE {value} IS NOT NULL AND NOT {_fits(profile, value)} "
            f"GROUP BY 1 ORDER BY times DESC, 1 LIMIT {int(limit)}"
        ).fetchall()
    return [(text, times) for text, times in rows]


def convert_column(
    store: DataStore, dataset: Dataset, column_name: str, bad_values: str = "blank"
) -> ColumnProfile:
    """Turn a mixed column into its main kind. Values that don't fit become blank, or 0
    (numbers only). Blank cells stay blank. Returns the updated column profile."""
    if bad_values not in CHOICES:
        raise _rejected('Choose "blank" or "zero" for the values that don\'t fit.')
    profile = _mixed_column(dataset, column_name)
    if bad_values == "zero" and profile.mixed_kind != "number":
        raise _rejected(
            "Only a number column can use 0 for the values that don't fit. Choose blank instead."
        )
    value, table = quote_name(column_name), dataset.table_name
    fits = _fits(profile, value)
    with store.lock:
        connection = store.connection
        if profile.mixed_kind == "number":
            code = connection.execute(
                f"SELECT {value} FROM {table} WHERE {fits} "
                f"AND regexp_matches({value}, '^[+-]?0[0-9]') LIMIT 1"
            ).fetchall()
            if code:  # like load_file: a number would lose the 0 of a code
                raise _rejected(
                    f"Some values start with 0 (like codes, e.g. “{code[0][0]}”), which a number "
                    f"would lose. “{column_name}” is kept as text."
                )
            whole = connection.execute(
                f"SELECT bool_and(NOT regexp_matches({value}, '[.eE]') AND "
                f"try_cast(replace({value}, ',', '') AS BIGINT) IS NOT NULL) "
                f"FROM {table} WHERE {fits}"
            ).fetchall()[0][0]
            sql_type, kind = ("BIGINT", "integer") if whole else ("DOUBLE", "number")
            converted = f"CAST(replace({value}, ',', '') AS {sql_type})"
        elif profile.mixed_kind == "date":
            parsed = _parse_date(value, FORMAT_BY_LABEL[profile.date_format])
            has_time = connection.execute(
                f"SELECT bool_or(CAST({parsed} AS TIME) <> TIME '00:00') FROM {table} WHERE {fits}"
            ).fetchall()[0][0]
            sql_type, kind = ("TIMESTAMP", "datetime") if has_time else ("DATE", "date")
            converted = f"CAST({parsed} AS {sql_type})"
        else:
            sql_type, kind = "BOOLEAN", "boolean"
            converted = f"lower({value}) IN ({TRUE_WORDS})"
        otherwise = "0" if bad_values == "zero" else "NULL"
        connection.execute(
            f"ALTER TABLE {table} ALTER {value} TYPE {sql_type} USING "
            f"(CASE WHEN {fits} THEN {converted} WHEN {value} IS NULL THEN NULL "
            f"ELSE {otherwise} END)"
        )
        profile.blanks = connection.execute(
            f"SELECT count(*) - count({value}) FROM {table}"
        ).fetchall()[0][0]
        profile.kind = kind
        if kind not in ("date", "datetime"):
            profile.date_format = ""
        profile.mixed, profile.mixed_examples, profile.mixed_kind, profile.note = False, [], "", ""
        fill_samples(connection, table, dataset.columns)
        store.refresh_memory()
    logger.info(
        "Converted %s › %s to %s (odd values → %s)", dataset.name, column_name, kind, bad_values
    )
    return profile
