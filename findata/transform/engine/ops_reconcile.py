"""Reconcile two tables: match rows on key columns, then compare amounts (Phase 19).

A port of the Streamlit tool `TikitarAi/utils/recon_core_reco.py` (Books vs GSTR-2B and the
like), with three changes agreed with the user:

- The "Replace values" list is typed on the form, not uploaded as a file.
- Special characters are ignored in keys by default, with a "but keep these" box, so
  `Inv-12`, `INV 12` and `inv/12` all match `INV12`.
- Rows whose key is blank are kept (as Unmatched, key "(blank)") so totals tie to the
  source totals. The old tool dropped them.

The answer is one table: every Left row, then every Right row. Each side's own columns are
kept apart with an `L: ` / `R: ` prefix; per pair of reconciled columns there is a Status
and a Difference (and, row by row, the row it matched on the other side).
`summarise` reads the totals back off that table, for the summary cards and the Excel file.
"""

import logging
import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import NoReturn

import numpy as np
import pandas as pd

from findata.transform.engine.exceptions import InvalidStepParamsError
from findata.transform.engine.ops_common import samples, to_numeric

logger = logging.getLogger(__name__)

METHOD_SUM = "Total per key"
METHOD_ROW = "Row by row"
METHODS = [METHOD_SUM, METHOD_ROW]
#: The method's name in the Excel summary, as the original tool printed it.
METHOD_NAMES = {METHOD_SUM: "Sum Value", METHOD_ROW: "Row Value"}

SIDE_COLUMN = "Side"
ROW_COLUMN = "Row no."
KEY_COLUMN = "Match key"
LEFT = "Left"
RIGHT = "Right"
LEFT_PREFIX = "L: "
RIGHT_PREFIX = "R: "
MATCHED = "Matched"
UNMATCHED = "Unmatched"
BLANK_KEY = "(blank)"
#: Between the parts of a key made of several columns. Spaces and "|" are cleaned out of
#: each part by default, so two different keys can't run together into one.
KEY_JOINER = " | "
#: Room for float noise, so 0.1 + 0.2 still matches 0.3 at a tolerance of 0.
_KEY_SEPARATOR = "\x1f"  # inside the matching only (a "|" or space could be kept in a key)
_EPSILON = 1e-9
_DECIMALS = 6


# --------------------------------------------------------------------------------------
# Reading the form's values
# --------------------------------------------------------------------------------------


def read_pairs(params: dict, name: str) -> list[tuple[str, str]]:
    """The (left column, right column) pairs of a pairs box, skipping fully empty rows."""
    pairs = []
    for row in params.get(name) or []:
        if not isinstance(row, dict):
            continue
        left = str(row.get("left") or "")
        right = str(row.get("right") or "")
        if left.strip() or right.strip():
            pairs.append((left, right))
    return pairs


def read_replace_rules(params: dict) -> list[tuple[str, str]]:
    """The (replace, replace with) rows, in order. A blank "replace with" removes the text."""
    rules = []
    for row in params.get("replace_values") or []:
        if not isinstance(row, dict):
            continue
        find = str(row.get("find") or "").strip()
        if find:
            rules.append((find, str(row.get("replace_with") or "").strip()))
    return rules


def pair_labels(pairs: list[tuple[str, str]]) -> list[str]:
    """A name per reconciled pair, e.g. "IGST-IGST"; a repeat gets " (2)" added."""
    labels: list[str] = []
    for left, right in pairs:
        label = f"{left}-{right}"
        number = 2
        while label in labels:
            label = f"{left}-{right} ({number})"
            number += 1
        labels.append(label)
    return labels


def method_of(params: dict) -> str:
    method = str(params.get("method") or METHOD_SUM)
    return method if method in METHODS else METHOD_SUM


