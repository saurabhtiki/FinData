"""Operations that summarise or rank: group & total, pivot, rank, running total.

`groupby_aggregate` looks like a duplicate of the Data Cleaner's `group_summarise`, and is
not. There a summary is a read-only derived view hanging off one table's tab. Here the
answer is a first-class named table that later steps read, join and filter — which is what
makes "weighted average rate per stock item" reachable as four ordinary steps.

`rank_within_group` and `running_total` have no counterpart anywhere in the app.
"""

import logging

import pandas as pd

from findata.transform.engine.cleaner.steps import MAX_PIVOT_COLUMNS
from findata.transform.engine.exceptions import InvalidStepParamsError
from findata.transform.engine.ops_common import (
    AGGREGATIONS,
    KIND_SAMPLE_SIZE,
    NUMERIC_ONLY_AGGREGATIONS,
    PANDAS_AGGREGATIONS,
    as_kind,
    check_aggregation,
    column_kind,
    require_columns,
    source_frame,
    to_datetime,
    to_numeric,
    unique_column_name,
)

logger = logging.getLogger(__name__)

RANK_METHODS = [
    "1, 2, 3 (every row its own rank)",
    "1, 2, 2, 4 (ties share, then skip)",
    "1, 2, 2, 3 (ties share, no gaps)",
]

#: This page's wording -> the pandas `rank(method=...)` name.
_RANK_METHODS = {
    "1, 2, 3 (every row its own rank)": "first",
    "1, 2, 2, 4 (ties share, then skip)": "min",
    "1, 2, 2, 3 (ties share, no gaps)": "dense",
    # Wording used by recipes saved before the labels were fixed.
    "1, 2, 3 (ties share the best rank)": "min",
    "dense": "dense",
}


# --------------------------------------------------------------------------------------
# calculations shared by Group and total and Pivot
# --------------------------------------------------------------------------------------


def read_calculations(params: dict, old_columns_key: str = "value_columns") -> list[tuple[str, str]]:
    """The step's (column, calculation) pairs.

    New steps store `calculations` as rows: [{"column": "Price", "calc": "min"}, ...].
    Recipes saved before that stored one calculation for every column (`value_columns` +
    `aggregation`, or Pivot's single `value_column`); they are read the same way so they
    keep giving the same answer.
    """
    rows = params.get("calculations")
    if rows:
        return [
            (str(row.get("column", "")), str(row.get("calc", "") or "sum"))
            for row in rows
            if isinstance(row, dict) and str(row.get("column", "")).strip()
        ]
    old = params.get(old_columns_key)
    columns = old if isinstance(old, list) else ([old] if old else [])
    aggregation = str(params.get("aggregation") or "sum")
    return [(str(column), aggregation) for column in columns]


def calculation_name(column: str, calc: str) -> str:
    """The new column's name: `sum of Total`."""
    return f"{calc} of {column}"


def _validate_calculations(calculations: list[tuple[str, str]]) -> None:
    if not calculations:
        raise InvalidStepParamsError(
            "Add at least one calculation (a column and what to work out)."
        )
    seen: set[tuple[str, str]] = set()
    for column, calc in calculations:
        if calc not in AGGREGATIONS:
            raise InvalidStepParamsError(f"'{calc}' isn't a calculation this step knows.")
        if (column, calc) in seen:
            raise InvalidStepParamsError(f"'{calc} of {column}' is listed twice - remove one.")
        seen.add((column, calc))


def _prepare_values(
    frame: pd.DataFrame, calculations: list[tuple[str, str]], operation: str
) -> tuple[pd.DataFrame, list[str]]:
    """A copy of the table with each calculated column read as what it holds.

    Number-like text (`1,250`) becomes numbers and date-like text becomes dates, so
    "largest" and "earliest" compare values rather than spelling. Maths that needs numbers
    is refused on a date or text column with a message saying what to pick instead.
    """
    working = frame.copy()
    warnings_out: list[str] = []
    kinds: dict[str, str] = {}
    for column, calc in calculations:
        if column not in kinds:
            # Same sample the form uses, so a column offered as numbers is read as numbers
            # (a stray "n/a" further down becomes a blank with a warning, not a refusal).
            kinds[column] = column_kind(frame[column], KIND_SAMPLE_SIZE)
        kind = kinds[column]
        if calc in NUMERIC_ONLY_AGGREGATIONS and kind == "date":
            raise InvalidStepParamsError(
                f"{operation} can't take the {calc} of '{column}' - it holds dates. "
                f"Pick earliest (min), latest (max), count, first or last."
            )
        check_aggregation(frame, column, calc, operation)

    for column, kind in kinds.items():
        needs_numbers = any(
            calc in NUMERIC_ONLY_AGGREGATIONS for name, calc in calculations if name == column
        )
        if kind == "number" or needs_numbers:
            numbers, conversion_warnings = to_numeric(frame[column], column)
            working[column] = numbers
            warnings_out.extend(conversion_warnings)
        elif kind == "date":
            working[column] = to_datetime(frame[column], column)[0]
    return working, warnings_out


