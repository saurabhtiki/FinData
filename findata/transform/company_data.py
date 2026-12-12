"""The "🏢 Company data" source: the host's own tables, read with no login.

A host turns it on with a module path, and "company" in SOURCES:

    TRANSFORM_DATA = {"COMPANY_DATA": "myapp.transform_hooks", "SOURCES": ("company", "file")}

The module gives two functions:

    datasets(request) -> [{"name": "Payments", "kind": "Transaction", "rows": 120}, …]
        Add "has_dates": True for a dataset with As-of dates (a periodic report): the page
        then asks which dates to bring (DATE_PICKS).
    read(request, name: str, max_rows: int) -> pandas DataFrame
        The rows, column names as the user knows them ("Invoice No"). Raises DatasetGone when
        there is no such dataset now, or UploadRejected with a message shown as it is.
        It is also called with dates="month_ends" (or another DATE_PICKS key but "all") when
        the user picked some dates only; "all" is never passed, so an older read() still works.
    query(request, select: str, max_rows: int) -> pandas DataFrame      (optional)
        The result of the user's own SELECT over the datasets by name, e.g.
        SELECT "Invoice No", Amount FROM Payments WHERE Amount > 1000. Same errors.
    column_descriptions(request, name: str) -> {"Invoice No": "Invoice number, one per bill"}
        (optional) What each column means, keyed as read() names them. They fill the empty
        boxes of the Column descriptions tab when the dataset is loaded.
    column_links(request, name: str) -> [{"column": "Customer", "parent": "Customers",
        "parent_column": "Code"}]      (optional) The dataset's columns that point to another
        dataset's rows. When both tables are loaded, the link is added on the Relationships tab.

Filters (Phase 30, optional): a dataset in datasets() may carry "columns":
[{"name": "Region", "kind": "text"}, …] (kind: text, number, date or yesno). The page then
offers "＋ Filter rows" for it, and read() is called with filters=[…] (only when there are
some, so an older read() still works) to keep only the matching rows, in the database:

    [{"column": "Region", "op": "in", "values": ["North", "West"]},
     {"column": "Amount", "op": "range", "values": ["1000", ""]}]       (see OPS)

The values are text as typed; the host reads them as the column's type and refuses, with a
message, a column that is gone or a value that isn't one ("Amount: “abc” is not a number.").
A date column also takes {"op": "last", "values": ["12", "months"]} and {"op": "this_fy"}:
date_span() turns them into dates again on every read, so they move on with today.
Two more optional hooks make the filter lines easier to fill in:

    filter_values(request, name, column, search) -> [{"value": "North", "rows": 12400}, …]
        The column's most common values (at most MAX_VALUES, "(empty)" for the blank rows),
        only those containing `search` when it is given: the "is one of" list to pick from.
    count(request, name, dates, filters) -> int
        The rows read() would bring: the "≈ 21,200 rows will load" under the filters.

A table read this way remembers {"type": "company", "dataset": "Payments"} (or "select": the
SQL; "dates": "month_ends" when not all dates; "filters": […] when filtered) for its recipe; a
replay reads it again, in whatever company is open then, with the same dates choice ("latest"
moves on by itself) and the same filters.
"""

import calendar
import logging
from datetime import date, timedelta
from importlib import import_module

from findata.core.loading import UploadRejected
from findata.periods import ALL_DATES, DATE_PICKS

from . import conf

logger = logging.getLogger(__name__)

SOURCE_TYPE = "company"
LABEL_PREFIX = "company:"
QUERY_TABLE = "query"  # the table a SELECT loads into, like the Database source's