def tolerance_of(params: dict) -> float:
    """The tolerance as a number (empty means 0)."""
    value = params.get("tolerance")
    if value in (None, ""):
        return 0.0
    try:
        number = float(value)
    except (TypeError, ValueError) as error:
        logger.warning("Reconcile tolerance %r is not a number.", value)
        raise InvalidStepParamsError(f"Tolerance needs a number, but got '{value}'.") from error
    if not math.isfinite(number):
        logger.warning("Reconcile tolerance %r is not a finite number.", value)
        raise InvalidStepParamsError(
            f"Tolerance needs an ordinary number such as 1, not '{value}'."
        )
    return number


# --------------------------------------------------------------------------------------
# Keys
# --------------------------------------------------------------------------------------


def key_cleaner(params: dict) -> Callable[[str], str]:
    """The function that turns one key value into its matching form.

    Order: Replace values (top to bottom, not case sensitive), then special characters,
    then upper/lower case. E.g. with "PVT LTD" -> blank: "ABC Pvt. Ltd." -> "ABC . " -> "ABC".
    """
    rules = [
        (re.compile(re.escape(find), re.IGNORECASE), replacement)
        for find, replacement in read_replace_rules(params)
    ]
    ignore_special = bool(params.get("ignore_special", True))
    keep = set(str(params.get("keep_characters") or ""))
    ignore_case = bool(params.get("ignore_case", True))

    def clean(text: str) -> str:
        for pattern, replacement in rules:
            # A function, so a "\1" typed in the box is plain text, not a regex group.
            text = pattern.sub(lambda _match, value=replacement: value, text)
        if ignore_special:
            text = "".join(char for char in text if char.isalnum() or char in keep)
        else:
            text = text.strip()
        return text.upper() if ignore_case else text

    return clean


def _number_text(value) -> str:
    """12 / 12.0 -> "12", 12.5 -> "12.5"."""
    if isinstance(value, (int, np.integer)):
        return str(int(value))
    number = float(value)
    return str(int(number)) if number.is_integer() else str(value)


def _value_text(value) -> str:
    """One cell of a mixed (text) key column: a number read from Excel loses its ".0" too,
    so 12.0 next to "INV-7" still matches 12, not 120."""
    if pd.api.types.is_scalar(value) and pd.isna(value):
        return ""
    if isinstance(value, (int, float, np.integer, np.floating)) and not isinstance(
        value, (bool, np.bool_)
    ):
        return _number_text(value)
    return str(value)


def _as_text(series: pd.Series) -> pd.Series:
    """A key column as plain text ("" for a blank); a whole number loses its ".0"."""
    if pd.api.types.is_bool_dtype(series):
        return series.astype("string").fillna("").astype(object)
    if pd.api.types.is_numeric_dtype(series):
        return series.map(lambda value: "" if pd.isna(value) else _number_text(value)).astype(
            object
        )
    if series.dtype == object:
        return series.map(_value_text).astype(object)
    return series.astype("string").fillna("").astype(object)


def build_keys(
    frame: pd.DataFrame, columns: list[str], clean: Callable[[str], str]
) -> tuple[pd.Series, pd.Series]:
    """(match key per row, True where every key part is blank after cleaning)."""
    parts = []
    for column in columns:
        text = _as_text(frame[column])
        cleaned = {value: clean(value) for value in pd.unique(text)}  # once per distinct value
        parts.append(text.map(cleaned))
    if not parts:
        empty = pd.Series("", index=frame.index, dtype=object)
        return empty, pd.Series(True, index=frame.index)
    blank = pd.Series(True, index=frame.index)
    for part in parts:
        blank &= part.eq("")
    keys = parts[0].copy()
    for part in parts[1:]:  # a separator no key text can hold; shown as " | "
        keys = keys + _KEY_SEPARATOR + part
    return keys, blank


def shown_key(key: str) -> str:
    return key.replace(_KEY_SEPARATOR, KEY_JOINER)


# --------------------------------------------------------------------------------------
# Amounts
# --------------------------------------------------------------------------------------


def amounts(series: pd.Series) -> pd.Series:
    """A reconcile column as numbers; blanks and text count as 0."""
    numbers, _ = to_numeric(series, str(series.name))
    return numbers.fillna(0.0).astype("float64")


