"""Read an uploaded CSV / Excel / JSON file (bytes in memory) into a DataStore's DuckDB database.

Steps for every table (a CSV file, or one Excel sheet):
1. Copy the cells as plain text into a "raw" table, with the row number in the file.
2. Clean: trim spaces, empty cells become blank, blank rows are skipped.
3. Header = first non-blank row. Check the column names.
4. Work out each column's type (whole number, number, date, true/false or text).
5. Create the final typed table and drop the raw one.
Every refusal is an UploadRejected with a message that names the problem.
"""

import codecs
import csv
import functools
import io
import json
import logging
import math
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path

import duckdb
from python_calamine import CalamineWorkbook

from . import conf
from .store import ColumnProfile, Dataset, DataStore

logger = logging.getLogger(__name__)

CSV_TYPES = {".csv"}
EXCEL_TYPES = {".xlsx", ".xlsm"}
JSON_TYPES = {".json", ".jsonl"}
RAW_TABLE = "_raw_load"
EXCEL_BATCH_ROWS = 20_000
SAMPLE_ROWS = 200
TRIM_CHARS = " \t\r\n "  # spaces, tabs, line breaks and the no-break space Excel adds
TRUE_WORDS = "'true', 'yes'"
BOOLEAN_WORDS = "'true', 'yes', 'false', 'no'"
MIXED_SHARE = 0.5  # half the values fit a type but some don't → "mixed", flagged
# keep_text=True: each table also gets this column, the row's number in the file (header
# counted), so callers can point at a problem row. Excel: the real sheet row. JSON: record
# number + 1. CSV: blank lines are not counted (the CSV reader drops them).
FILE_ROW = "_file_row"

# Date formats tried for a column, best first. Each also accepts a time after the date, so a
# column mixing "03-04-2026" and "03-04-2026 10:30" is still one date column. Day-before-month
# wins a tie (03-04-2026 is 3 April); month-first only when the values prove it (04-25-2026).
DATE_FORMATS = [
    ("%Y-%m-%d", "yyyy-mm-dd"),
    ("%Y/%m/%d", "yyyy/mm/dd"),
    ("%d-%m-%Y", "dd-mm-yyyy"),
    ("%d/%m/%Y", "dd/mm/yyyy"),
    ("%d.%m.%Y", "dd.mm.yyyy"),
    ("%d-%m-%y", "dd-mm-yy"),
    ("%d/%m/%y", "dd/mm/yy"),
    ("%d-%b-%Y", "dd-mon-yyyy"),
    ("%d %b %Y", "dd mon yyyy"),
    ("%d-%b-%y", "dd-mon-yy"),
    ("%d %B %Y", "dd month yyyy"),
    ("%m-%d-%Y", "mm-dd-yyyy"),
    ("%m/%d/%Y", "mm/dd/yyyy"),
]
TIME_PARTS = ("", " %H:%M:%S", " %H:%M", "T%H:%M:%S")
# Cheap first test: only columns whose values look like this are tried against every format.
DATE_LIKE = r"\d{1,4}[-/. ][0-9A-Za-z]{1,9}[-/. ]\d{2,4}([ T]\d{1,2}:\d{2}(:\d{2})?)?"
# A number with thousand separators: Indian 1,00,000 or western 100,000.
COMMA_NUMBER = r"[+-]?(\d{1,3}(,\d{2})*,\d{3}|\d{1,3}(,\d{3})+)(\.\d+)?"


class UploadRejected(Exception):
    """The file can't be loaded. The message is shown to the user as it is."""


class NoDataRows(UploadRejected):
    """A header row but no data rows. In a workbook with other filled sheets, that sheet is
    skipped instead (see LoadedDatasets.skipped)."""


class LoadedDatasets(list):
    """load_file's result: a list of Dataset. `skipped` = one message per Excel sheet left out
    because it had headers but no data, e.g. 'Sheet “Notes”: The file has a header row …'."""

    def __init__(self, datasets=(), skipped: list[str] | None = None):
        super().__init__(datasets)
        self.skipped = skipped or []


# ---------- entry point ----------


def _log_refusals(load):
    """Log every UploadRejected (shown to the user) before it leaves load_file / preview_file."""

    @functools.wraps(load)
    def logged(workspace, file_name, *args, **kwargs):
        try:
            return load(workspace, file_name, *args, **kwargs)
        except UploadRejected as error:
            logger.info("Refused %s: %s", file_name, error)
            raise

    return logged


