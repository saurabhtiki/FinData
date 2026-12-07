"""Row-level operations: filter, sort, fill blanks, remove duplicates.

`filter_rows` is the one this page could least do without. You filter *before* you
aggregate — "total this year's sales by customer" is a filter and a group — and nothing in
the Data Cleaner filters at all.

`fill_missing` and `drop_duplicates` delegate to the executors already written and tested in
`cleaner.steps`. They are here because a join is exactly what creates blanks (an unmatched
row) and duplicate rows (a many-to-many key), so a page that can join but not clean up after
itself would send the user somewhere else mid-task.
"""

import logging

import pandas as pd

from findata.transform.engine.cleaner.profiling import blank_mask
from findata.transform.engine.cleaner.steps import STEP_REGISTRY
from findata.transform.engine.exceptions import InvalidStepParamsError
from findata.transform.engine.ops_common import (
    KIND_SAMPLE_SIZE,
    as_kind,
    column_kind,
    missing_warning,
    present_columns,
    require_columns,
    source_frame,
    to_datetime,
    to_numeric,
)

logger = logging.getLogger(__name__)

#: The comparisons a filter offers. Worded as a person would say them rather than as
#: operators, because the dropdown is read left-to-right with the column name in front:
#: "amount | is greater than | 1000".
COMPARISONS = [
    "is",
    "is not",
    "is greater than",
    "is greater than or equal to",
    "is less than",
    "is less than or equal to",
    "contains",
    "does not contain",
    "starts with",
    "ends with",
    "is one of",
    "is blank",
    "is not blank",
]

#: The tests the filter offers for each kind of column. The form shows only the list that
#: fits the chosen column; `COMPARISONS` above stays as the text list other steps use.
TEXT_COMPARISONS = COMPARISONS

NUMBER_COMPARISONS = [
    "is equal to",
    "is not equal to",
    "is greater than",
    "is greater than or equal to",
    "is less than",
    "is less than or equal to",
    "is between",
    "is blank",
    "is not blank",
]

DATE_COMPARISONS = [
    "is on",
    "is not on",
    "is before",
    "is on or before",
    "is after",
    "is on or after",
    "is between dates",
    "is blank",
    "is not blank",
]

COMPARISONS_BY_KIND = {
    "text": TEXT_COMPARISONS,
    "number": NUMBER_COMPARISONS,
    "date": DATE_COMPARISONS,
}

ALL_COMPARISONS = list(dict.fromkeys([*TEXT_COMPARISONS, *NUMBER_COMPARISONS, *DATE_COMPARISONS]))

#: How the filter combines several tests.
MATCH_CHOICES = ["all tests (AND)", "any one test (OR)"]

#: Comparisons that need no value typed alongside them.
_VALUELESS = {"is blank", "is not blank"}

#: Comparisons that put values in order (numbers, or dates on a date column).
_ORDERED_COMPARISONS = {
    "is equal to",
    "is not equal to",
    "is greater than",
    "is greater than or equal to",
    "is less than",
    "is less than or equal to",
    "is between",
}

#: The date wording -> the ordered comparison it means.
_DATE_WORDS = {
    "is on": "is equal to",
    "is not on": "is not equal to",
    "is before": "is less than",
    "is on or before": "is less than or equal to",
    "is after": "is greater than",
    "is on or after": "is greater than or equal to",
    "is between dates": "is between",
}
_DATE_ONLY_COMPARISONS = set(_DATE_WORDS)

KEEP_CHOICES = ["first", "last"]

FILL_STRATEGIES = ["a value I type", "zero", "the value above", "the value below", "drop those rows"]

#: This page's wording -> the strategy name `cleaner.steps._apply_fill_missing` expects.
_FILL_STRATEGY_NAMES = {
    "a value I type": "custom",
    "zero": "zero",
    "the value above": "previous",
    "the value below": "next",
    "drop those rows": "drop_rows",
}


# --------------------------------------------------------------------------------------
# filter_rows
# --------------------------------------------------------------------------------------


def read_conditions(params: dict) -> list[dict]:
    """The filter's tests as rows: {column, comparison, value, value2}.

    Recipes saved before a filter could hold several tests stored one test as
    `column` / `comparison` / `value`; that is read as a list of one.
    """
    rows = params.get("conditions")
    if rows:
        return [
            {
                "column": str(row.get("column", "")),
                "comparison": str(row.get("comparison", "") or "is"),
                "value": row.get("value", ""),
                "value2": row.get("value2", ""),
            }
            for row in rows
            if isinstance(row, dict) and str(row.get("column", "")).strip()
        ]
    if str(params.get("column", "")).strip():
        return [
            {
                "column": str(params["column"]),
                "comparison": str(params.get("comparison", "is")),
                "value": params.get("value", ""),
                "value2": "",
            }
        ]
    return []