def _text_values_warning(series: pd.Series, column: str, side: str) -> list[str]:
    numbers, _ = to_numeric(series, column)
    filled = series.astype("string").str.strip().fillna("").ne("")
    failed = numbers.isna() & filled
    if not failed.any():
        return []
    return [
        f"{side} column '{column}' has {int(failed.sum()):,} value(s) that aren't numbers, "
        f"such as {samples(series, failed)}. They count as 0."
    ]


# --------------------------------------------------------------------------------------
# Matching
# --------------------------------------------------------------------------------------


@dataclass
class _SideResult:
    matched: np.ndarray  # bool per row
    difference: np.ndarray  # float per row
    partner: np.ndarray | None = None  # row no. on the other side (0 = none), row by row only


def _match_by_total(
    left_keys: pd.Series,
    left_blank: pd.Series,
    left_values: pd.Series,
    right_keys: pd.Series,
    right_blank: pd.Series,
    right_values: pd.Series,
    tolerance: float,
) -> tuple[_SideResult, _SideResult]:
    """Total per key: add up each side per key; a key matches when the totals agree."""
    left_totals = left_values[~left_blank].groupby(left_keys[~left_blank]).sum()
    right_totals = right_values[~right_blank].groupby(right_keys[~right_blank]).sum()
    every_key = left_totals.index.union(right_totals.index)
    difference = left_totals.reindex(every_key, fill_value=0.0) - right_totals.reindex(
        every_key, fill_value=0.0
    )
    # Rounded first, so totals that differ only by float noise (1e-8 on 10 crore) match.
    close = difference.index[difference.round(_DECIMALS).abs() <= tolerance + _EPSILON]
    # A key on one side only never matches, even when its total is 0 or within tolerance.
    matched_keys = set(close.intersection(left_totals.index.intersection(right_totals.index)))

    def side(keys, blank, values, sign) -> _SideResult:
        matched = keys.isin(matched_keys).to_numpy() & ~blank.to_numpy()
        per_key = keys.map(difference).astype("float64").to_numpy()
        own = (values * sign).to_numpy()  # a blank-key row: just its own amount
        return _SideResult(matched, np.where(blank.to_numpy(), own, per_key))

    return (
        side(left_keys, left_blank, left_values, 1.0),
        side(right_keys, right_blank, right_values, -1.0),
    )


def _positions_by_key(keys: pd.Series, blank: pd.Series) -> dict[str, list[int]]:
    grouped: dict[str, list[int]] = {}
    for position, (key, is_blank) in enumerate(zip(keys.tolist(), blank.tolist(), strict=True)):
        if not is_blank:
            grouped.setdefault(key, []).append(position)
    return grouped


def _match_row_by_row(
    left_keys: pd.Series,
    left_blank: pd.Series,
    left_values: pd.Series,
    right_keys: pd.Series,
    right_blank: pd.Series,
    right_values: pd.Series,
    tolerance: float,
) -> tuple[_SideResult, _SideResult]:
    """Row by row: within a key, each Left row (top to bottom) takes the first unused Right
    row whose amount is within the tolerance. One-to-one, as the original tool did."""
    left_amounts = left_values.to_numpy()
    right_amounts = right_values.to_numpy()
    left_partner = np.full(len(left_amounts), -1)
    right_partner = np.full(len(right_amounts), -1)
    right_groups = _positions_by_key(right_keys, right_blank)

    for key, left_positions in _positions_by_key(left_keys, left_blank).items():
        right_positions = right_groups.get(key)
        if not right_positions:
            continue
        used = [False] * len(right_positions)
        for left_position in left_positions:
            for index, right_position in enumerate(right_positions):
                if used[index]:
                    continue
                gap = round(
                    abs(left_amounts[left_position] - right_amounts[right_position]), _DECIMALS
                )
                if gap <= tolerance + _EPSILON:
                    used[index] = True
                    left_partner[left_position] = right_position
                    right_partner[right_position] = left_position
                    break

    def side(partner, own, other, sign) -> _SideResult:
        matched = partner >= 0
        partner_amount = np.where(
            matched, other[np.clip(partner, 0, None)] if len(other) else 0.0, 0.0
        )
        # Left − Right: a matched row against its partner, an unmatched one against 0.
        difference = np.where(matched, sign * (own - partner_amount), sign * own)
        return _SideResult(matched, difference, np.where(matched, partner + 1, 0))

    return (
        side(left_partner, left_amounts, right_amounts, 1.0),
        side(right_partner, right_amounts, left_amounts, -1.0),
    )