def _describe_calculations(params: dict, old_columns_key: str) -> str:
    return ", ".join(
        calculation_name(column, calc)
        for column, calc in read_calculations(params, old_columns_key)
    )


# --------------------------------------------------------------------------------------
# groupby_aggregate
# --------------------------------------------------------------------------------------


def apply_groupby_aggregate(frames_by_role: dict, params: dict) -> tuple[pd.DataFrame, list[str]]:
    """Groups rows and works out one or more figures per group.

    Each calculation is its own (column, calculation) pair, so one step can give the
    smallest Price, the largest Price and the sum of Total side by side.
    """
    frame = source_frame(frames_by_role)
    group_columns = [str(column) for column in params.get("group_by", [])]
    calculations = read_calculations(params)

    require_columns(frame, group_columns, "Group and total")
    require_columns(frame, [column for column, _ in calculations], "Group and total")
    _validate_calculations(calculations)

    working, warnings_out = _prepare_values(frame, calculations, "Group and total")

    # dropna=False so a blank grouping key becomes its own row rather than vanishing —
    # silently dropping rows from a total is the worst thing a summary can do.
    grouped_rows = working.groupby(group_columns, dropna=False, observed=True)
    taken = set(group_columns)
    named: dict[str, tuple[str, str]] = {}
    for column, calc in calculations:
        name = calculation_name(column, calc)
        while name in taken:  # a group column already called "sum of Total"
            name += " (2)"
        taken.add(name)
        named[name] = (column, PANDAS_AGGREGATIONS[calc])
    grouped = grouped_rows.agg(**named).reset_index()

    if params.get("include_row_count"):
        counts = grouped_rows.size().reset_index(name="row count")
        grouped = grouped.merge(counts, on=group_columns, how="left")

    warnings_out.append(f"{len(frame):,} row(s) became {len(grouped):,} group(s).")
    return grouped, warnings_out


def describe_groupby_aggregate(step: dict) -> str:
    params = step.get("params", {})
    return (
        f"Grouped by {', '.join(params.get('group_by', []))} and worked out "
        f"{_describe_calculations(params, 'value_columns')}"
    )


def validate_groupby_aggregate(columns_by_role: dict, params: dict) -> None:
    if not params.get("group_by"):
        raise InvalidStepParamsError("Choose at least one column to group by.")
    calculations = read_calculations(params)
    _validate_calculations(calculations)
    overlap = sorted(set(params["group_by"]) & {column for column, _ in calculations})
    if overlap:
        # Inside a group every row has the same value in a group column, so any calculation
        # on it is empty of meaning (count = rows in the group, count different = 1).
        names = ", ".join(overlap)
        raise InvalidStepParamsError(
            f"{names} is already in Group by, so every row in a group has the same {names} - "
            f"calculating it tells you nothing. To count the rows in each group, turn on "
            f"'Also add a row count'. To count how many different {names} each group has, "
            f"remove it from Group by."
        )


def required_groupby_aggregate(params: dict) -> dict[str, list[str]]:
    columns = [str(column) for column in params.get("group_by", [])]
    for column, _ in read_calculations(params):
        if column not in columns:
            columns.append(column)
    return {"source": columns}


# --------------------------------------------------------------------------------------
# pivot
# --------------------------------------------------------------------------------------