@_log_refusals
def load_file(
    workspace: DataStore,
    file_name: str,
    data: bytes | io.BytesIO,
    keep_text: bool = False,
    rows_at: str = "",
    header_row: int | dict[str, int] | None = None,
    skip_bottom: int | dict[str, int] | None = None,
) -> list[Dataset]:
    """Load one uploaded file; returns the new datasets (one per CSV, one per Excel sheet).
    `data` may be the upload's own in-memory buffer, so the file is never copied whole.
    rows_at: for a .json file, where the rows are, e.g. "data.orders" ("" = found automatically).

    keep_text=True skips type guessing: every column stays text exactly as in the file
    (trimmed, empty = blank), so a code like 1.10 stays "1.10", and each table gets a
    FILE_ROW column with the row's line in the file. For callers with their own column types.

    header_row / skip_bottom (CSV and Excel only), to skip title rows and summary rows:
      CSV:   header_row=4, skip_bottom=1                       (plain numbers)
      Excel: header_row={"Data": 4}, skip_bottom={"Data": 1}   (always per sheet)
    header_row = the header's row number, as preview_file shows it (None = the first non-blank
    row). skip_bottom = how many non-blank rows to drop at the end (e.g. a Total row)."""
    source, suffix = _checked_source(file_name, data)
    stem = Path(file_name).stem
    _check_row_options(suffix, header_row, skip_bottom)
    with workspace.lock:
        try:
            if suffix in CSV_TYPES:
                rows = RowOptions(header_row, skip_bottom or 0)
                return [_load_csv(workspace, stem, file_name, source, keep_text, rows)]
            if suffix in JSON_TYPES:
                from .json_loading import load_json  # it imports this module

                return load_json(
                    workspace,
                    stem,
                    file_name,
                    source.getvalue(),
                    lines=suffix == ".jsonl",
                    keep_text=keep_text,
                    rows_at=rows_at,
                )
            return _load_excel(
                workspace, stem, file_name, source, keep_text, header_row or {}, skip_bottom or {}
            )
        except duckdb.OutOfMemoryException as error:
            raise _out_of_memory(file_name, error) from error
        finally:
            workspace.connection.execute(f"DROP TABLE IF EXISTS {RAW_TABLE}")
            workspace.refresh_memory()


def load_rows(workspace: DataStore, name: str, label: str, headers: list[str], rows) -> Dataset:
    """Load rows read from a database (Python values: Decimal, date, int, str …) with the same
    cleaning and type guessing as a CSV, e.g. a sample of a table:
        headers, rows = reader.rows(table.select)
        dataset = load_rows(store, "orders", "erp › orders", headers, itertools.islice(rows, 1000))
    A table without rows is refused (UploadRejected), like a CSV with only a header."""
    if not headers:
        raise UploadRejected("It has no columns.")

    def numbered_rows():
        yield 1, list(headers)
        for row_no, row in enumerate(rows, start=2):
            yield row_no, [cell_text(value) for value in row]

    with workspace.lock:
        try:
            write_raw(workspace.connection, len(headers), numbered_rows())
            return _build_dataset(workspace, name, label, excel_first_column=None)
        except duckdb.OutOfMemoryException as error:
            raise _out_of_memory(label, error) from error
        finally:
            workspace.connection.execute(f"DROP TABLE IF EXISTS {RAW_TABLE}")
            workspace.refresh_memory()


def cell_text(value) -> str:
    """A database value as the text the type checks read, the same way as an Excel cell
    (a date-time keeps its wall-clock time; its zone is dropped)."""
    if isinstance(value, bytes | bytearray | memoryview):
        return f"(binary, {len(value):,} bytes)"
    if isinstance(value, dict | list):  # JSON / array columns
        return json.dumps(value, ensure_ascii=False, default=str)
    if isinstance(value, datetime | time):
        value = value.replace(tzinfo=None)
    return _excel_cell_text(value)


def _checked_source(file_name: str, data: bytes | io.BytesIO) -> tuple[io.BytesIO, str]:
    """The upload as a buffer, and its file type. Refuses wrong types, empty or too big files."""
    source = io.BytesIO(data) if isinstance(data, bytes | bytearray) else data
    suffix = Path(file_name).suffix.lower()
    if suffix == ".xls":
        raise UploadRejected(
            "Old Excel format (.xls) is not supported. Open it in Excel and "
            "“Save As” .xlsx, then upload again."
        )
    if suffix not in CSV_TYPES | EXCEL_TYPES | JSON_TYPES:
        raise UploadRejected("Only CSV, XLSX, XLSM, JSON and JSONL files can be uploaded.")
    max_mb = conf.get("MAX_FILE_MB")
    size = source.getbuffer().nbytes
    if size > max_mb * 1024 * 1024:
        raise UploadRejected(f"The file is larger than the {max_mb} MB limit.")
    if size == 0:
        raise UploadRejected("The file is empty.")
    source.seek(0)
    return source, suffix


def _out_of_memory(file_name: str, error: Exception) -> UploadRejected:
    logger.warning("Out of memory loading %s: %s", file_name, error)
    return UploadRejected(
        "This file is too large for the memory allowed per user. "
        "Try a smaller file, fewer rows or fewer columns, or remove other datasets first."
    )


# ---------- preview: the first and last rows, to pick the header and bottom rows ----------

PREVIEW_TOP = 20
PREVIEW_BOTTOM = 5