# --------------------------------------------------------------------------------------
# The step
# --------------------------------------------------------------------------------------


def _side_frame(
    frame: pd.DataFrame, side: str, prefix: str, keys: pd.Series, blank: pd.Series
) -> pd.DataFrame:
    shown_keys = keys.map(shown_key).where(~blank, BLANK_KEY)
    head = pd.DataFrame(
        {
            SIDE_COLUMN: side,
            ROW_COLUMN: np.arange(1, len(frame) + 1),
            KEY_COLUMN: shown_keys.to_numpy(),
        }
    )
    body = frame.reset_index(drop=True)
    body.columns = [f"{prefix}{column}" for column in body.columns]
    return pd.concat([head, body], axis=1)


def _many_to_many_warning(left_keys, left_blank, right_keys, right_blank) -> list[str]:
    left_counts = left_keys[~left_blank].value_counts()
    right_counts = right_keys[~right_blank].value_counts()
    both = left_counts[left_counts > 1].index.intersection(right_counts[right_counts > 1].index)
    if both.empty:
        return []
    return [
        f"{len(both):,} key(s) have more than one row on both sides, such as '{shown_key(both[0])}'. "
        f"Total per key adds them up; Row by row pairs them top to bottom."
    ]


def _blank_key_warning(left_blank: pd.Series, right_blank: pd.Series) -> list[str]:
    parts = []
    if left_blank.any():
        parts.append(f"{int(left_blank.sum()):,} Left row(s)")
    if right_blank.any():
        parts.append(f"{int(right_blank.sum()):,} Right row(s)")
    if not parts:
        return []
    return [
        f"{' and '.join(parts)} have no key, so they are kept as Unmatched with key '{BLANK_KEY}'."
    ]


def apply_reconcile(frames_by_role: dict, params: dict) -> tuple[pd.DataFrame, list[str]]:
    """Matches the Left and Right tables on the key pairs and compares each amount pair."""
    left = frames_by_role.get("left")
    right = frames_by_role.get("right")
    if not isinstance(left, pd.DataFrame) or not isinstance(right, pd.DataFrame):
        logger.warning("Reconcile run without both tables")
        raise InvalidStepParamsError("Reconcile needs a Left table and a Right table.")

    key_pairs = read_pairs(params, "key_pairs")
    amount_pairs = read_pairs(params, "amount_pairs")
    # The same checks as before saving, against the tables as they are now (a replay on
    # next month's upload may meet a renamed column).
    validate_reconcile(
        {"left": [str(c) for c in left.columns], "right": [str(c) for c in right.columns]}, params
    )
    tolerance = tolerance_of(params)
    method = method_of(params)
    match = _match_row_by_row if method == METHOD_ROW else _match_by_total

    clean = key_cleaner(params)
    left = left.reset_index(drop=True)
    right = right.reset_index(drop=True)
    left_keys, left_blank = build_keys(left, [pair[0] for pair in key_pairs], clean)
    right_keys, right_blank = build_keys(right, [pair[1] for pair in key_pairs], clean)

    left_part = _side_frame(left, LEFT, LEFT_PREFIX, left_keys, left_blank)
    right_part = _side_frame(right, RIGHT, RIGHT_PREFIX, right_keys, right_blank)
    pair_columns: list[str] = []
    warnings_out = _blank_key_warning(left_blank, right_blank)

    for label, (left_column, right_column) in zip(
        pair_labels(amount_pairs), amount_pairs, strict=True
    ):
        warnings_out += _text_values_warning(left[left_column], left_column, LEFT)
        warnings_out += _text_values_warning(right[right_column], right_column, RIGHT)
        left_result, right_result = match(
            left_keys,
            left_blank,
            amounts(left[left_column]),
            right_keys,
            right_blank,
            amounts(right[right_column]),
            tolerance,
        )
        status, difference = f"{label} Status", f"{label} Difference"
        pair_columns += [status, difference]
        for part, result in ((left_part, left_result), (right_part, right_result)):
            part[status] = np.where(result.matched, MATCHED, UNMATCHED)
            part[difference] = np.round(result.difference, _DECIMALS)
        if method == METHOD_ROW:
            partner = f"{label} Matched row"
            pair_columns.append(partner)
            for part, result in ((left_part, left_result), (right_part, right_result)):
                part[partner] = pd.array(
                    [value if value else pd.NA for value in result.partner.tolist()], dtype="Int64"
                )

    warnings_out += _many_to_many_warning(left_keys, left_blank, right_keys, right_blank)
    order = [
        SIDE_COLUMN,
        ROW_COLUMN,
        KEY_COLUMN,
        *[column for column in left_part.columns if column.startswith(LEFT_PREFIX)],
        *[column for column in right_part.columns if column.startswith(RIGHT_PREFIX)],
        *pair_columns,
    ]
    result = pd.concat([left_part, right_part], ignore_index=True, sort=False)
    return result[order], warnings_out


