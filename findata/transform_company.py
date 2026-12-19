"""Hooks that put Transform Data under the current company (settings.TRANSFORM_DATA):

TRANSFORM_DATA = {
    "SCOPE": "findata.transform_company.scope",   # one set of Transform tables per company
    "HEADER_TEMPLATE": "findata/partials/company_tabs.html",  # [ Datasets ] [ Transform Data ]
    "COMPANY_DATA": "findata.transform_company",  # "🏢 Company data": tick the datasets
    "SOURCES": ("company", "file", "sql", "api"),
}

Company data is read-only, from the current company's schema only, over Django's own
database connection (nothing to type). Columns are the dataset's own, named by their labels;
a periodic report also gives "As of" (every date, or only month-ends / the latest date:
read(..., dates=...)), a dataset with Row ID gives "Row ID". A dataset's own column whose
name is taken (a column called "As of", a second "Amount") becomes "As of 2", "Amount 2".
The user's own SELECT reads the datasets by name, checked by the rules' SQL guard (one SELECT,
only this company's datasets, no files) and stopped after DB_QUERY_SECONDS.
Filters (read(..., filters=[…]), Phase 30) become a WHERE in PostgreSQL, so only the matching
rows are read and counted against max_rows; every value is a query parameter, never SQL text.
"""

import logging
import threading
from datetime import datetime, time, timedelta

import duckdb
import pandas as pd
from django.db import DatabaseError, transaction
from django.db import connection as pg_connection
from django.utils import timezone
from psycopg import sql
from psycopg.errors import QueryCanceled

from findata.core.loading import UploadRejected
from findata.transform.company_data import DatasetGone

from . import access, periods, values
from .company import current_company
from .models import ROW_ID, Dataset, DatasetColumn
from .rules import sources, sqlguard
from .schema_builder import AS_OF, row_count, table_exists
from .transform import company_data as filters_of
from .transform import conf as transform_conf
from .upload import loaded_dates

logger = logging.getLogger(__name__)

AS_OF_LABEL = "As of"
ROW_ID_LABEL = "Row ID"


def scope(request) -> str:
    """The current company's key, e.g. "acme"; "" when none is picked."""
    company = current_company(request)
    return company.key if company else ""


def datasets(request) -> list[dict]:
    """The current company's datasets to tick: [{"name", "kind", "rows", "has_dates",
    "columns"}] (has_dates: a periodic report, so read() can bring only some of its As-of
    dates; columns: [{"name", "kind"}] to filter on, see company_data.OPS_BY_KIND)."""
    company = current_company(request)
    if company is None:
        return []
    return [
        {
            "name": dataset.name,
            "kind": dataset.get_kind_display(),
            "rows": row_count(dataset) or 0,
            "has_dates": dataset.is_snapshot,
            "columns": [
                {"name": label, "kind": KINDS[data_type]}
                for label, (_, data_type) in _filter_columns(dataset).items()
            ],
        }
        for dataset in access.visible(
            request, access.DATASET, Dataset.objects.filter(company_key=company.key)
        )
        .order_by("name")
        .prefetch_related("columns")
    ]


def _workspace_sources(request) -> tuple[set[str], set[str]]:
    """What the workspace open in this tab already reads from company data: (dataset names in
    small letters, SELECT texts). Its people may read these again (Update) even without access
    to the datasets themselves: the workspace grant wins (Phase 39). ((), ()) outside one."""
    from .models import WorkspaceVersion
    from .transform.state import space_of, workspace_id_of

    workspace_id = workspace_id_of(space_of(request))
    company = current_company(request)
    if workspace_id is None or company is None:
        return set(), set()
    if not access.can_view(request, access.WORKSPACE, workspace_id):
        return set(), set()
    names, selects = set(), set()
    states = WorkspaceVersion.objects.filter(
        workspace_id=workspace_id, workspace__company_key=company.key
    ).values_list("state", flat=True)
    for state in states:
        for table in (state or {}).get("tables") or []:
            source = table.get("input_source") or {}
            if source.get("type") != filters_of.SOURCE_TYPE:
                continue
            if source.get("select"):
                selects.add(source["select"].strip())
            elif source.get("dataset"):
                names.add(source["dataset"].casefold())
    return names, selects