@dataclass
class SheetPreview:
    """The first and last non-blank rows of one table, each as (row number, [cell text, …])."""

    name: str  # the sheet name, or the file name for a CSV
    top_rows: list[tuple[int, list[str]]]
    bottom_rows: list[tuple[int, list[str]]]  # only rows after top_rows (none if all fit)
    row_count: int  # non-blank rows in the table
    suggested_header: int | None  # the row that looks like the column names


@_log_refusals
def preview_file(
    workspace: DataStore,
    file_name: str,
    data: bytes | io.BytesIO,
    top: int = PREVIEW_TOP,
    bottom: int = PREVIEW_BOTTOM,
) -> list[SheetPreview]:
    """The first `top` and last `bottom` rows of a CSV, or of each non-empty Excel sheet, with
    the row numbers load_file's header_row / skip_bottom use. Nothing is kept in the store."""
    source, suffix = _checked_source(file_name, data)
    if suffix not in CSV_TYPES | EXCEL_TYPES:
        raise UploadRejected("A preview of rows is only for CSV and Excel files.")
    with workspace.lock:
        try:
            if suffix in CSV_TYPES:
                _csv_to_raw(workspace, file_name, source)
                return [_preview_raw(workspace.connection, file_name, top, bottom)]
            _, sheets = _open_excel(file_name, source)
            previews = []
            for sheet in sheets:
                _excel_sheet_to_raw(workspace, sheet, f"{file_name} › {sheet.name}")
                previews.append(_preview_raw(workspace.connection, sheet.name, top, bottom))
                workspace.connection.execute(f"DROP TABLE IF EXISTS {RAW_TABLE}")
            return previews
        except duckdb.OutOfMemoryException as error:
            raise _out_of_memory(file_name, error) from error
        finally:
            workspace.connection.execute(f"DROP TABLE IF EXISTS {RAW_TABLE}")
            workspace.refresh_memory()


def _preview_raw(connection, name: str, top: int, bottom: int) -> SheetPreview:
    raw_columns = [column for column in connection.table(RAW_TABLE).columns if column != "row_no"]
    cells = ", ".join(_clean(column) for column in raw_columns)
    not_blank_row = f"coalesce({cells}) IS NOT NULL"
    row_count = connection.execute(
        f"SELECT count(*) FROM {RAW_TABLE} WHERE {not_blank_row}"
    ).fetchall()[0][0]
    top_rows = connection.execute(
        f"SELECT row_no, {cells} FROM {RAW_TABLE} WHERE {not_blank_row} "
        f"ORDER BY row_no LIMIT {int(top)}"
    ).fetchall()
    last_top = top_rows[-1][0] if top_rows else 0
    bottom_rows = connection.execute(
        f"SELECT * FROM (SELECT row_no, {cells} FROM {RAW_TABLE} "
        f"WHERE {not_blank_row} AND row_no > {last_top} ORDER BY row_no DESC LIMIT {int(bottom)}) "
        "ORDER BY row_no"
    ).fetchall()
    shown = [(row[0], [cell or "" for cell in row[1:]]) for row in top_rows + bottom_rows]
    # drop columns that are empty in every shown row, at the right
    width = max(
        (index + 1 for _, row in shown for index, cell in enumerate(row) if cell), default=0
    )
    shown = [(row_no, cells[:width]) for row_no, cells in shown]
    return SheetPreview(
        name=name,
        top_rows=shown[: len(top_rows)],
        bottom_rows=shown[len(top_rows) :],
        row_count=row_count,
        suggested_header=suggest_header(shown[: len(top_rows)]),
    )


def _looks_like_a_value(text: str) -> bool:
    """A number or a date, which a column name rarely is."""
    if re.fullmatch(DATE_LIKE, text):
        return True
    try:
        return math.isfinite(float(text.replace(",", "")))
    except ValueError:
        return False


def suggest_header(rows: list[tuple[int, list[str]]]) -> int | None:
    """The first row where most columns are filled and most filled cells are text, not numbers
    or dates. A title row (one cell) or a row like 2026, 2027, 2028 is passed over.
    Falls back to the first row (today's rule) when no row fits."""
    if not rows:
        return None
    widest = max(sum(1 for cell in cells if cell) for _, cells in rows)
    for row_no, cells in rows:
        filled = [cell for cell in cells if cell]
        names = [cell for cell in filled if not _looks_like_a_value(cell)]
        if len(filled) * 2 > widest and len(names) * 2 > len(filled):
            return row_no
    return rows[0][0]


@dataclass
class RowOptions:
    """Which rows of one table (a CSV, or one Excel sheet) are the header and the data."""

    header_row: int | None = None  # None = the first non-blank row
    skip_bottom: int = 0  # non-blank rows to drop at the end