def describe_reconcile(step: dict) -> str:
    params = step.get("params", {})
    inputs = step.get("inputs", {})
    keys = ", ".join(f"{left} ↔ {right}" for left, right in read_pairs(params, "key_pairs")) or "?"
    labels = ", ".join(pair_labels(read_pairs(params, "amount_pairs"))) or "?"
    return (
        f"Reconciled {inputs.get('left')} with {inputs.get('right')} on {keys}: "
        f"{labels} ({method_of(params).lower()})"
    )


def _refuse(message: str) -> NoReturn:
    logger.info("Reconcile settings refused: %s", message)
    raise InvalidStepParamsError(message)


def _check_pairs(pairs, what: str, example: str, columns_by_role: dict) -> None:
    if not pairs:
        _refuse(f"Add at least one pair of {what}, such as {example}.")
    for number, (left, right) in enumerate(pairs, start=1):
        if not left.strip() or not right.strip():
            _refuse(f"{what.capitalize()}, pair {number}: pick a column on both sides.")
        for role, column in (("left", left), ("right", right)):
            held = columns_by_role.get(role)
            if held is not None and column not in held:
                _refuse(
                    f"The {role.capitalize()} table has no column '{column}' "
                    f"({what}, pair {number})."
                )


def validate_reconcile(columns_by_role: dict, params: dict) -> None:
    """Checks the form before the step is saved; each message names the box to fix."""
    _check_pairs(
        read_pairs(params, "key_pairs"), "key columns", "Invoice No ↔ Inv Number", columns_by_role
    )
    _check_pairs(
        read_pairs(params, "amount_pairs"), "columns to reconcile", "IGST ↔ IGST", columns_by_role
    )
    if str(params.get("method") or METHOD_SUM) not in METHODS:
        _refuse(f"Pick a method: {' or '.join(METHODS)}.")
    if tolerance_of(params) < 0:
        _refuse("Tolerance can't be negative. Use 0 for an exact match.")


def required_reconcile(params: dict) -> dict[str, list[str]]:
    pairs = [*read_pairs(params, "key_pairs"), *read_pairs(params, "amount_pairs")]
    return {"left": [left for left, _ in pairs], "right": [right for _, right in pairs]}


# --------------------------------------------------------------------------------------
# Summary (read back off the result table)
# --------------------------------------------------------------------------------------


