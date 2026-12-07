"""Operations that read more than one table: join, lookup, append.

These are the reason this page exists. Nothing anywhere else in the app puts two uploaded
files together, and the requirements document's worked example (section 3) is a join
followed by a calculated column followed by a group total.

`lookup` is a deliberate second face on the same machinery as `merge`. A left join that
brings back three named columns is what people mean by VLOOKUP, and asking them to pick a
join type and then drop eleven unwanted columns afterwards is the kind of friction that
sends someone back to Excel. The requirements document names it for that reason.

Both warn loudly about the two things that silently ruin a join: keys of different types
that therefore match nothing, and a many-to-many key that multiplies rows.
"""

import logging

import pandas as pd

from findata.transform.engine.exceptions import InvalidStepParamsError
from findata.transform.engine.ops_common import missing_warning, present_columns, require_columns

logger = logging.getLogger(__name__)

_MATCH_FLAG = "__match_flag__"
_BLANK_KEY = "__blank_key__"

JOIN_TYPES = [
    "keep all rows from the left table",
    "keep only rows that match",
    "keep all rows from the right table",
    "keep all rows from both",
]

#: This page's wording -> the pandas `how=` name.
_JOIN_TYPES = {
    "keep all rows from the left table": "left",
    "keep only rows that match": "inner",
    "keep all rows from the right table": "right",
    "keep all rows from both": "outer",
}


def _matchable(
    left: pd.DataFrame, right: pd.DataFrame, left_keys: list[str], right_keys: list[str]
) -> tuple[pd.DataFrame, pd.DataFrame, list[str]]:
    """Makes two tables' join keys comparable, warning when they weren't.

    This is the single most common reason a join returns nothing in this app: uploads are
    read as text, so a `customer_id` that has been converted to a number on one side and
    left as text on the other matches not one row. Rather than hand back an empty table and
    let the user guess, both sides are compared as trimmed text and the mismatch is named.

    Keys are only *compared* as text; neither table's own columns are changed.
    """
    left_working = left.copy()
    right_working = right.copy()
    warnings_out: list[str] = []

    for left_key, right_key in zip(left_keys, right_keys, strict=True):
        left_series = left_working[left_key]
        right_series = right_working[right_key]
        if left_series.dtype == right_series.dtype:
            continue

        warnings_out.append(
            f"'{left_key}' and '{right_key}' hold different kinds of value "
            f"({left_series.dtype} and {right_series.dtype}), so they were matched as text."
        )
        left_working[left_key] = _as_key_text(left_series)
        right_working[right_key] = _as_key_text(right_series)

    return left_working, right_working, warnings_out


def _as_key_text(series: pd.Series) -> pd.Series:
    """A join key as trimmed text, with a whole number losing its trailing `.0`.

    `pd.to_numeric` turns the text `1001` into the float `1001.0`, whose string form is
    `"1001.0"` — which would then match nothing on the text side. Normalising both to
    `"1001"` is what makes the text comparison actually work.
    """
    if pd.api.types.is_numeric_dtype(series):
        whole = series.dropna().map(lambda value: float(value).is_integer()).all()
        if whole:
            return series.astype("Int64").astype("string").str.strip()
    return series.astype("string").str.strip()


def _blank_keys(frame: pd.DataFrame, keys: list[str]) -> pd.Series:
    """True where any join key is blank (missing, or only spaces)."""
    blank = pd.Series(False, index=frame.index)
    for key in keys:
        column = frame[key]
        blank |= column.isna() | column.astype("string").str.strip().eq("").fillna(False)
    return blank


def _keep_blanks_apart(frame: pd.DataFrame, keys: list[str], side: str) -> pd.DataFrame:
    """Adds a hidden key that is unique on rows with a blank key, so a blank never matches
    another blank (pandas would pair every blank with every blank and multiply rows)."""
    blank = _blank_keys(frame, keys)
    marker = pd.Series("", index=frame.index, dtype="object")
    marker[blank] = [f"{side}{position}" for position in range(int(blank.sum()))]
    return frame.assign(**{_BLANK_KEY: marker.to_numpy()})


def _row_growth_warning(before: int, after: int, operation: str) -> list[str]:
    """Names a join that multiplied rows, which is almost always a surprise."""
    if after <= before:
        return []
    return [
        f"{operation} turned {before:,} row(s) into {after:,} - the matching column has "
        f"repeats in the other table, so some rows were matched more than once."
    ]


