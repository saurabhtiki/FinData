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

A table read this way remembers {"type": "company", "dataset": "Payments"} (or "select": the
SQL; "dates": "month_ends" when not all dates; "filters": […] when filtered) for its recipe; a
replay reads it again, in whatever company is open then, with the same dates choice ("latest"
moves on by itself) and the same filters.
"""

import logging
from importlib import import_module

from findata.core.loading import UploadRejected
from findata.periods import ALL_DATES, DATE_PICKS

from . import conf

logger = logging.getLogger(__name__)

SOURCE_TYPE = "company"
LABEL_PREFIX = "company:"
QUERY_TABLE = "query"  # the table a SELECT loads into, like the Database source's

# Filters ("＋ Filter rows"): condition → how it reads. All lines must match (AND).
IN, NOT_IN, RANGE, CONTAINS, EMPTY, NOT_EMPTY = (
    "in",
    "not_in",
    "range",
    "contains",
    "empty",
    "not_empty",
)
OPS = {
    IN: "is one of",
    NOT_IN: "is not one of",
    RANGE: "from – to",
    CONTAINS: "contains",
    EMPTY: "is empty",
    NOT_EMPTY: "is not empty",
}
OPS_BY_KIND = {  # the conditions a column of each kind offers
    "text": (IN, NOT_IN, CONTAINS, EMPTY, NOT_EMPTY),
    "number": (IN, NOT_IN, RANGE, EMPTY, NOT_EMPTY),
    "date": (RANGE, EMPTY, NOT_EMPTY),
    "yesno": (IN, EMPTY, NOT_EMPTY),
}
MAX_FILTERS = 5
EMPTY_VALUE = "(empty)"  # in an "is one of" list: the rows with no value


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
    filter:<name>:<n>:column / :op / :value (several; one per line too) / :from / :to.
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
                raise UploadRejected(f"“{name}”: type a From or a To for {column}.")
        elif op in (EMPTY, NOT_EMPTY):
            values = []
        else:
            typed = (
                value.strip()
                for field_value in post.getlist(f"{line}value")
                for value in field_value.splitlines()
            )
            values = list(dict.fromkeys(value for value in typed if value))
            if not values:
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
    if op in (EMPTY, NOT_EMPTY):
        return f"{column} {OPS[op]}"
    return f"{column} {OPS.get(op, op)} {', '.join(str(value) for value in values)}"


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