def _may_read(request, dataset: Dataset) -> bool:
    """The person may see the dataset, or the open workspace already reads it (Phase 39)."""
    if access.can_view(request, access.DATASET, dataset.pk):
        return True
    return dataset.name.casefold() in _workspace_sources(request)[0]


def _company(request):
    company = current_company(request)
    if company is None:
        logger.info("Company data refused: no company picked")
        raise UploadRejected("Pick a company first.")
    return company


def _dataset(request, name: str) -> Dataset:
    """The current company's dataset `name` (capitals ignored). Raises DatasetGone."""
    company = _company(request)
    dataset = Dataset.objects.filter(company_key=company.key, name__iexact=name).first()
    if dataset is not None and not _may_read(request, dataset):
        logger.warning("Company data: %s has no access to %s", request.user, dataset.pk)
        dataset = None  # said like a missing one: its name stays hidden
    if dataset is None:
        logger.info("Company data: %s is not a dataset in %s", name, company.key)
        raise DatasetGone(
            f"“{name}” is no longer a dataset in {company.name} — pick another table for it."
        )
    return dataset


def _checked_count(
    dataset: Dataset, max_rows: int, count: int | None = None, filtered: bool = False
) -> int:
    """The rows that will be read (`count`, or the whole dataset); refused past max_rows.
    `filtered`: `count` is the rows left after the user's filters."""
    count = (row_count(dataset) or 0) if count is None else count
    if count > max_rows:
        logger.info("Company data refused: %s has %s rows", dataset.name, count)
        if filtered:
            raise UploadRejected(
                f"“{dataset.name}” has {count:,} rows with these filters, more than the "
                f"{max_rows:,} that can be read at once. Add a filter."
            )
        raise UploadRejected(
            f"“{dataset.name}” has {count:,} rows, more than the {max_rows:,} that can be "
            "read at once. Use ＋ Filter rows to bring only the rows you need."
        )
    return count


# ---------- filters (Phase 30): a WHERE in PostgreSQL ----------

KINDS = {  # a column's type → the kind of filter it offers (company_data.OPS_BY_KIND)
    DatasetColumn.TEXT: "text",
    DatasetColumn.INTEGER: "number",
    DatasetColumn.DECIMAL: "number",
    DatasetColumn.DATE: "date",
    DatasetColumn.DATETIME: "date",
    DatasetColumn.BOOLEAN: "yesno",
}


SLOW_LIST = "Listing the values takes too long on so many rows: type them."
SLOW_COUNT = "Counting takes too long on so many rows. Load still works."


def _filter_columns(dataset: Dataset) -> dict[str, tuple[str, str]]:
    """{label: (stored column, data type)}, as read() names the columns: Row ID, As of, own."""
    types = {column.name: column.data_type for column in dataset.columns.all()}
    types[ROW_ID] = DatasetColumn.INTEGER
    types[AS_OF] = DatasetColumn.DATE
    return {label: (stored, types[stored]) for stored, label in _labels(dataset).items()}


def _filter_value(dataset: Dataset, column: str, data_type: str, text: str):
    """One typed value as the column's type: 1,500 → Decimal, 01-04-2026 → date, Yes → True.
    A date-and-time column takes a whole day (01-04-2026) or a moment (01-04-2026 14:30)."""
    try:
        if data_type in (DatasetColumn.INTEGER, DatasetColumn.DECIMAL):
            return values._number(text)
        if data_type == DatasetColumn.DATETIME:
            try:
                return values._date(text, None)
            except values.BadValue:
                return values._datetime(text, None)
        if data_type == DatasetColumn.DATE:
            return values._date(text, None)
        if data_type == DatasetColumn.BOOLEAN:
            return values._boolean(text, None)
        return text
    except values.BadValue as error:
        logger.info("Company data filter refused: %s value for %s", data_type, column)
        raise UploadRejected(f"“{dataset.name}”: {column}: “{text[:40]}” {error}.") from error


def _moment(day, end: bool = False):
    """A date as the start of that day (end: of the next day) in the site's time zone."""
    return timezone.make_aware(
        datetime.combine(day + timedelta(days=1) if end else day, time(0, 0))
    )