def _check_row_options(suffix: str, header_row, skip_bottom) -> None:
    """CSV takes plain numbers, Excel takes {sheet name: number}; JSON takes neither."""
    if suffix in JSON_TYPES:
        if header_row or skip_bottom:  # 0 / {} (e.g. saved "nothing to skip") are fine
            raise UploadRejected(
                "Header row and bottom rows can only be set for CSV and Excel files."
            )
        return
    for option, value, lowest in (("header_row", header_row, 1), ("skip_bottom", skip_bottom, 0)):
        if value is None:
            continue
        if suffix in EXCEL_TYPES and not isinstance(value, dict):
            raise UploadRejected(
                f'This is an Excel file — say which sheet for {option}, e.g. {{"Data": 4}}.'
            )
        if suffix in CSV_TYPES and isinstance(value, dict):
            raise UploadRejected(f"This is a CSV file — give {option} as a plain number, e.g. 4.")
        numbers = value.values() if isinstance(value, dict) else [value]
        for number in numbers:
            if isinstance(number, bool) or not isinstance(number, int) or number < lowest:
                kind = "a row number (1 or more)" if lowest else "a number (0 or more)"
                raise UploadRejected(f"{option} must be {kind}, not “{number}”.")


def _rows_for_sheet(sheet_name: str, header_rows: dict, skip_rows: dict) -> RowOptions:
    """This sheet's options. Sheet names match like in Excel: capitals don't matter."""

    def pick(options: dict):
        wanted = sheet_name.casefold()
        return next((value for name, value in options.items() if name.casefold() == wanted), None)

    return RowOptions(pick(header_rows), pick(skip_rows) or 0)


def _check_sheet_names(sheet_names: list[str], *options: dict) -> None:
    known = {name.casefold() for name in sheet_names}
    for option in options:
        for name in option:
            if name.casefold() not in known:
                raise UploadRejected(
                    f"There is no sheet “{name}”. Sheets in this file: {', '.join(sheet_names)}."
                )


# ---------- reading into the raw table ----------


def _is_utf8(view: memoryview) -> bool:
    """Check the encoding in 1 MB steps, without making a text copy of the whole file."""
    decoder = codecs.getincrementaldecoder("utf-8")()
    step = 1024 * 1024
    try:
        for start in range(0, len(view), step):
            decoder.decode(view[start : start + step])
        decoder.decode(b"", final=True)
    except UnicodeDecodeError:
        return False
    return True


def _load_csv(
    workspace: DataStore,
    stem: str,
    file_name: str,
    source: io.BytesIO,
    keep_text: bool = False,
    rows: RowOptions | None = None,
) -> Dataset:
    _csv_to_raw(workspace, file_name, source)
    return _build_dataset(
        workspace, stem, file_name, excel_first_column=None, keep_text=keep_text, rows=rows
    )


def _csv_to_raw(workspace: DataStore, file_name: str, source: io.BytesIO) -> None:
    """Copy the CSV's cells as text into the raw table, each row with its number."""
    with source.getbuffer() as view:
        looks_binary = b"\x00" in bytes(view[:8192])
        is_utf8 = not looks_binary and _is_utf8(view)
    if looks_binary:
        raise UploadRejected(
            "This file is not a readable text CSV (it looks like a binary file). "
            "If it is an Excel file, keep its .xlsx name."
        )
    if is_utf8:  # DuckDB reads UTF-8 (with or without a BOM) straight from the buffer
        source.seek(0)
        csv_input = source
    else:  # older Windows / Excel exports
        csv_input = io.BytesIO(source.getvalue().decode("cp1252", errors="replace").encode())
    connection = workspace.connection
    try:
        # parallel=False: the parallel reader refuses a line break inside a quoted cell
        # (e.g. a two-line address) when null_padding is on.
        relation = connection.read_csv(
            csv_input, header=False, all_varchar=True, null_padding=True, parallel=False
        )
        relation.query(
            "csv_input", "SELECT row_number() OVER () AS row_no, * FROM csv_input"
        ).create(RAW_TABLE)
    except duckdb.OutOfMemoryException:
        raise
    except duckdb.Error as error:
        logger.warning("Unreadable CSV %s: %s", file_name, error)
        raise UploadRejected(
            "The file could not be read as CSV. It may be damaged or not a CSV file."
        ) from error


def _open_excel(file_name: str, source: io.BytesIO):
    """The workbook and its non-empty sheets."""
    try:
        workbook = CalamineWorkbook.from_filelike(source)
    except Exception as error:  # calamine raises its own, undocumented error types
        logger.warning("Unreadable Excel %s: %s", file_name, error)
        raise UploadRejected(
            "The Excel file could not be opened. It may be damaged or password-protected."
        ) from error

    sheets = []
    for sheet_name in workbook.sheet_names:
        sheet = workbook.get_sheet_by_name(sheet_name)
        if sheet.height and sheet.width:  # empty sheets are skipped
            sheets.append(sheet)
    if not sheets:
        raise UploadRejected("Every sheet in this workbook is empty.")
    return workbook, sheets