# Filters ("＋ Filter rows"): condition → how it reads. All lines must match (AND).
IN, NOT_IN, RANGE, CONTAINS, EMPTY, NOT_EMPTY, LAST, THIS_FY = (
    "in",
    "not_in",
    "range",
    "contains",
    "empty",
    "not_empty",
    "last",
    "this_fy",
)
OPS = {
    IN: "is one of",
    NOT_IN: "is not one of",
    RANGE: "from – to",
    CONTAINS: "contains",
    EMPTY: "is empty",
    NOT_EMPTY: "is not empty",
    LAST: "in the last",
    THIS_FY: "this financial year",
}
OPS_BY_KIND = {  # the conditions a column of each kind offers
    "text": (IN, NOT_IN, CONTAINS, EMPTY, NOT_EMPTY),
    "number": (IN, NOT_IN, RANGE, EMPTY, NOT_EMPTY),
    "date": (RANGE, LAST, THIS_FY, EMPTY, NOT_EMPTY),
    "yesno": (IN, EMPTY, NOT_EMPTY),
}
MAX_FILTERS = 5
EMPTY_VALUE = "(empty)"  # in an "is one of" list: the rows with no value
UNITS = ("days", "months", "years")  # "in the last 12 months"
MAX_LAST = 999
FY_START_MONTH = 4  # the financial year runs April – March
MAX_VALUES = 200  # the "is one of" list shows the most common values only


class DatasetGone(UploadRejected):
    """The dataset a table (or a recipe) asks for isn't there (deleted or renamed)."""


def provider():
    """The host's module, or None when Company data is off on this site."""
    path = conf.get("COMPANY_DATA")
    if not path or SOURCE_TYPE not in conf.get("SOURCES"):
        return None
    return import_module(path)


def sources() -> tuple[str, ...]:
    """SOURCES as the page shows them: "company" only when the host gives the hook."""
    shown = tuple(conf.get("SOURCES"))
    return shown if provider() else tuple(source for source in shown if source != SOURCE_TYPE)


def can_query() -> bool:
    """The host can run the user's own SELECT (its module has query())."""
    return hasattr(provider(), "query")


def source_of(name: str, dates: str = ALL_DATES, filters: list | None = None) -> dict:
    """What a recipe keeps for a table read from the dataset `name` ("dates": which As-of
    dates, kept only when not all of them; "filters": only when there are some)."""
    source = {"type": SOURCE_TYPE, "dataset": name, "odd_values": {}}
    if dates != ALL_DATES:
        source["dates"] = dates
    if filters:
        source["filters"] = filters
    return source


def read_filters(post, name: str) -> list[dict]:
    """The filter lines typed under the dataset `name`, from the boxes
    filter:<name>:<n>:column / :op / :value (several; one per line too) / :picked (from the list, as stored) / :from / :to.
    A line with no column picked is left out. Raises UploadRejected with a plain message."""
    prefix = f"filter:{name}:"
    numbers = sorted(
        {
            field.removeprefix(prefix).partition(":")[0]
            for field in post
            if field.startswith(prefix)
        },
        key=lambda number: (len(number), number),
    )
    filters = []
    for number in numbers:
        line = f"{prefix}{number}:"
        column = post.get(f"{line}column", "").strip()
        if not column:
            continue
        op = post.get(f"{line}op", "").strip()
        if op not in OPS:
            logger.info("Company data filter refused: condition %r", op[:20])
            raise UploadRejected(f"“{name}”: pick a condition for the filter on {column}.")
        if op == RANGE:
            values = [post.get(f"{line}from", "").strip(), post.get(f"{line}to", "").strip()]
            if not any(values):
                logger.info("Company data filter refused: no From or To for %s", column[:40])
                raise UploadRejected(f"“{name}”: type a From or a To for {column}.")
        elif op in (EMPTY, NOT_EMPTY, THIS_FY):
            values = []
        elif op == LAST:
            values = [post.get(f"{line}number", "").strip(), post.get(f"{line}unit", "").strip()]
            _last_of(name, column, values)  # refuses a bad number or unit now
        else:
            typed = (
                value.strip()
                for field_value in post.getlist(f"{line}value")
                for value in field_value.splitlines()
            )
            # picked from the list: kept as stored, " North" or a value with a line break too
            picked = [value for value in post.getlist(f"{line}picked") if value.strip()]
            values = list(dict.fromkeys([*picked, *(value for value in typed if value)]))
            if not values:
                logger.info("Company data filter refused: no value for %s", column[:40])
                raise UploadRejected(f"“{name}”: type a value for {column} {OPS[op]}.")
            if op == CONTAINS:
                values = values[:1]
        filters.append({"column": column, "op": op, "values": values})
    if len(filters) > MAX_FILTERS:
        logger.info("Company data filter refused: %s lines for %s", len(filters), name)
        raise UploadRejected(f"“{name}”: at most {MAX_FILTERS} filters. Remove one.")
    return filters