def match_any(params: dict) -> bool:
    """True when any one test is enough (OR); False when all must pass (AND)."""
    return str(params.get("match", "")).startswith("any")


def apply_filter_rows(frames_by_role: dict, params: dict) -> tuple[pd.DataFrame, list[str]]:
    """Keeps (or removes) the rows matching all - or any - of the tests."""
    frame = source_frame(frames_by_role)
    conditions = read_conditions(params)
    require_columns(frame, [condition["column"] for condition in conditions], "Filter rows")

    warnings_out: list[str] = []
    combined: pd.Series | None = None
    for condition in conditions:
        mask, mask_warnings = comparison_mask(
            frame,
            condition["column"],
            condition["comparison"],
            condition["value"],
            condition["value2"],
        )
        warnings_out.extend(mask_warnings)
        if combined is None:
            combined = mask
        else:
            combined = (combined | mask) if match_any(params) else (combined & mask)
    if combined is None:
        combined = pd.Series(True, index=frame.index)
    if params.get("remove_matching"):
        combined = ~combined

    result = frame[combined].reset_index(drop=True)
    if result.empty and not frame.empty:
        warnings_out.append("No rows matched, so this table is now empty.")
    return result, warnings_out


def _number_value(value: object, comparison: str) -> float:
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError) as error:
        raise InvalidStepParamsError(
            f"'{value}' isn't a number, so '{comparison}' can't compare against it."
        ) from error


def _is_number(value: object) -> bool:
    try:
        float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return False
    return True


def _date_value(value: object, comparison: str) -> pd.Timestamp:
    """A typed date: `31-12-2008` (this app's way), or `2008-12-31` from a date picker."""
    text = str(value or "").strip()
    parsed = pd.NaT
    if text:
        try:
            parsed = pd.to_datetime(text, format="ISO8601")
        except (TypeError, ValueError):
            try:
                parsed = pd.to_datetime(text, dayfirst=True)
            except (TypeError, ValueError, OverflowError):
                parsed = pd.NaT
    if pd.isna(parsed):
        raise InvalidStepParamsError(
            f"'{text}' isn't a date '{comparison}' can use. Type it as dd-mm-yyyy, "
            f"for example 31-12-2008."
        )
    stamp = pd.Timestamp(parsed)
    return stamp.tz_localize(None) if stamp.tzinfo else stamp


def _compare(values: pd.Series, comparison: str, first, second) -> pd.Series:
    """One ordered comparison on numbers or dates (already converted)."""
    if comparison == "is between":
        low, high = (first, second) if first <= second else (second, first)
        return (values >= low) & (values <= high)
    operators = {
        "is equal to": values == first,
        "is not equal to": values != first,
        "is greater than": values > first,
        "is greater than or equal to": values >= first,
        "is less than": values < first,
        "is less than or equal to": values <= first,
    }
    return operators[comparison]


def comparison_mask(
    frame: pd.DataFrame, column: str, comparison: str, value: object, value2: object = ""
) -> tuple[pd.Series, list[str]]:
    """The True/False row mask for one comparison, plus any conversion warnings.

    The greater / less / between tests compare as dates on a date column (or text that
    reads as dates, such as `31-12-2008`) and as numbers otherwise.
    """
    series = frame[column]

    if comparison == "is blank":
        return blank_mask(series), []
    if comparison == "is not blank":
        return ~blank_mask(series), []

    # An ordered test on a date column compares dates - unless a plain number was typed
    # ("20240101"), which keeps comparing as numbers, as it did before tests knew dates.
    if comparison in _DATE_ONLY_COMPARISONS or (
        comparison in _ORDERED_COMPARISONS
        and not _is_number(value)
        and column_kind(series, KIND_SAMPLE_SIZE) == "date"
    ):
        dates, warnings_out = to_datetime(series, column)
        if getattr(dates.dt, "tz", None) is not None:
            dates = dates.dt.tz_localize(None)
        operator = _DATE_WORDS.get(comparison, comparison)
        first = _date_value(value, comparison).normalize()
        second = (
            _date_value(value2, comparison).normalize() if operator == "is between" else None
        )
        # Whole days: "on or before 31-12-2008" includes 31-12-2008 at 10:30.
        mask = _compare(dates.dt.normalize(), operator, first, second)
        return (mask & dates.notna()).astype(bool), warnings_out

    if comparison in _ORDERED_COMPARISONS:
        numbers, warnings_out = to_numeric(series, column)
        first = _number_value(value, comparison)
        second = _number_value(value2, comparison) if comparison == "is between" else None
        mask = _compare(numbers, comparison, first, second)
        # A blank or unreadable cell is not "not equal to 5" - it has no number at all.
        return (mask & numbers.notna()).astype(bool), warnings_out

    text = series.astype("string").str.strip()
    wanted = str(value).strip()

    if comparison == "is one of":
        options = [piece.strip() for piece in wanted.split(",") if piece.strip()]
        if not options:
            raise InvalidStepParamsError(
                "Type the values to match, separated by commas - for example: North, South"
            )
        return text.str.casefold().isin([option.casefold() for option in options]).fillna(False), []

    # Case-insensitive throughout: a user filtering for "north" means the rows that say
    # "North", and requiring them to match capitalisation would be a bug report.
    lowered = text.str.casefold()
    target = wanted.casefold()
    masks = {
        "is": lowered == target,
        "is not": lowered != target,
        "contains": lowered.str.contains(target, regex=False, na=False),
        "does not contain": ~lowered.str.contains(target, regex=False, na=False),
        "starts with": lowered.str.startswith(target, na=False),
        "ends with": lowered.str.endswith(target, na=False),
    }
    if comparison not in masks:
        raise InvalidStepParamsError(f"'{comparison}' isn't a comparison this step knows.")
    return masks[comparison].fillna(False).astype(bool), []