def apply_pivot(frames_by_role: dict, params: dict) -> tuple[pd.DataFrame, list[str]]:
    """Turns one column's values into columns of their own — a cross-tab.

    With one calculation the new columns are just the values (North, South). With more,
    each says what it holds: "North · sum of Total", "North · max of Price".
    """
    frame = source_frame(frames_by_role)
    row_columns = [str(column) for column in params.get("row_columns", [])]
    column_column = str(params.get("column_column", ""))
    calculations = read_calculations(params, "value_column")

    require_columns(frame, [*row_columns, column_column], "Pivot")
    require_columns(frame, [column for column, _ in calculations], "Pivot")
    _validate_calculations(calculations)

    distinct = int(frame[column_column].nunique(dropna=False))
    new_columns = distinct * len(calculations)
    if new_columns > MAX_PIVOT_COLUMNS:
        raise InvalidStepParamsError(
            f"'{column_column}' has {distinct:,} different values, which would make "
            f"{new_columns:,} columns with {len(calculations)} calculation(s) (the limit is "
            f"{MAX_PIVOT_COLUMNS:,}). Pick fewer calculations, a column with fewer values, "
            f"or group them into ranges first."
        )

    working, warnings_out = _prepare_values(frame, calculations, "Pivot")
    if working.empty:  # e.g. after a filter that kept nothing: nothing to spread out
        return pd.DataFrame(columns=row_columns), warnings_out

    pieces = []
    for column, calc in calculations:
        piece = pd.pivot_table(
            working,
            index=row_columns,
            columns=column_column,
            values=column,
            aggfunc=PANDAS_AGGREGATIONS[calc],
            dropna=False,
            observed=True,
        )
        label = calculation_name(column, calc)
        piece.columns = pd.MultiIndex.from_tuples([(spread, label) for spread in piece.columns])
        pieces.append(piece)
    pivoted = pd.concat(pieces, axis=1)

    # Each across-value's calculations sit together: North · sum, North · max, South · ...
    spread_order = list(dict.fromkeys(spread for spread, _ in pivoted.columns))
    labels = [calculation_name(column, calc) for column, calc in calculations]
    present = set(pivoted.columns)
    ordered = [(spread, label) for spread in spread_order for label in labels if (spread, label) in present]
    pivoted = pivoted[ordered]
    if len(calculations) == 1:
        spread = [str(value) for value, _ in ordered]
    else:
        spread = [f"{value} · {label}" for value, label in ordered]

    # Spread-out values become column names; one equal to a row column ("Region") would
    # clash with it, so they are made unique before the row columns come back.
    pivoted.columns = _distinct_names([*map(str, row_columns), *spread])[len(row_columns):]
    pivoted = pivoted.reset_index()
    pivoted.columns = _distinct_names([str(label) for label in pivoted.columns])
    pivoted.columns.name = None
    return pivoted, warnings_out


def _distinct_names(names: list[str]) -> list[str]:
    """Column names with repeats (any capitals) made unique: Region, Region (2)."""
    seen: set[str] = set()
    out = []
    for name in names:
        candidate, number = name, 2
        while candidate.casefold() in seen:
            candidate = f"{name} ({number})"
            number += 1
        seen.add(candidate.casefold())
        out.append(candidate)
    return out


def describe_pivot(step: dict) -> str:
    params = step.get("params", {})
    return (
        f"Pivoted {_describe_calculations(params, 'value_column')} with "
        f"{', '.join(params.get('row_columns', []))} down and {params.get('column_column')} across"
    )


def validate_pivot(columns_by_role: dict, params: dict) -> None:
    if not params.get("row_columns"):
        raise InvalidStepParamsError("Choose at least one column for the rows.")
    if not str(params.get("column_column", "")).strip():
        raise InvalidStepParamsError("Choose the column whose values become the new columns.")
    _validate_calculations(read_calculations(params, "value_column"))
    if params.get("column_column") in params.get("row_columns", []):
        raise InvalidStepParamsError("The across column can't also be one of the down columns.")


def required_pivot(params: dict) -> dict[str, list[str]]:
    columns = [str(column) for column in params.get("row_columns", [])]
    columns.append(str(params.get("column_column", "")))
    for column, _ in read_calculations(params, "value_column"):
        if column not in columns:
            columns.append(column)
    return {"source": columns}


# --------------------------------------------------------------------------------------
# rank_within_group
# --------------------------------------------------------------------------------------