def _load_excel(
    workspace: DataStore,
    stem: str,
    file_name: str,
    source: io.BytesIO,
    keep_text: bool = False,
    header_rows: dict | None = None,
    skip_rows: dict | None = None,
) -> list[Dataset]:
    header_rows, skip_rows = header_rows or {}, skip_rows or {}
    workbook, sheets = _open_excel(file_name, source)
    _check_sheet_names(list(workbook.sheet_names), header_rows, skip_rows)

    datasets = LoadedDatasets()
    try:
        for sheet in sheets:
            label = f"{file_name} › {sheet.name}"
            name = stem if len(sheets) == 1 else f"{stem} – {sheet.name}"
            rows = _rows_for_sheet(sheet.name, header_rows, skip_rows)
            _excel_sheet_to_raw(workspace, sheet, label, rows)
            try:
                datasets.append(
                    _build_dataset(
                        workspace,
                        name,
                        label,
                        excel_first_column=sheet.start[1],
                        keep_text=keep_text,
                        rows=rows,
                    )
                )
            except NoDataRows as error:
                # Headers only: skip this sheet and tell the user, unless it's the only one
                message = f"Sheet “{sheet.name}”: {error}"
                if len(sheets) == 1:
                    raise NoDataRows(message) from error
                logger.info("Skipped %s: %s", label, error)
                datasets.skipped.append(message)
            except UploadRejected as error:
                raise UploadRejected(f"Sheet “{sheet.name}”: {error}") from error
            workspace.connection.execute(f"DROP TABLE IF EXISTS {RAW_TABLE}")
        if not datasets:
            raise NoDataRows(
                "No sheet in this workbook has data rows below its header. "
                + " ".join(datasets.skipped)
            )
    except BaseException:
        for dataset in datasets:  # all sheets or nothing, so a re-upload doesn't duplicate
            workspace.remove_dataset(dataset.dataset_id)
        raise
    return datasets


def _excel_sheet_to_raw(
    workspace: DataStore, sheet, label: str, rows: RowOptions | None = None
) -> None:
    max_rows = conf.get("MAX_ROWS")
    rows = rows or RowOptions()
    # Rows that are read but are not data: the header, any title rows above it (at most
    # header_row - 1 of them) and the skipped bottom rows. The exact count is checked later.
    extra_rows = (rows.header_row or 1) + rows.skip_bottom

    def numbered_rows():
        filled_rows = 0
        for index, row in enumerate(sheet.iter_rows()):
            cells = [_excel_cell_text(value) for value in row]
            if any(cells):
                filled_rows += 1
                if filled_rows > max_rows + extra_rows:
                    raise UploadRejected(_too_many_rows_message(max_rows))
                yield index + 1, cells
        logger.info("Read %s rows from %s", filled_rows, label)

    write_raw(workspace.connection, sheet.width, numbered_rows())


def write_raw(connection, width: int, numbered_rows) -> None:
    """Stream (row number, [cell text, …]) rows into the raw table in batches (as CSV text,
    all in memory). Used for Excel sheets and JSON."""
    names = [f"column{index}" for index in range(width)]
    columns_sql = ", ".join(f"{name} VARCHAR" for name in names)
    connection.execute(f"CREATE TABLE {RAW_TABLE} (row_no BIGINT, {columns_sql})")
    column_types = {"row_no": "BIGINT", **{name: "VARCHAR" for name in names}}

    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    pending = 0

    def flush():
        nonlocal buffer, writer, pending
        if not pending:
            return
        payload = io.BytesIO(buffer.getvalue().encode("utf-8"))
        batch = connection.read_csv(
            payload,
            header=False,
            columns=column_types,
            auto_detect=False,
            delimiter=",",
            quotechar='"',
            escapechar='"',
        )
        batch.insert_into(RAW_TABLE)
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        pending = 0

    for row_no, cells in numbered_rows:
        writer.writerow([row_no, *cells])
        pending += 1
        if pending >= EXCEL_BATCH_ROWS:
            flush()
    flush()


def _excel_cell_text(value) -> str:
    """Excel cell → text. Real dates become yyyy-mm-dd so they are never ambiguous."""
    if value is None or value == "":
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() and abs(value) < 1e15 else repr(value)
    if isinstance(value, datetime):
        if value.time() == time(0, 0):
            return value.strftime("%Y-%m-%d")
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, timedelta | time):
        return str(value)
    return str(value)


# ---------- from raw text to a typed table ----------


def _clean(column: str) -> str:
    """SQL for a trimmed cell, with empty text turned into blank (NULL)."""
    return f"nullif(trim({column}, '{TRIM_CHARS}'), '')"