def _describe_condition(condition: dict) -> str:
    comparison = condition["comparison"]
    if comparison in _VALUELESS:
        tail = ""
    elif comparison.endswith("between"):
        tail = f" {condition['value']} and {condition['value2']}"
    else:
        tail = f" {condition['value']}"
    return f"{condition['column']} {comparison}{tail}"


def describe_filter_rows(step: dict) -> str:
    params = step.get("params", {})
    verb = "Removed" if params.get("remove_matching") else "Kept"
    joiner = " or " if match_any(params) else " and "
    tests = joiner.join(_describe_condition(condition) for condition in read_conditions(params))
    return f"{verb} rows where {tests}"


def validate_filter_rows(columns_by_role: dict, params: dict) -> None:
    conditions = read_conditions(params)
    if not conditions:
        raise InvalidStepParamsError("Add at least one test: a column, how to compare, and a value.")
    for condition in conditions:
        comparison = condition["comparison"]
        if comparison not in ALL_COMPARISONS:
            raise InvalidStepParamsError(f"'{comparison}' isn't a comparison this step knows.")
        if comparison in _VALUELESS:
            continue
        if not str(condition["value"] or "").strip():
            raise InvalidStepParamsError(
                f"Type the value to compare '{condition['column']}' against."
            )
        if comparison.endswith("between") and not str(condition["value2"] or "").strip():
            raise InvalidStepParamsError(
                f"'{condition['column']} {comparison}' needs two values - type the second one."
            )


def required_filter_rows(params: dict) -> dict[str, list[str]]:
    return {"source": list(dict.fromkeys(c["column"] for c in read_conditions(params)))}


# --------------------------------------------------------------------------------------
# sort_rows
# --------------------------------------------------------------------------------------

#: Sort directions, as stored -> as the user reads them.
SORT_DIRECTIONS = {
    "asc": "A→Z / smallest / oldest first",
    "desc": "Z→A / largest / newest first",
}


def read_sort_order(params: dict) -> list[tuple[str, bool]]:
    """(column, ascending) pairs, first = most important.

    Recipes saved before each column had its own direction stored `columns` plus one
    `ascending`; they are read the same way.
    """
    rows = params.get("order")
    if rows:
        return [
            (str(row.get("column", "")), str(row.get("direction", "asc")) != "desc")
            for row in rows
            if isinstance(row, dict) and str(row.get("column", "")).strip()
        ]
    ascending = bool(params.get("ascending", True))
    return [(str(column), ascending) for column in params.get("columns", [])]


def apply_sort_rows(frames_by_role: dict, params: dict) -> tuple[pd.DataFrame, list[str]]:
    """Sorts by one or more columns, each in its own direction.

    Number-like text is sorted **as numbers**, so 9 comes before 10, and date-like text
    as dates, so 31-12-2008 comes before 01-01-2009. Everything else sorts A-Z ignoring
    capitals.
    """
    frame = source_frame(frames_by_role)
    order = read_sort_order(params)
    existing, missing = present_columns(frame, [column for column, _ in order])
    warnings_out = missing_warning(missing)

    if not existing:
        return frame.copy(), warnings_out

    directions = dict(order)
    sort_keys = pd.DataFrame(index=frame.index)
    for column in existing:
        values, kind, _ = as_kind(frame[column], column)
        sort_keys[column] = values if kind != "text" else values.astype("string").str.casefold()

    ordered = sort_keys.sort_values(
        by=existing, ascending=[directions[column] for column in existing], kind="stable"
    ).index
    return frame.loc[ordered].reset_index(drop=True), warnings_out