def _like(text: str) -> str:
    """`text` as an ILIKE pattern that finds it anywhere: 50% → %50\\%%."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _between(parts: list, params: list, field, data_type: str, low, high) -> None:
    """Add `field` >= low and <= high (either may be None) to the WHERE. On a date-and-time
    column a typed day counts whole (To 31-03: < 01-04 00:00, in the site's time zone);
    a typed moment (14:30) is kept as it is."""
    whole_days = data_type == DatasetColumn.DATETIME
    if low is not None:
        parts.append(sql.SQL("{} >= %s").format(field))
        params.append(_moment(low) if whole_days and not isinstance(low, datetime) else low)
    if high is not None:
        if whole_days and not isinstance(high, datetime):
            parts.append(sql.SQL("{} < %s").format(field))
            params.append(_moment(high, end=True))
        else:
            parts.append(sql.SQL("{} <= %s").format(field))
            params.append(high)


def _filter_where(dataset: Dataset, filters: list) -> tuple[sql.Composable, list] | None:
    """The filters as (WHERE conditions joined by AND, parameters) for sources.where_of.
    Raises UploadRejected for a column that is gone, a condition it can't take, a bad value."""
    if not filters:
        return None
    columns = {
        label.casefold(): (label, *found) for label, found in _filter_columns(dataset).items()
    }
    parts, params = [], []
    for item in filters[: filters_of.MAX_FILTERS + 1]:
        wanted = str(item.get("column", ""))
        if wanted.casefold() not in columns:
            logger.info("Company data filter refused: %s has no %s", dataset.name, wanted[:40])
            raise UploadRejected(
                f"“{dataset.name}”: the filter on {wanted} can't run, that column is gone. "
                f"Load {dataset.name} again with new filters."
            )
        label, stored, data_type = columns[wanted.casefold()]
        op, typed = item.get("op"), [str(value) for value in item.get("values") or []]
        if op not in filters_of.OPS_BY_KIND[KINDS[data_type]]:
            logger.info("Company data filter refused: %s on %s %s", op, data_type, label)
            raise UploadRejected(
                f"“{dataset.name}”: {label} can't be filtered with “{filters_of.OPS.get(op, op)}”. "
                f"Load {dataset.name} again with new filters."
            )
        field = sql.Identifier(stored)
        text = data_type == DatasetColumn.TEXT
        blank = (
            sql.SQL("({0} IS NULL OR {0} = '')").format(field)
            if text
            else sql.SQL("{} IS NULL").format(field)
        )
        if op == filters_of.EMPTY:
            parts.append(blank)
        elif op == filters_of.NOT_EMPTY:
            parts.append(sql.SQL("NOT {}").format(blank))
        elif op == filters_of.CONTAINS:
            parts.append(sql.SQL("{} ILIKE %s").format(field))
            params.append(_like(typed[0] if typed else ""))
        elif op == filters_of.RANGE:
            low, high = ([*typed, "", ""])[:2]
            if not (low or high):
                logger.info("Company data filter refused: no From or To for %s", label)
                raise UploadRejected(f"“{dataset.name}”: type a From or a To for {label}.")
            low = _filter_value(dataset, label, data_type, low) if low else None
            high = _filter_value(dataset, label, data_type, high) if high else None
            _between(parts, params, field, data_type, low, high)
        elif op in (filters_of.LAST, filters_of.THIS_FY):  # worked out again from today
            start, end = filters_of.date_span(dataset.name, item, timezone.localdate())
            _between(parts, params, field, data_type, start, end)
        else:  # IN / NOT_IN
            with_blank = filters_of.EMPTY_VALUE in typed
            picked = [
                _filter_value(dataset, label, data_type, value)
                for value in typed
                if value != filters_of.EMPTY_VALUE
            ]
            if not picked and not with_blank:
                logger.info("Company data filter refused: no value for %s", label)
                raise UploadRejected(
                    f"“{dataset.name}”: type a value for {label} {filters_of.OPS[op]}."
                )
            matches = []
            if picked:
                matches.append(sql.SQL("{} = ANY(%s)").format(field))
                params.append(picked)
            if with_blank:
                matches.append(blank)
            either = sql.SQL("({})").format(sql.SQL(" OR ").join(matches))
            if op == filters_of.IN:
                parts.append(either)
            else:  # not one of: a blank row stays unless (empty) is picked
                parts.append(sql.SQL("NOT COALESCE({}, false)").format(either))
    if len(filters) > filters_of.MAX_FILTERS:
        logger.info("Company data filter refused: %s filters on %s", len(filters), dataset.name)
        raise UploadRejected(f"“{dataset.name}”: at most {filters_of.MAX_FILTERS} filters.")
    return sql.SQL(" AND ").join(parts), params


def _run(query: sql.Composable, params: list, too_slow: str = "") -> list[tuple]:
    """The query's rows. With `too_slow` (the value list, the live count) it is stopped after
    DB_QUERY_SECONDS, so typing in a filter on a huge dataset can't keep PostgreSQL busy, and
    `too_slow` is the message then. The time limit is put back afterwards: a host's outer
    transaction (ATOMIC_REQUESTS) keeps its own limit for its later queries."""
    seconds = transform_conf.get("DB_QUERY_SECONDS")
    pg_connection.ensure_connection()
    try:
        with transaction.atomic(), pg_connection.cursor() as cursor:
            if too_slow:
                cursor.execute("SHOW statement_timeout")
                previous = cursor.fetchone()[0]
                limit = f"{int(seconds * 1000)}ms"
                cursor.execute("SELECT set_config('statement_timeout', %s, true)", [limit])
            cursor.execute(query.as_string(pg_connection.connection), params or None)
            rows = cursor.fetchall()
            if too_slow:  # a failed query rolls the savepoint back, and the limit with it
                cursor.execute("SELECT set_config('statement_timeout', %s, true)", [previous])
            return rows
    except DatabaseError as error:
        if not too_slow or not isinstance(error.__cause__, QueryCanceled):
            raise
        logger.info("Company data: a filter helper stopped after %s seconds", seconds)
        raise UploadRejected(too_slow) from error


def _filtered_count(dataset: Dataset, days, where, too_slow: str = "") -> int:
    """The rows read() will bring with these As-of dates and filters (0: nothing saved yet)."""
    if not table_exists(dataset.schema, dataset.table_name):
        return 0
    condition, params = sources.where_of(days, where)
    query = sql.SQL("SELECT count(*) FROM {} WHERE {}").format(
        sql.Identifier(dataset.schema, dataset.table_name), condition
    )
    return _run(query, params, too_slow)[0][0]


def _shown(value) -> str:
    """A stored value as the "is one of" list shows it (and reads it back): Yes, 1500.50."""
    if value is None:
        return filters_of.EMPTY_VALUE
    if isinstance(value, bool):
        return "Yes" if value else "No"
    return str(value)


def filter_values(request, name: str, column: str, search: str = "") -> list[dict]:
    """The column's most common values with their rows (over all As-of dates), most rows
    first: [{"value": "North", "rows": 3}, {"value": "(empty)", "rows": 1}] (blank text counts
    as empty). `search`: only values containing it as shown, capitals ignored ("ye" finds Yes,
    "1,500" finds 1500.00; no "(empty)" then)."""
    dataset = _dataset(request, name)
    columns = {label.casefold(): found for label, found in _filter_columns(dataset).items()}
    if column.casefold() not in columns:
        logger.info("Company data values refused: %s has no %s", dataset.name, column[:40])
        raise UploadRejected(f"“{dataset.name}” has no column {column} now.")
    if not table_exists(dataset.schema, dataset.table_name):
        return []
    stored, data_type = columns[column.casefold()]
    field = sql.Identifier(stored)
    value = sql.SQL("NULLIF({}, '')").format(field) if data_type == DatasetColumn.TEXT else field
    where, params = sql.SQL(""), []
    yes_no = data_type == DatasetColumn.BOOLEAN  # shown Yes / No: searched below
    if search and not yes_no:
        if data_type in (DatasetColumn.INTEGER, DatasetColumn.DECIMAL):
            search = search.replace(",", "")
        where = sql.SQL(" WHERE CAST({} AS text) ILIKE %s").format(field)
        params.append(_like(search))
    query = sql.SQL("SELECT {}, count(*) FROM {}{} GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT %s").format(
        value, sql.Identifier(dataset.schema, dataset.table_name), where
    )
    found = [
        {"value": _shown(value), "rows": rows}
        for value, rows in _run(query, [*params, filters_of.MAX_VALUES], too_slow=SLOW_LIST)
    ]
    if search and yes_no:
        found = [
            item
            for item in found
            if item["value"] != filters_of.EMPTY_VALUE
            and search.casefold() in item["value"].casefold()
        ]
    return found


def count(request, name: str, dates: str = periods.ALL_DATES, filters: list | None = None) -> int:
    """The rows read() would bring with these As-of dates and filters (not capped)."""
    dataset = _dataset(request, name)
    days, wanted = _days(dataset, dates)
    where = _filter_where(dataset, filters)
    if where is not None:
        return _filtered_count(dataset, days, where, too_slow=SLOW_COUNT)
    return (row_count(dataset) or 0) if wanted is None else wanted


def _labels(dataset: Dataset) -> dict[str, str]:
    """{stored column name: the label the user knows}, e.g. {"invoice_no": "Invoice No"}.
    Each name is used once, capitals ignored: a second "Amount" is "Amount 2", a column
    called "As of" beside the as-of date is "As of 2", then "As of 3" …"""
    wanted = {ROW_ID: ROW_ID_LABEL, AS_OF: AS_OF_LABEL}
    wanted.update({column.name: column.label for column in dataset.columns.all()})
    labels, taken = {}, set()
    for stored, _ in sources.own_columns(dataset):
        base = wanted.get(stored) or stored
        label, number = base, 2
        while label.casefold() in taken:  # "Amount 2", "Amount 3" …
            label, number = f"{base} {number}", number + 1
        labels[stored] = label
        taken.add(label.casefold())
    return labels


def _connect(rows: int):
    duck = duckdb.connect(":memory:")
    # the same typed copy rules read: decimals, dates and times keep their types
    duck.execute(f"SET pandas_analyze_sample = {max(rows, 1) + 1}")
    sources._set_time_zone(duck)
    return duck


def _days(dataset: Dataset, dates: str) -> tuple[list | None, int | None]:
    """(the As-of dates to read, their rows) for a periodic report and a `dates` choice;
    (None, None) = every row. Raises UploadRejected for a choice that isn't one."""
    if dates not in periods.DATE_PICKS:
        logger.info("Company data refused: dates choice %r", str(dates)[:30])
        raise UploadRejected(f"“{dataset.name}”: pick which dates to bring again.")
    if dates == periods.ALL_DATES or not dataset.is_snapshot:
        return None, None
    counts = dict(loaded_dates(dataset))
    days = periods.pick_dates(counts, dates)
    if counts and not days:  # e.g. Month-ends while only the running month is loaded
        logger.info("Company data refused: no %s in %s", dates, dataset.name)
        raise UploadRejected(
            f"“{dataset.name}” has no finished month yet, so no month-end to bring. "
            "Pick “Month-ends + latest” or “Latest date only”."
        )
    return days, sum(counts[day] for day in days)


def read(
    request,
    name: str,
    max_rows: int,
    dates: str = periods.ALL_DATES,
    filters: list | None = None,
) -> pd.DataFrame:
    """The rows of the current company's dataset `name` (an empty one gives its columns).
    `dates` (a periodic report): "all", "month_ends", "month_ends_latest" or "latest"
    (periods.pick_dates); only those rows are read and counted against max_rows.
    `filters` (company_data.OPS): a WHERE in PostgreSQL, only matching rows are read."""
    dataset = _dataset(request, name)
    days, wanted = _days(dataset, dates)
    where = _filter_where(dataset, filters)
    if where is not None:
        wanted = _filtered_count(dataset, days, where)
    count = _checked_count(dataset, max_rows, wanted, filtered=where is not None)
    duck = _connect(count)
    try:
        sources._load_table(duck, dataset, required=False, days=days, where=where)
        frame = duck.execute(f"SELECT * FROM t{dataset.pk}").df()
    except sources.RuleError as error:
        raise UploadRejected(str(error)) from error
    finally:
        duck.close()
    return frame.rename(columns=_labels(dataset))


def column_descriptions(request, name: str) -> dict[str, str]:
    """Each column's own description (its help text), named as read() names the columns:
    {"Invoice No": "Invoice number, one per bill"}. {} for a dataset that isn't there."""
    company = current_company(request)
    if company is None:
        return {}
    dataset = Dataset.objects.filter(company_key=company.key, name__iexact=name).first()
    if dataset is None or not _may_read(request, dataset):
        return {}
    labels = _labels(dataset)
    return {
        labels.get(column.name, column.name): column.help_text
        for column in dataset.columns.all()
        if column.help_text
    }


def column_links(request, name: str) -> list[dict[str, str]]:
    """The dataset's columns that point to another dataset (Link to), with that dataset's key
    column, named as read() names them: [{"column": "Customer", "parent": "Customers",
    "parent_column": "Code"}]. A parent found by two or more key columns is left out."""
    company = current_company(request)
    if company is None:
        return []
    dataset = Dataset.objects.filter(company_key=company.key, name__iexact=name).first()
    if dataset is None or not _may_read(request, dataset):
        return []
    labels, links, parent_keys = _labels(dataset), [], {}
    for column in dataset.columns.select_related("references"):
        parent = column.references
        if parent is None:
            continue
        if parent.pk not in parent_keys:  # read each parent once
            keys = parent.key_columns()
            parent_keys[parent.pk] = (
                _labels(parent).get(keys[0].name, keys[0].name) if len(keys) == 1 else ""
            )
        if parent_keys[parent.pk]:
            links.append(
                {
                    "column": labels.get(column.name, column.name),
                    "parent": parent.name,
                    "parent_column": parent_keys[parent.pk],
                }
            )
    return links


def query(request, select: str, max_rows: int) -> pd.DataFrame:
    """The result of the user's SELECT over the current company's datasets, by name, with the
    columns by their labels: SELECT "Invoice No", Amount FROM Payments WHERE Amount > 1000."""
    company = _company(request)
    every = Dataset.objects.filter(company_key=company.key)
    names, selects = _workspace_sources(request)
    if select.strip() in selects:  # the workspace's own saved SELECT: it may run it again
        shown = list(every)
    else:  # datasets the person may see, and those the workspace already reads
        allowed = set(access.visible(request, access.DATASET, every).values_list("pk", flat=True))
        shown = [item for item in every if item.pk in allowed or item.name.casefold() in names]
    by_name = {dataset.name.casefold(): dataset for dataset in shown}
    with duckdb.connect(":memory:") as reader:
        sqlguard.lock(reader)
        wanted = sorted(sqlguard.tables_read(select, reader))
    missing = [name for name in wanted if name not in by_name]
    if missing:
        logger.info("Company data SELECT: %s is not a dataset in %s", missing[0], company.key)
        raise DatasetGone(
            f"The SELECT reads “{missing[0]}”, which is not a dataset in {company.name}."
        )
    datasets = [by_name[name] for name in wanted]
    counts = [_checked_count(dataset, max_rows) for dataset in datasets]
    duck = _connect(max(counts, default=0))
    try:
        named = {}
        for dataset in datasets:
            sources._load_table(duck, dataset, required=False)
            labels = _labels(dataset)
            columns = ", ".join(
                f"{sqlguard.quote(stored)} AS {sqlguard.quote(label)}"
                for stored, label in labels.items()
            )
            named[dataset.name] = f"SELECT {columns} FROM t{dataset.pk}"
        sqlguard.lock(duck)
        sqlguard.check(duck, select, named)
        return _run_select(duck, sqlguard.wrap(select, named), max_rows)
    except sqlguard.SqlRefused as error:  # the guard logged it
        raise UploadRejected(str(error)) from error
    except sources.RuleError as error:
        raise UploadRejected(str(error)) from error
    finally:
        duck.close()


def _run_select(duck, wrapped: str, max_rows: int) -> pd.DataFrame:
    seconds = transform_conf.get("DB_QUERY_SECONDS")
    timer = threading.Timer(seconds, duck.interrupt)
    timer.start()
    try:
        frame = duck.execute(f"{wrapped}\nLIMIT {int(max_rows) + 1}").df()
    except duckdb.InterruptException as error:
        logger.info("Company data SELECT stopped after %s seconds", seconds)
        raise UploadRejected(
            f"The SELECT took longer than {seconds:g} seconds and was stopped. Make it simpler."
        ) from error
    except duckdb.Error as error:
        message = str(error).splitlines()[0][:400]
        logger.info("Company data SELECT failed: %s", message)
        raise UploadRejected(f"The SELECT did not run: {message}") from error
    finally:
        timer.cancel()
    if len(frame) > max_rows:
        logger.info("Company data SELECT refused: more than %s rows", max_rows)
        raise UploadRejected(
            f"The SELECT gives more than the {max_rows:,} rows that can be read at once. "
            "Add a WHERE to keep fewer."
        )
    return frame