# --------------------------------------------------------------------------------------
# merge
# --------------------------------------------------------------------------------------


def apply_merge(frames_by_role: dict, params: dict) -> tuple[pd.DataFrame, list[str]]:
    """Joins two tables on one or more matching columns."""
    left = frames_by_role.get("left")
    right = frames_by_role.get("right")
    if not isinstance(left, pd.DataFrame) or not isinstance(right, pd.DataFrame):
        raise InvalidStepParamsError("Join needs two tables.")

    left_keys = [str(column) for column in params.get("left_on", [])]
    right_keys = [str(column) for column in params.get("right_on", [])] or left_keys

    require_columns(left, left_keys, "Join")
    require_columns(right, right_keys, "Join")
    if len(left_keys) != len(right_keys):
        raise InvalidStepParamsError(
            f"Join needs the same number of matching columns on each side - got "
            f"{len(left_keys)} and {len(right_keys)}."
        )

    left_working, right_working, warnings_out = _matchable(left, right, left_keys, right_keys)
    how = _JOIN_TYPES.get(params.get("join_type", JOIN_TYPES[0]), "left")

    left_working = _keep_blanks_apart(left_working, left_keys, "L")
    right_working = _keep_blanks_apart(right_working, right_keys, "R")
    merged = left_working.merge(
        right_working,
        left_on=[*left_keys, _BLANK_KEY],
        right_on=[*right_keys, _BLANK_KEY],
        how=how,
        suffixes=("", params.get("suffix") or "_from_right"),
        indicator=_MATCH_FLAG,
    )
    # Counted from pandas' own match flag, so clashing column names can't skew the count.
    flags = merged.pop(_MATCH_FLAG)
    merged = merged.drop(columns=[_BLANK_KEY])
    warnings_out.extend(_row_growth_warning(len(left), len(merged), "The join"))
    unmatched = int((flags != "both").sum())
    if unmatched:
        warnings_out.append(f"{unmatched:,} row(s) found no match in the other table.")

    return merged, warnings_out


def describe_merge(step: dict) -> str:
    params = step.get("params", {})
    inputs = step.get("inputs", {})
    keys = ", ".join(params.get("left_on", []))
    return f"Joined {inputs.get('left')} with {inputs.get('right')} on {keys}"


def validate_merge(columns_by_role: dict, params: dict) -> None:
    if not params.get("left_on"):
        raise InvalidStepParamsError("Choose the matching column(s) in the first table.")
    right_keys = params.get("right_on") or params.get("left_on")
    if len(params["left_on"]) != len(right_keys):
        raise InvalidStepParamsError("Pick the same number of matching columns on each side.")


def required_merge(params: dict) -> dict[str, list[str]]:
    return {
        "left": [str(column) for column in params.get("left_on", [])],
        "right": [str(column) for column in (params.get("right_on") or params.get("left_on") or [])],
    }


# --------------------------------------------------------------------------------------
# lookup
# --------------------------------------------------------------------------------------


def apply_lookup(frames_by_role: dict, params: dict) -> tuple[pd.DataFrame, list[str]]:
    """Brings chosen columns across from another table, matched on a key. VLOOKUP.

    Always a left join, so the table being added to never loses a row — the property that
    makes this safe to reach for, and the reason it is a separate operation from `merge`
    rather than a preset of it.
    """
    source = frames_by_role.get("source")
    other = frames_by_role.get("lookup_table")
    if not isinstance(source, pd.DataFrame) or not isinstance(other, pd.DataFrame):
        raise InvalidStepParamsError("Lookup needs two tables.")

    source_key = str(params.get("source_key", ""))
    other_key = str(params.get("lookup_key", "") or source_key)
    wanted = [str(column) for column in params.get("bring_columns", [])]

    require_columns(source, [source_key], "Lookup")
    require_columns(other, [other_key], "Lookup")

    # The key itself comes across anyway; asking for it again would select it twice.
    wanted = [column for column in wanted if column != other_key]
    existing, missing = present_columns(other, wanted)
    warnings_out = missing_warning(missing)
    if not existing:
        raise InvalidStepParamsError(
            "Choose at least one column to bring across from the other table."
        )

    # One row per key, so a lookup can never multiply the rows of the table it is adding
    # to. That is the difference between a lookup and a join, and the user is told when it
    # mattered.
    slim = other[[other_key, *existing]].copy()
    slim = slim[~_blank_keys(slim, [other_key])]  # a blank key never matches a blank key
    duplicates = int(slim[other_key].duplicated().sum())
    if duplicates:
        slim = slim.drop_duplicates(subset=[other_key], keep="first")
        warnings_out.append(
            f"'{other_key}' repeats {duplicates:,} time(s) in the other table; the first "
            f"match for each was used."
        )

    source_working, slim_working, key_warnings = _matchable(source, slim, [source_key], [other_key])
    warnings_out.extend(key_warnings)

    if other_key != source_key:
        slim_working = slim_working.rename(columns={other_key: source_key})

    merged = source_working.merge(
        slim_working, on=source_key, how="left", suffixes=("", "_looked_up"), indicator=_MATCH_FLAG
    )
    unmatched = int((merged.pop(_MATCH_FLAG) != "both").sum())
    if unmatched:
        warnings_out.append(
            f"{unmatched:,} row(s) had no matching '{source_key}' in the other table, so "
            f"their new columns are blank."
        )
    return merged, warnings_out