def filter_words(item: dict) -> str:
    """One filter as it reads: "Region is one of North, West", "Amount from 1000",
    "Date from 01-04-2026 to 31-03-2027", "Customer contains “Tata”", "Note is empty"."""
    column, op, values = item.get("column", ""), item.get("op", ""), item.get("values") or []
    if op == RANGE:
        low, high = ([*values, "", ""])[:2]
        parts = ([f"from {low}"] if low else []) + ([f"to {high}"] if high else [])
        return f"{column} {' '.join(parts)}"
    if op == CONTAINS:
        return f"{column} contains “{values[0] if values else ''}”"
    if op == LAST:
        return f"{column} in the last {' '.join(str(value) for value in values)}"
    if op in (EMPTY, NOT_EMPTY, THIS_FY):
        return f"{column} {OPS[op]}"
    return f"{column} {OPS.get(op, op)} {', '.join(str(value) for value in values)}"


def _last_of(name: str, column: str, values: list) -> tuple[int, str]:
    """ "in the last [12] [months]" as (12, "months"); UploadRejected when it isn't one."""
    number, unit = ([*values, "", ""])[:2]
    number = str(number)
    if not number.isdecimal() or not 1 <= int(number) <= MAX_LAST or unit not in UNITS:
        logger.info("Company data filter refused: last %r %r", number[:10], str(unit)[:10])
        raise UploadRejected(
            f"“{name}”: type how many days, months or years for {column} (1 to {MAX_LAST})."
        )
    return int(number), unit


def _months_back(day: date, months: int) -> date:
    """`day`, `months` months earlier (31-03 → 28-02 / 29-02 when the month is shorter)."""
    year, month = divmod(day.year * 12 + day.month - 1 - months, 12)
    return date(year, month + 1, min(day.day, calendar.monthrange(year, month + 1)[1]))


def date_span(name: str, item: dict, today: date) -> tuple[date, date]:
    """(first day, last day) of a "last" or "this_fy" filter, worked out from `today`.
    On 12-12-2026: last 7 days = 06-12-2026 – 12-12-2026, last 12 months = 13-12-2025 –
    12-12-2026, this financial year = 01-04-2026 – 31-03-2027."""
    if item.get("op") == THIS_FY:
        start_year = today.year if today.month >= FY_START_MONTH else today.year - 1
        start = date(start_year, FY_START_MONTH, 1)
        return start, _months_back(start, -12) - timedelta(days=1)
    number, unit = _last_of(name, item.get("column", ""), item.get("values") or [])
    if unit == "days":
        return today - timedelta(days=number - 1), today
    return _months_back(today, number * (12 if unit == "years" else 1)) + timedelta(days=1), today


def filters_text(source: dict | None) -> str:
    """A company table's filters in words, "Region is one of North, West; Amount from 1000";
    "" when it has none (or isn't a company table)."""
    if not source or source.get("type") != SOURCE_TYPE:
        return ""
    return "; ".join(filter_words(item) for item in source.get("filters") or [])


def query_source(select: str) -> dict:
    """What a recipe keeps for a table made by the user's own SELECT."""
    return {"type": SOURCE_TYPE, "select": select, "odd_values": {}}


def label_of(source: dict) -> str:
    """The table's source label: "company: Payments", "company: Stock (month-ends)", or
    "company: SQL" for a SELECT."""
    if source.get("select"):
        return f"{LABEL_PREFIX} SQL"
    dates = source.get("dates") or ALL_DATES
    notes = [DATE_PICKS.get(dates, dates).lower()] if dates != ALL_DATES else []
    count = len(source.get("filters") or [])
    if count:
        notes.append(f"{count} filter{'s' if count > 1 else ''}")
    shown = f" ({', '.join(notes)})" if notes else ""
    return f"{LABEL_PREFIX} {source['dataset']}{shown}"