@dataclass
class PairSummary:
    """One reconciled pair's totals, as on the summary card and the Excel Summary sheet."""

    label: str
    left_column: str
    right_column: str
    method: str  # "Sum Value" / "Row Value"
    total_left: float
    total_right: float
    reconciled_left: float
    reconciled_right: float
    unreconciled_left: float
    unreconciled_right: float  # shown negative, as the original tool did
    tolerance: float
    matched_left_rows: int
    matched_right_rows: int
    left_rows: int
    right_rows: int

    @property
    def difference(self) -> float:
        return round(self.total_left - self.total_right, _DECIMALS)

    @property
    def card_lines(self) -> list[dict]:
        """The summary card's lines: text, amount, tooltip; `strong` = the Difference line,
        `plain` = no thousands commas or fixed decimals (the tolerance)."""
        return [
            {
                "text": f"Total as per Left ({self.left_column})",
                "amount": self.total_left,
                "tip": f"All of {self.left_column} in the Left table ({self.left_rows} rows)",
            },
            {
                "text": f"Total as per Right ({self.right_column})",
                "amount": self.total_right,
                "tip": f"All of {self.right_column} in the Right table ({self.right_rows} rows)",
            },
            {
                "text": "Difference (Left − Right)",
                "amount": self.difference,
                "strong": True,
                "tip": "Total Left minus Total Right. 0 means the two tables agree in total.",
            },
            {
                "text": "Reconciled − Left",
                "amount": self.reconciled_left,
                "tip": f"Left rows that found a match: {self.matched_left_rows} of {self.left_rows}",
            },
            {
                "text": "Reconciled − Right",
                "amount": self.reconciled_right,
                "tip": f"Right rows that found a match: {self.matched_right_rows} of {self.right_rows}",
            },
            {
                "text": "Unreconciled − Left",
                "amount": self.unreconciled_left,
                "tip": f"Left rows with no match: {self.left_rows - self.matched_left_rows}",
            },
            {
                "text": "Unreconciled − Right (shown negative)",
                "amount": self.unreconciled_right,
                "tip": f"Right rows with no match: {self.right_rows - self.matched_right_rows}. "
                "Shown negative, e.g. 50 not matched shows as -50.",
            },
            {
                "text": "Matching tolerance",
                "amount": self.tolerance,
                "plain": True,
                "tip": "Amounts this close count as matched, e.g. tolerance 1 lets 100 match 99.50",
            },
        ]


def summarise(result: pd.DataFrame, params: dict) -> list[PairSummary]:
    """Each pair's totals, from a Reconcile step's result table.

    Raises:
        InvalidStepParamsError: if the table no longer has the columns the step made (a
            later step removed them).
    """
    amount_pairs = read_pairs(params, "amount_pairs")
    method = METHOD_NAMES[method_of(params)]
    tolerance = tolerance_of(params)
    is_left = result[SIDE_COLUMN].eq(LEFT) if SIDE_COLUMN in result else None
    summaries = []
    for label, (left_column, right_column) in zip(
        pair_labels(amount_pairs), amount_pairs, strict=True
    ):
        left_name, right_name = f"{LEFT_PREFIX}{left_column}", f"{RIGHT_PREFIX}{right_column}"
        status = f"{label} Status"
        needed = [SIDE_COLUMN, left_name, right_name, status]
        missing = [column for column in needed if column not in result]
        if is_left is None or missing:
            logger.warning("Reconcile summary: result lacks %s", missing)
            raise InvalidStepParamsError(
                f"The reconciled table no longer has column(s) {', '.join(missing)}, so the "
                f"summary for {label} can't be worked out."
            )
        left_rows, right_rows = result[is_left], result[~is_left]
        left_values, right_values = amounts(left_rows[left_name]), amounts(right_rows[right_name])
        left_matched = left_rows[status].eq(MATCHED)
        right_matched = right_rows[status].eq(MATCHED)
        summaries.append(
            PairSummary(
                label=label,
                left_column=left_column,
                right_column=right_column,
                method=method,
                total_left=float(left_values.sum()),
                total_right=float(right_values.sum()),
                reconciled_left=float(left_values[left_matched].sum()),
                reconciled_right=float(right_values[right_matched].sum()),
                unreconciled_left=float(left_values[~left_matched].sum()),
                unreconciled_right=-float(right_values[~right_matched].sum()),
                tolerance=tolerance,
                matched_left_rows=int(left_matched.sum()),
                matched_right_rows=int(right_matched.sum()),
                left_rows=len(left_rows),
                right_rows=len(right_rows),
            )
        )
    return summaries