def describe_lookup(step: dict) -> str:
    params = step.get("params", {})
    brought = ", ".join(params.get("bring_columns", []))
    return (
        f"Brought {brought} from {step.get('inputs', {}).get('lookup_table')}, matched on "
        f"{params.get('source_key')}"
    )


def validate_lookup(columns_by_role: dict, params: dict) -> None:
    if not str(params.get("source_key", "")).strip():
        raise InvalidStepParamsError("Choose the matching column in this table.")
    if not params.get("bring_columns"):
        raise InvalidStepParamsError("Choose at least one column to bring across.")


def required_lookup(params: dict) -> dict[str, list[str]]:
    return {
        "source": [str(params.get("source_key", ""))],
        "lookup_table": [
            str(params.get("lookup_key") or params.get("source_key", "")),
            *[str(column) for column in params.get("bring_columns", [])],
        ],
    }


# --------------------------------------------------------------------------------------
# concat
# --------------------------------------------------------------------------------------


def apply_concat(frames_by_role: dict, params: dict) -> tuple[pd.DataFrame, list[str]]:
    """Stacks two or more tables on top of each other, lining up matching column names.

    A column only some of the tables have is kept and left blank in the others, and the
    tables that were missing it are named. Dropping it instead would quietly lose data;
    failing would be useless for the common case of twelve monthly files where one month
    gained a column.
    """
    frames = frames_by_role.get("frames")
    names = params.get("_frame_names") or []
    if not isinstance(frames, list) or len(frames) < 2:
        raise InvalidStepParamsError("Choose at least two tables to append.")

    warnings_out: list[str] = []
    shared = set(frames[0].columns)
    everything: set[str] = set()
    for frame in frames:
        shared &= set(frame.columns)
        everything |= set(frame.columns)

    if not shared:
        raise InvalidStepParamsError(
            "These tables have no column names in common, so there is nothing to line up. "
            "Rename the columns to match first."
        )

    partial = everything - shared
    if partial:
        listed = ", ".join(sorted(str(column) for column in partial)[:8])
        warnings_out.append(
            f"{len(partial)} column(s) aren't in every table and are blank where they were "
            f"missing: {listed}."
        )

    if params.get("add_source_column"):
        label_column = "source table"
        number = 2
        while label_column in everything:  # never overwrite a real column
            label_column = f"source table ({number})"
            number += 1
        labelled = []
        for position, frame in enumerate(frames):
            tagged = frame.copy()
            tagged[label_column] = names[position] if position < len(names) else f"table {position + 1}"
            labelled.append(tagged)
        frames = labelled

    combined = pd.concat(frames, ignore_index=True, sort=False)
    warnings_out.append(
        f"Stacked {len(frames)} table(s) into {len(combined):,} row(s)."
    )
    return combined, warnings_out


def describe_concat(step: dict) -> str:
    names = step.get("inputs", {}).get("frames") or []
    return f"Appended {', '.join(str(name) for name in names)}"


def validate_concat(columns_by_role: dict, params: dict) -> None:
    """Nothing to check beyond the table count, which the pipeline enforces for a multi role."""


def required_concat(params: dict) -> dict[str, list[str]]:
    return {"frames": []}