def describe_sort_rows(step: dict) -> str:
    params = step.get("params", {})
    parts = [
        f"{column} ({'smallest first' if ascending else 'largest first'})"
        for column, ascending in read_sort_order(params)
    ]
    return f"Sorted by {', then '.join(parts)}"


def validate_sort_rows(columns_by_role: dict, params: dict) -> None:
    order = read_sort_order(params)
    if not order:
        raise InvalidStepParamsError("Choose at least one column to sort by.")
    columns = [column for column, _ in order]
    repeated = sorted({column for column in columns if columns.count(column) > 1})
    if repeated:
        raise InvalidStepParamsError(f"{', '.join(repeated)} is listed twice - remove one.")


def required_sort_rows(params: dict) -> dict[str, list[str]]:
    return {"source": [column for column, _ in read_sort_order(params)]}


# --------------------------------------------------------------------------------------
# fill_missing — delegates to cleaner.steps
# --------------------------------------------------------------------------------------


def apply_fill_missing(frames_by_role: dict, params: dict) -> tuple[pd.DataFrame, list[str]]:
    """Fills blanks in the chosen columns, all with the same strategy.

    The cleaner's own step takes a per-column mapping, which needs a bespoke editor to fill
    in. Here every chosen column gets the same treatment, which covers the case this page
    actually creates — the blanks a join left behind, which are all the same kind of blank —
    and needs only two ordinary widgets.
    """
    frame = source_frame(frames_by_role)
    requested = [str(column) for column in params.get("columns", [])]
    strategy = _FILL_STRATEGY_NAMES.get(params.get("strategy", ""), "custom")

    settings: dict = {"strategy": strategy}
    if strategy == "custom":
        settings["value"] = str(params.get("value", ""))

    return STEP_REGISTRY["fill_missing"].apply(
        frame, {"by_column": {column: dict(settings) for column in requested}}
    )


def describe_fill_missing(step: dict) -> str:
    params = step.get("params", {})
    strategy = params.get("strategy", "")
    detail = f" '{params.get('value', '')}'" if strategy == "a value I type" else ""
    return f"Filled blanks in {', '.join(params.get('columns', []))} with {strategy}{detail}"


def validate_fill_missing(columns_by_role: dict, params: dict) -> None:
    if not params.get("columns"):
        raise InvalidStepParamsError("Choose at least one column to fill.")
    if params.get("strategy") not in FILL_STRATEGIES:
        raise InvalidStepParamsError(f"'{params.get('strategy')}' isn't a fill this step knows.")


def required_fill_missing(params: dict) -> dict[str, list[str]]:
    return {"source": [str(column) for column in params.get("columns", [])]}


# --------------------------------------------------------------------------------------
# drop_duplicates — delegates to cleaner.steps
# --------------------------------------------------------------------------------------


def apply_drop_duplicates(frames_by_role: dict, params: dict) -> tuple[pd.DataFrame, list[str]]:
    """Removes repeated rows, matching on chosen columns or on the whole row."""
    frame = source_frame(frames_by_role)
    before = len(frame)
    result, warnings_out = STEP_REGISTRY["drop_duplicates"].apply(
        frame,
        {
            "columns": [str(column) for column in params.get("columns", [])],
            "keep": params.get("keep", "first"),
        },
    )
    removed = before - len(result)
    if removed:
        warnings_out = list(warnings_out) + [f"Removed {removed:,} duplicate row(s)."]
    return result, warnings_out


def describe_drop_duplicates(step: dict) -> str:
    params = step.get("params", {})
    columns = params.get("columns") or []
    scope = f" matching on {', '.join(columns)}" if columns else " matching on every column"
    return f"Removed duplicate rows{scope}, keeping the {params.get('keep', 'first')}"


def validate_drop_duplicates(columns_by_role: dict, params: dict) -> None:
    if params.get("keep", "first") not in KEEP_CHOICES:
        raise InvalidStepParamsError("Keep must be the first or the last of each duplicate.")


def required_drop_duplicates(params: dict) -> dict[str, list[str]]:
    return {"source": [str(column) for column in params.get("columns", [])]}