def quote_name(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _column_label(position: int, excel_first_column: int | None) -> str:
    """Human name of a column position, e.g. "column 5" or "column E" in Excel."""
    if excel_first_column is None:
        return f"column {position + 1}"
    number, letters = excel_first_column + position + 1, ""
    while number:
        number, remainder = divmod(number - 1, 26)
        letters = chr(65 + remainder) + letters
    return f"column {letters}"


def _too_many_rows_message(max_rows: int) -> str:
    return f"The file has more than {max_rows:,} data rows (the limit). Split it and try again."


def _build_dataset(
    workspace: DataStore,
    name: str,
    source_label: str,
    excel_first_column: int | None,
    keep_text: bool = False,
    rows: RowOptions | None = None,
) -> Dataset:
    rows = rows or RowOptions()
    connection = workspace.connection
    raw_columns = [column for column in connection.table(RAW_TABLE).columns if column != "row_no"]
    header_cells = [_clean(column) for column in raw_columns]
    not_blank_row = f"coalesce({', '.join(header_cells)}) IS NOT NULL"
    # Data cells: also BLANK_WORDS → blank, unless the caller wants the text as typed.
    cleaned = header_cells if keep_text else [_blanked(cell) for cell in header_cells]

    header_row_no, header_names = _find_header(connection, header_cells, not_blank_row, rows)
    # a row of only BLANK_WORDS (e.g. "N/A, -") is a blank row too
    data_rows = f"row_no > {header_row_no} AND coalesce({', '.join(cleaned)}) IS NOT NULL"
    if rows.skip_bottom:
        data_rows = _without_bottom_rows(connection, data_rows, rows.skip_bottom)

    row_count = connection.execute(
        f"SELECT count(*) FROM {RAW_TABLE} WHERE {data_rows}"
    ).fetchall()[0][0]
    if row_count == 0:
        raise NoDataRows("The file has a header row but no data rows below it.")
    max_rows = conf.get("MAX_ROWS")
    if row_count > max_rows:
        raise UploadRejected(_too_many_rows_message(max_rows))

    stats = _column_stats(connection, cleaned, data_rows)
    kept = _check_header(header_names, stats, header_row_no, excel_first_column)
    if not keep_text:
        _add_date_stats(connection, cleaned, stats, data_rows)

    profiles, select_parts = [], []
    for position in kept:
        column_name = header_names[position]
        if keep_text:
            profile = ColumnProfile(
                name=column_name, kind="text", blanks=row_count - stats[position]["filled"]
            )
            cast_sql = cleaned[position]
        else:
            profile, cast_sql = _decide_type(
                connection, column_name, cleaned[position], stats[position], row_count, data_rows
            )
        profiles.append(profile)
        select_parts.append(f"{cast_sql} AS {quote_name(column_name)}")
    if keep_text:
        if any(name.casefold() == FILE_ROW for name in header_names if name):
            raise UploadRejected(
                f"The column name “{FILE_ROW}” is reserved. Rename that column and upload again."
            )
        select_parts.append(f"row_no AS {FILE_ROW}")

    dataset_id = workspace.new_dataset_id()
    table_name = f"ds_{dataset_id}"
    connection.execute(
        f"CREATE TABLE {table_name} AS SELECT {', '.join(select_parts)} "
        f"FROM {RAW_TABLE} WHERE {data_rows} ORDER BY row_no"
    )
    try:
        connection.execute(f"DROP TABLE {RAW_TABLE}")
        fill_samples(connection, table_name, profiles)
    except BaseException:
        connection.execute(f"DROP TABLE IF EXISTS {table_name}")  # don't leave it in memory
        raise

    dataset = Dataset(
        dataset_id=dataset_id,
        name=workspace.unique_name(name),
        table_name=table_name,
        source_file=source_label,
        row_count=row_count,
        columns=profiles,
    )
    workspace.datasets[dataset_id] = dataset
    logger.info("Loaded %s: %s rows × %s columns", source_label, row_count, len(profiles))
    return dataset


def _find_header(connection, header_cells: list[str], not_blank_row: str, rows: RowOptions):
    """(row number, column names) of the header: the chosen row, or the first non-blank one."""
    cells = ", ".join(header_cells)
    # fetchall, not fetchone: DuckDB 2 blocks the connection on an unread result
    last_row = connection.execute(
        f"SELECT max(row_no) FROM {RAW_TABLE} WHERE {not_blank_row}"
    ).fetchall()[0][0]
    if last_row is None:
        raise UploadRejected("The file is empty.")
    wanted = rows.header_row
    if wanted is None:
        found = connection.execute(
            f"SELECT row_no, {cells} FROM {RAW_TABLE} WHERE {not_blank_row} ORDER BY row_no LIMIT 1"
        ).fetchall()
    else:
        if wanted > last_row:
            raise UploadRejected(
                f"Header row {wanted} is past the end of the file (its last row is {last_row})."
            )
        found = connection.execute(
            f"SELECT row_no, {cells} FROM {RAW_TABLE} WHERE row_no = {int(wanted)} "
            f"AND {not_blank_row}"
        ).fetchall()
        if not found:
            raise UploadRejected(
                f"Header row {wanted} is blank. Pick the row that has the column names."
            )
    return found[0][0], list(found[0][1:])


def _without_bottom_rows(connection, data_rows: str, skip_bottom: int) -> str:
    """data_rows, minus the last `skip_bottom` of them (e.g. a Total row)."""
    last_kept = connection.execute(
        f"SELECT row_no FROM {RAW_TABLE} WHERE {data_rows} "
        f"ORDER BY row_no DESC LIMIT 1 OFFSET {int(skip_bottom)}"
    ).fetchall()
    if not last_kept:
        raise UploadRejected(
            f"Skipping {skip_bottom} row(s) from the bottom leaves no data rows. Skip fewer rows."
        )
    return f"{data_rows} AND row_no <= {last_kept[0][0]}"


def blank_words() -> list[str]:
    """The BLANK_WORDS setting, trimmed and in small letters (e.g. ["na", "n/a", "-"])."""
    words = conf.get("BLANK_WORDS") or []
    if isinstance(words, str):  # "NA" written instead of ["NA"]
        words = [words]
    return [word.strip().lower() for word in words if word.strip()]


def _blanked(cell: str) -> str:
    """SQL for a cleaned cell, with any of the BLANK_WORDS turned into blank."""
    words = blank_words()
    if not words:
        return cell
    listed = ", ".join("'" + word.replace("'", "''") + "'" for word in words)
    return f"CASE WHEN lower({cell}) IN ({listed}) THEN NULL ELSE {cell} END"


def number_test(value: str) -> str:
    """SQL test: the cell is a number (thousand separators allowed, like 1,00,000)."""
    return (
        f"(isfinite(try_cast(replace({value}, ',', '') AS DOUBLE)) AND "
        f"(NOT contains({value}, ',') OR regexp_full_match({value}, '{COMMA_NUMBER}')))"
    )


def _column_stats(connection, cleaned: list[str], data_rows: str) -> list[dict]:
    """One pass over the data: per column, counts of filled / number-like / date-like values."""
    parts = []
    for index, value in enumerate(cleaned):
        number = number_test(value)
        parts += [
            f"count({value}) AS filled_{index}",
            f"count(*) FILTER (WHERE {number}) AS number_{index}",
            (
                f"count(*) FILTER (WHERE {number} AND NOT regexp_matches({value}, '[.eE]') AND "
                f"try_cast(replace({value}, ',', '') AS BIGINT) IS NOT NULL) AS integer_{index}"
            ),
            f"count(*) FILTER (WHERE regexp_matches({value}, '^[+-]?0[0-9]')) AS zero_{index}",
            f"count(*) FILTER (WHERE lower({value}) IN ({BOOLEAN_WORDS})) AS boolean_{index}",
            f"count(*) FILTER (WHERE regexp_full_match({value}, '{DATE_LIKE}')) AS datelike_{index}",
        ]
    row = connection.execute(
        f"SELECT {', '.join(parts)} FROM {RAW_TABLE} WHERE {data_rows}"
    ).fetchall()[0]
    keys = ("filled", "number", "integer", "zero", "boolean", "datelike")
    return [
        {key: row[index * len(keys) + offset] for offset, key in enumerate(keys)}
        for index in range(len(cleaned))
    ]


def _check_header(
    header_names: list, stats: list[dict], header_row_no: int, excel_first_column: int | None
) -> list[int]:
    """Positions of the columns to keep. Refuses unnamed or repeated column names."""
    kept, seen = [], {}
    for position, column_name in enumerate(header_names):
        if column_name is None:
            if stats[position]["filled"]:
                label = _column_label(position, excel_first_column)
                raise UploadRejected(
                    f"{label.capitalize()} has data but no name in the header row "
                    f"(row {header_row_no}). Add a column name and upload again."
                )
            continue  # an empty, unnamed column is just padding: ignore it
        key = column_name.casefold()
        if key in seen:
            first = _column_label(seen[key], excel_first_column)
            second = _column_label(position, excel_first_column)
            raise UploadRejected(
                f"The column name “{column_name}” is used twice ({first} and {second}). "
                "Rename one of them and upload again."
            )
        seen[key] = position
        kept.append(position)
    max_columns = conf.get("MAX_COLUMNS")
    if len(kept) > max_columns:
        raise UploadRejected(
            f"The file has {len(kept)} columns; the limit is {max_columns}. "
            "Remove some columns and try again."
        )
    return kept


def _parse_date(value: str, date_format: str) -> str:
    """SQL reading a cell with one date format, with or without a time after it."""
    formats = ", ".join(f"'{date_format}{time_part}'" for time_part in TIME_PARTS)
    return f"try_strptime({value}, [{formats}])"


def _date_fits(value: str, date_format: str) -> str:
    """SQL test: the cell is a real date in this format (a year like 0026 is not)."""
    return f"coalesce(year({_parse_date(value, date_format)}) BETWEEN 1900 AND 2200, false)"


def _add_date_stats(connection, cleaned: list[str], stats: list[dict], data_rows: str) -> None:
    """For columns that look like dates, find the format that reads the most values, and
    whether any value has a time of day. One query for all such columns."""
    candidates = [
        index
        for index, column_stats in enumerate(stats)
        if column_stats["filled"]
        and column_stats["datelike"] >= column_stats["filled"] * MIXED_SHARE
    ]
    if not candidates:
        return
    parts = []
    for index in candidates:
        for date_format, _ in DATE_FORMATS:
            parsed, fits = (
                _parse_date(cleaned[index], date_format),
                _date_fits(cleaned[index], date_format),
            )
            parts += [
                f"count(*) FILTER (WHERE {fits})",
                f"count(*) FILTER (WHERE {fits} AND CAST({parsed} AS TIME) <> TIME '00:00')",
            ]
    row = connection.execute(
        f"SELECT {', '.join(parts)} FROM {RAW_TABLE} WHERE {data_rows}"
    ).fetchall()[0]
    per_column = len(DATE_FORMATS) * 2
    for order, index in enumerate(candidates):
        counts = row[order * per_column : (order + 1) * per_column]
        # Most values read wins; on a tie the earlier (day-first) format wins.
        best = max(range(len(DATE_FORMATS)), key=lambda number: (counts[number * 2], -number))
        date_format, label = DATE_FORMATS[best]
        stats[index]["date"] = {
            "format": date_format,
            "label": label,
            "fit": counts[best * 2],
            "has_time": counts[best * 2 + 1] > 0,
        }


def _decide_type(
    connection, column_name: str, value: str, stats: dict, row_count: int, data_rows: str
):
    """The column's profile and the SQL that turns its text into the right type."""
    filled = stats["filled"]
    profile = ColumnProfile(name=column_name, kind="text", blanks=row_count - filled)
    if filled == 0:
        return profile, value

    plain_number = f"CAST(replace({value}, ',', '') AS"
    if stats["boolean"] == filled:
        profile.kind = "boolean"
        return (
            profile,
            f"CASE WHEN {value} IS NULL THEN NULL ELSE lower({value}) IN ({TRUE_WORDS}) END",
        )
    if stats["number"] == filled:
        if stats["zero"]:
            profile.note = (
                "Kept as text: some values start with 0 (like codes), which a number would lose."
            )
            return profile, value
        if stats["integer"] == filled:
            profile.kind = "integer"
            return profile, f"{plain_number} BIGINT)"
        profile.kind = "number"
        return profile, f"{plain_number} DOUBLE)"

    date = stats.get("date")
    date_fit, date_format = (date["fit"], date["format"]) if date else (0, None)
    if date and date_fit == filled:
        profile.date_format = date["label"]
        parsed = _parse_date(value, date_format)
        if date["has_time"]:
            profile.kind = "datetime"
            return profile, parsed
        profile.kind = "date"
        return profile, f"CAST({parsed} AS DATE)"

    # Not every value fits one type. If most do, flag the column so the user can fix the file.
    fits = {
        "number": (stats["number"], "number"),
        "date": (date_fit, "date"),
        "boolean": (stats["boolean"], "true / false value"),
    }
    best_kind = max(fits, key=lambda kind: fits[kind][0])
    best_count, best_label = fits[best_kind]
    if best_count >= filled * MIXED_SHARE:
        profile.mixed = True
        profile.mixed_kind = best_kind  # what convert_column can turn it into
        if best_kind == "date":
            profile.date_format = date["label"]
        profile.mixed_examples = _misfit_examples(
            connection, value, best_kind, date_format, data_rows
        )
        profile.note = (
            f"Mostly {best_label}s, but {filled - best_count:,} value(s) are not, "
            "so the column is kept as text."
        )
    return profile, value


def _misfit_examples(connection, value, kind, date_format, data_rows) -> list[str]:
    """Up to 3 values that don't fit the column's main type, with their row in the file."""
    if kind == "number":
        fits = number_test(value)
    elif kind == "date":
        fits = _date_fits(value, date_format)
    else:
        fits = f"lower({value}) IN ({BOOLEAN_WORDS})"
    rows = connection.execute(
        f"SELECT {value}, row_no FROM {RAW_TABLE} WHERE {data_rows} AND {value} IS NOT NULL "
        f"AND NOT coalesce({fits}, false) ORDER BY row_no LIMIT 3"
    ).fetchall()
    return [f"“{text}” (row {row_no})" for text, row_no in rows]


def fill_samples(connection, table_name: str, profiles: list[ColumnProfile]) -> None:
    """Up to 3 different example values per column, from the first rows."""
    rows = connection.execute(f"SELECT * FROM {table_name} LIMIT {SAMPLE_ROWS}").fetchall()
    for position, profile in enumerate(profiles):
        samples: list[str] = []
        for row in rows:
            text = display_value(row[position])
            if text and text not in samples:
                samples.append(text)
                if len(samples) == 3:
                    break
        profile.samples = samples


def display_value(value) -> str:
    """A cell as the user should read it (dates as dd-mm-yyyy)."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, datetime):
        return value.strftime("%d-%m-%Y %H:%M")
    if isinstance(value, date):
        return value.strftime("%d-%m-%Y")
    if isinstance(value, float):
        return f"{value:.10g}"
    return str(value)