def _host():
    host = provider()
    if host is None:
        logger.info("Company data refused: switched off")
        raise UploadRejected("Reading company data is switched off on this site.")
    return host


def read(request, name: str, dates: str = ALL_DATES, filters: list | None = None):
    """The dataset's rows, at most DB_MAX_ROWS (`dates`: which As-of dates, see DATE_PICKS;
    `filters`: only the matching rows, see OPS). Raises DatasetGone / UploadRejected."""
    host = _host()
    extra = {}
    if dates != ALL_DATES:
        extra["dates"] = dates
    if filters:
        extra["filters"] = filters
    return host.read(request, name, conf.get("DB_MAX_ROWS"), **extra)


def can_list_values() -> bool:
    """The host gives each column's common values (its module has filter_values())."""
    return hasattr(provider(), "filter_values")


def can_count() -> bool:
    """The host can count the rows a filter keeps (its module has count())."""
    return hasattr(provider(), "count")


def filter_values(request, name: str, column: str, search: str = "") -> list[dict]:
    """[{"value", "rows"}] for the "is one of" list: the column's most common values, those
    containing `search` only. Raises DatasetGone / UploadRejected."""
    host = _host()
    if not hasattr(host, "filter_values"):
        return []
    return host.filter_values(request, name, column, search[:100])[: MAX_VALUES + 1]


def count(request, name: str, dates: str = ALL_DATES, filters: list | None = None) -> int:
    """The rows read() would bring with these dates and filters."""
    host = _host()
    if not hasattr(host, "count"):
        logger.info("Company data count refused: the host has no count()")
        raise UploadRejected("Counting rows is not possible here.")
    return host.count(request, name, dates, filters or [])


def query(request, select: str):
    """The rows of the user's SELECT, at most DB_MAX_ROWS. Raises DatasetGone / UploadRejected."""
    host = _host()
    if not hasattr(host, "query"):
        logger.info("Company data SELECT refused: the host has no query()")
        raise UploadRejected("Writing your own SELECT over company data is not possible here.")
    return host.query(request, select, conf.get("DB_MAX_ROWS"))


def column_descriptions(request, name: str) -> dict[str, str]:
    """The dataset's own column descriptions, {column as read: text}, from the host's optional
    `column_descriptions(request, name)`. {} when the host has none or it fails: they only
    fill empty boxes on the Column descriptions tab, so nothing stops for them."""
    host = provider()
    if host is None or not hasattr(host, "column_descriptions"):
        return {}
    try:
        found = host.column_descriptions(request, name) or {}
    except Exception:  # the host's own code: the table is loaded; just no descriptions
        logger.exception("Company data: column descriptions of %s could not be read", name)
        return {}
    return {str(column): str(text) for column, text in found.items() if text}


def column_links(request, name: str) -> list[dict[str, str]]:
    """The dataset's links to its parents, [{"column", "parent", "parent_column"}], from the
    host's optional `column_links(request, name)`. [] when the host has none or it fails."""
    host = provider()
    if host is None or not hasattr(host, "column_links"):
        return []
    try:
        found = host.column_links(request, name) or []
    except Exception:  # the host's own code: the table is loaded; just no links
        logger.exception("Company data: column links of %s could not be read", name)
        return []
    wanted = ("column", "parent", "parent_column")
    return [
        {key: str(item[key]) for key in wanted}
        for item in found
        if isinstance(item, dict) and all(item.get(key) for key in wanted)
    ]


def read_source(request, source: dict):
    """Read a recipe's company table again: the dataset by name, or the SELECT."""
    if source.get("select"):
        return query(request, source["select"])
    return read(request, source["dataset"], source.get("dates") or ALL_DATES, source.get("filters"))
