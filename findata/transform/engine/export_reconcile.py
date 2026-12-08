"""The "Download reconciliation" workbook: per pair a Summary sheet, then Rec-L, Rec-R,
Unrec-L and Unrec-R, laid out like the user's old reconciliation tool.

Summary sheet:   A1 "IGST-IGST Reconciliation Summary"   C1 "Reconciliation Method"  D1 "Sum Value"
                 A3 Description | B3 Amount, then one line per total (no method row at the bottom).
Side sheets:     that side's rows only, with the table's own column names (no "L: " / "R: ").
"""

import io
import logging

import pandas as pd

from findata.transform.engine.cleaner.exceptions import ExportError
from findata.transform.engine.cleaner.export import check_limits, write_sheet
from findata.transform.engine.cleaner.naming import MAX_SHEET_NAME_LENGTH, sanitize_sheet_names
from findata.transform.engine.dates import EXCEL_WRITER_DATE_FORMATS
from findata.transform.engine.exceptions import TransformExportError
from findata.transform.engine.ops_reconcile import (
    KEY_COLUMN,
    LEFT,
    LEFT_PREFIX,
    MATCHED,
    RIGHT,
    RIGHT_PREFIX,
    ROW_COLUMN,
    SIDE_COLUMN,
    PairSummary,
    summarise,
)

logger = logging.getLogger(__name__)

# (sheet suffix, side, matched?)
SIDE_SHEETS = (
    ("Rec-L", LEFT, True),
    ("Rec-R", RIGHT, True),
    ("Unrec-L", LEFT, False),
    ("Unrec-R", RIGHT, False),
)
_PAIR_SUFFIXES = (" Status", " Difference", " Matched row")
_MONEY = "#,##0.00"


def summary_lines(summary: PairSummary) -> list[tuple[str, float]]:
    """The Summary sheet's Description / Amount lines, in order."""
    label = summary.label
    return [
        (f"Total {label} as per Left ({summary.left_column})", summary.total_left),
        (f"Total {label} as per Right ({summary.right_column})", summary.total_right),
        ("Difference (Left - Right)", summary.difference),
        (f"Reconciled {label} - Left", summary.reconciled_left),
        (f"Reconciled {label} - Right", summary.reconciled_right),
        (f"Unreconciled {label} - Left", summary.unreconciled_left),
        (f"Unreconciled {label} - Right", summary.unreconciled_right),
        ("Matching tolerance", summary.tolerance),
    ]


def side_rows(result: pd.DataFrame, label: str, side: str, matched: bool) -> pd.DataFrame:
    """One side's rows for one pair (reconciled or not), under the table's own column names:
    Row no., Match key, that side's columns, then this pair's Status / Difference."""
    prefix = LEFT_PREFIX if side == LEFT else RIGHT_PREFIX
    is_matched = result[f"{label} Status"].eq(MATCHED)
    rows = result[result[SIDE_COLUMN].eq(side) & (is_matched if matched else ~is_matched)]
    own = [column for column in result.columns if str(column).startswith(prefix)]
    pair = [f"{label}{suffix}" for suffix in _PAIR_SUFFIXES if f"{label}{suffix}" in result]
    picked = [column for column in (ROW_COLUMN, KEY_COLUMN) if column in result] + own + pair
    out = rows[picked].reset_index(drop=True)
    added = {ROW_COLUMN, KEY_COLUMN, *pair}
    names = {}
    for column in own:  # "L: Row no." can't become a second "Row no.": it is "Row no. (Left)"
        name = str(column)[len(prefix) :]
        names[column] = f"{name} ({side})" if name in added else name
    return out.rename(columns=names)


def _sheet_name(label: str, suffix: str) -> str:
    """Cut the label, never the suffix: "A very long … label Unrec-L"."""
    room = MAX_SHEET_NAME_LENGTH - len(suffix) - 1
    return f"{label[:room].rstrip()} {suffix}"


def _write_summary(writer: pd.ExcelWriter, sheet_name: str, summary: PairSummary) -> None:
    book = writer.book
    sheet = book.add_worksheet(sheet_name)
    writer.sheets[sheet_name] = sheet
    title = book.add_format({"bold": True, "font_size": 14})
    bold = book.add_format({"bold": True})
    header = book.add_format({"bold": True, "bg_color": "#D9E1F2", "border": 1})
    money = book.add_format({"num_format": _MONEY})
    sheet.write(0, 0, f"{summary.label} Reconciliation Summary", title)
    sheet.write(0, 2, "Reconciliation Method", bold)
    sheet.write(0, 3, summary.method)
    sheet.write(2, 0, "Description", header)
    sheet.write(2, 1, "Amount", header)
    for offset, (description, amount) in enumerate(summary_lines(summary)):
        sheet.write(3 + offset, 0, description)
        sheet.write_number(3 + offset, 1, amount, money)
    sheet.set_column(0, 0, 45)
    sheet.set_column(1, 1, 20)
    sheet.set_column(2, 2, 22)
    sheet.set_column(3, 3, 14)


def build_reconcile_workbook(result: pd.DataFrame, params: dict) -> bytes:
    """Every pair's Summary + Rec-L, Rec-R, Unrec-L, Unrec-R sheets, as .xlsx bytes.

    Raises:
        InvalidStepParamsError: the table lost the columns the Reconcile step made.
        TransformExportError: a sheet is past Excel's limits, or the file can't be written.
    """
    summaries = summarise(result, params)
    plan: list[tuple[str, PairSummary | pd.DataFrame]] = []
    for summary in summaries:
        plan.append((_sheet_name(summary.label, "Summary"), summary))
        for suffix, side, matched in SIDE_SHEETS:
            plan.append(
                (
                    _sheet_name(summary.label, suffix),
                    side_rows(result, summary.label, side, matched),
                )
            )
    names = sanitize_sheet_names([name for name, _ in plan])
    buffer = io.BytesIO()
    try:
        for name, content in zip(names, (content for _, content in plan), strict=True):
            if isinstance(content, pd.DataFrame):
                check_limits(name, content)
        with pd.ExcelWriter(buffer, engine="xlsxwriter", **EXCEL_WRITER_DATE_FORMATS) as writer:
            for name, (_, content) in zip(names, plan, strict=True):
                if isinstance(content, PairSummary):
                    _write_summary(writer, name, content)
                else:
                    write_sheet(writer, name, content)
    except ExportError as error:
        logger.warning("Reconciliation workbook refused: %s", error)
        raise TransformExportError(str(error)) from error
    except (ValueError, OSError, KeyError) as error:
        logger.exception("Could not write the reconciliation workbook")
        raise TransformExportError(
            "The reconciliation file couldn't be created. Please try again."
        ) from error
    return buffer.getvalue()
