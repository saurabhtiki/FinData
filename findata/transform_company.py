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
"""

import logging
import threading

import duckdb
import pandas as pd

from findata.core.loading import UploadRejected
from findata.transform.company_data import DatasetGone

from . import periods
from .company import current_company
from .models import ROW_ID, Dataset
from .rules import sources, sqlguard
from .schema_builder import AS_OF, row_count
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
    """The current company's datasets to tick: [{"name", "kind", "rows", "has_dates"}]
    (has_dates: a periodic report, so read() can bring only some of its As-of dates)."""
    company = current_company(request)
    if company is None:
        return []
    return [
        {
            "name": dataset.name,
            "kind": dataset.get_kind_display(),
            "rows": row_count(dataset) or 0,
            "has_dates": dataset.is_snapshot,
        }
        for dataset in Dataset.objects.filter(company_key=company.key).order_by("name")
    ]


def _company(request):
    company = current_company(request)
    if company is None:
        logger.info("Company data refused: no company picked")
        raise UploadRejected("Pick a company first.")
    return company


def _checked_count(dataset: Dataset, max_rows: int, count: int | None = None) -> int:
    """The rows that will be read (`count`, or the whole dataset); refused past max_rows."""
    count = (row_count(dataset) or 0) if count is None else count
    if count > max_rows:
        logger.info("Company data refused: %s has %s rows", dataset.name, count)
        raise UploadRejected(
            f"“{dataset.name}” has {count:,} rows, more than the {max_rows:,} that can be "
            "read at once."
        )
    return count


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


def read(request, name: str, max_rows: int, dates: str = periods.ALL_DATES) -> pd.DataFrame:
    """The rows of the current company's dataset `name` (an empty one gives its columns).
    `dates` (a periodic report): "all", "month_ends", "month_ends_latest" or "latest"
    (periods.pick_dates); only those rows are read and counted against max_rows."""
    company = _company(request)
    dataset = Dataset.objects.filter(company_key=company.key, name__iexact=name).first()
    if dataset is None:
        logger.info("Company data: %s is not a dataset in %s", name, company.key)
        raise DatasetGone(
            f"“{name}” is no longer a dataset in {company.name} — pick another table for it."
        )
    days, wanted = _days(dataset, dates)
    count = _checked_count(dataset, max_rows, wanted)
    duck = _connect(count)
    try:
        sources._load_table(duck, dataset, required=False, days=days)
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
    if dataset is None:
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
    if dataset is None:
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
    by_name = {
        dataset.name.casefold(): dataset
        for dataset in Dataset.objects.filter(company_key=company.key)
    }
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