def apply_rank_within_group(frames_by_role: dict, params: dict) -> tuple[pd.DataFrame, list[str]]:
    """Numbers the rows 1, 2, 3 ... within each group, ordered by a number or date column.

    Combined with a filter on the new column, this is also how "the top 3 per customer" is
    done — which is why there is no separate top-N operation. Text is refused: an
    alphabetical "rank" of names is a sort, not a ranking.
    """
    frame = source_frame(frames_by_role)
    group_columns = [str(column) for column in params.get("group_by", [])]
    order_column = str(params.get("order_by", ""))

    require_columns(frame, [*group_columns, order_column], "Rank within a group")

    values, kind, warnings_out = as_kind(frame[order_column], order_column)
    if kind == "text":
        raise InvalidStepParamsError(
            f"Rank works on numbers and dates only, and '{order_column}' holds text. "
            f"Use Sort rows to put it in A-Z order."
        )

    ascending = bool(params.get("ascending", False))
    method = _RANK_METHODS.get(params.get("method", RANK_METHODS[0]), "min")

    result = frame.copy()
    ranking = pd.DataFrame({"value": values})
    if group_columns:
        ranking[group_columns] = frame[group_columns]
        ranks = ranking.groupby(group_columns, dropna=False, observed=True)["value"].rank(
            method=method, ascending=ascending
        )
    else:
        ranks = ranking["value"].rank(method=method, ascending=ascending)

    new_name = unique_column_name(result, str(params.get("new_column") or "rank"))
    result[new_name] = ranks.astype("Int64")
    return result, warnings_out


def describe_rank_within_group(step: dict) -> str:
    params = step.get("params", {})
    direction = "smallest / oldest first" if params.get("ascending") else "largest / newest first"
    within = f" within {', '.join(params['group_by'])}" if params.get("group_by") else ""
    return f"Ranked by {params.get('order_by')} ({direction}){within}"


def validate_rank_within_group(columns_by_role: dict, params: dict) -> None:
    if not str(params.get("order_by", "")).strip():
        raise InvalidStepParamsError("Choose the column that decides the order.")


def required_rank_within_group(params: dict) -> dict[str, list[str]]:
    return {
        "source": [str(column) for column in params.get("group_by", [])]
        + [str(params.get("order_by", ""))]
    }


# --------------------------------------------------------------------------------------
# running_total
# --------------------------------------------------------------------------------------


def apply_running_total(frames_by_role: dict, params: dict) -> tuple[pd.DataFrame, list[str]]:
    """Adds a column that accumulates down the table, optionally restarting per group."""
    frame = source_frame(frames_by_role)
    value_column = str(params.get("value_column", ""))
    group_columns = [str(column) for column in params.get("group_by", [])]
    order_column = str(params.get("order_by", "") or "")

    require_columns(frame, [value_column, *group_columns], "Running total")
    if order_column:
        require_columns(frame, [order_column], "Running total")

    numbers, warnings_out = to_numeric(frame[value_column], value_column)
    working = frame.copy()
    working["_running_value"] = numbers

    # Sort by the chosen order, accumulate, then restore the table's original order — so
    # the running total is correct without the step silently reordering the user's rows.
    ordered_index = working.index
    if order_column:
        ordered_index = working.sort_values(by=order_column, kind="stable").index

    ordered = working.loc[ordered_index]
    if group_columns:
        totals = ordered.groupby(group_columns, dropna=False, observed=True)["_running_value"].cumsum()
    else:
        totals = ordered["_running_value"].cumsum()

    result = frame.copy()
    new_name = unique_column_name(result, str(params.get("new_column") or f"running {value_column}"))
    result[new_name] = totals.reindex(result.index)
    return result, warnings_out


def describe_running_total(step: dict) -> str:
    params = step.get("params", {})
    within = f" within {', '.join(params['group_by'])}" if params.get("group_by") else ""
    ordered = f", ordered by {params['order_by']}" if params.get("order_by") else ""
    return f"Running total of {params.get('value_column')}{within}{ordered}"


def validate_running_total(columns_by_role: dict, params: dict) -> None:
    if not str(params.get("value_column", "")).strip():
        raise InvalidStepParamsError("Choose the column to total.")


def required_running_total(params: dict) -> dict[str, list[str]]:
    columns = [str(params.get("value_column", ""))]
    columns += [str(column) for column in params.get("group_by", [])]
    if params.get("order_by"):
        columns.append(str(params["order_by"]))
    return {"source": columns}
