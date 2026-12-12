"""Put a dataset (and the datasets it links to) in an in-memory DuckDB, ready for rule SQL.

A rule reads the dataset by its name, e.g. "Sales". Every dataset also has:
  - _row_key: the row's key as text ("S1 | 2"); periodic reports start it with the as-of date;
  - for each link column, the linked dataset's columns, named like "customer_id.credit_limit"
    (link column, a dot, the column in the linked dataset). The rule can use them without a join.
The linked datasets can also be read by their own names ("Customers").
A linked dataset with nothing saved yet reads as empty: rules that don't use it still run.
"""

import logging
import re
from dataclasses import dataclass, field

import duckdb
import pandas as pd
from django.conf import settings
from django.db import connection as pg_connection
from psycopg import sql

from .. import conf
from ..models import ROW_ID, Dataset, DatasetColumn
from ..schema_builder import AS_OF, table_exists
from .sqlguard import quote, tables_read

logger = logging.getLogger(__name__)

ROW_KEY = "_row_key"
LINK_SEPARATOR = "."
KEY_SEPARATOR = " | "
TIME_ZONE_NAME = re.compile(r"[A-Za-z0-9_+\-/]{1,64}")
DUCK_TYPES = {
    DatasetColumn.TEXT: "VARCHAR",
    DatasetColumn.INTEGER: "BIGINT",
    DatasetColumn.DATE: "DATE",
    DatasetColumn.DATETIME: "TIMESTAMPTZ",
    DatasetColumn.BOOLEAN: "BOOLEAN",
}


class RuleError(Exception):
    """The rule can't run. The message is shown to the user as it is."""


class MainDataError(RuleError):
    """The rule's own dataset can't be read (no rows yet, too many rows): no rule of it can run."""


@dataclass
class RuleData:
    """The loaded data: a DuckDB connection, what rule SQL may read, and the main dataset's
    plain SELECT (own columns + _row_key), used to copy flagged rows."""

    connection: duckdb.DuckDBPyConnection
    sources: dict[str, str] = field(default_factory=dict)
    plain_select: str = ""
    row_count: int = 0


def _duck_type(column: DatasetColumn) -> str:
    if column.data_type == DatasetColumn.DECIMAL:
        return f"DECIMAL(38, {column.decimal_places})"
    return DUCK_TYPES[column.data_type]


def own_columns(dataset: Dataset) -> list[tuple[str, str]]:
    """[(column name, DuckDB type)] as stored: Row ID, as-of date, then the dataset's columns."""
    result = []
    if dataset.has_row_id:
        result.append((ROW_ID, "BIGINT"))
    if dataset.is_snapshot:
        result.append((AS_OF, "DATE"))
    result += [(column.name, _duck_type(column)) for column in dataset.columns.all()]
    return result


def links(dataset: Dataset) -> list[tuple[DatasetColumn, Dataset, DatasetColumn]]:
    """[(link column, linked dataset, its key column)] for every usable link. Links are only
    made to a one-column key; if the linked dataset's key has grown since, the link is left
    out: a part of the key would match many rows (each sale counted again for every match)."""
    result = []
    for column in dataset.columns.select_related("references"):
        target = column.references
        if target is None or target.pk == dataset.pk:
            continue
        keys = target.own_key_columns()
        if len(keys) == 1:
            result.append((column, target, keys[0]))
        elif keys:
            logger.info(
                "Rule data: link %s → %s left out (key has %s columns)",
                column.name,
                target.name,
                len(keys),
            )
    return result


def link_columns(dataset: Dataset) -> list[dict]:
    """The columns a rule can use from linked datasets, for pickers and the AI prompt:
    [{"name": "customer_id.credit_limit", "label": "Customer › Credit limit", "data_type": …}]"""
    found = []
    for link, target, _ in links(dataset):
        for column in target.columns.all():
            found.append(
                {
                    "name": f"{link.name}{LINK_SEPARATOR}{column.name}",
                    "label": f"{link.label} › {column.label}",
                    "data_type": column.data_type,
                    "dataset": target.name,
                }
            )
    return found


def key_expression(dataset: Dataset, alias: str = "") -> str:
    """DuckDB text of the row's key, e.g. concat_ws(' | ', CAST("bill_no" AS VARCHAR), …)."""
    prefix = f"{alias}." if alias else ""
    keys = [(column.name, column.data_type) for column in dataset.own_key_columns()]
    keys = keys or [(ROW_ID, None)]
    if dataset.is_snapshot:
        keys.insert(0, (AS_OF, None))

    def part(name: str, data_type) -> str:
        column = f"{prefix}{quote(name)}"
        if data_type == DatasetColumn.DATETIME:  # in UTC: the site's time zone must not
            return f"(CAST(timezone('UTC', {column}) AS VARCHAR) || '+00')"  # change keys
        return f"CAST({column} AS VARCHAR)"

    parts = ", ".join(part(name, data_type) for name, data_type in keys)
    return f"concat_ws('{KEY_SEPARATOR}', {parts})"


def where_of(days: list | None, where=None) -> tuple[sql.Composable | None, list]:
    """The WHERE (without the word) and its parameters for `days` (only these As-of dates) and
    `where`: (sql.Composable, [params]) of more conditions, e.g. Transform's filters."""
    parts, params = [], []
    if days is not None:
        parts.append(sql.SQL("{} = ANY(%s)").format(sql.Identifier(AS_OF)))
        params.append(list(days))
    if where is not None:
        parts.append(where[0])
        params.extend(where[1])
    if not parts:
        return None, []
    return sql.SQL(" AND ").join(parts), params


def _read_rows(
    dataset: Dataset,
    names: list[str],
    required: bool = True,
    days: list | None = None,
    where=None,
) -> list[tuple]:
    """The saved rows. A linked dataset (required=False) with nothing saved yet has no rows.
    `days` (a periodic report): only the rows of these As-of dates. `where`: (sql, params) of
    more conditions (see where_of)."""
    if not table_exists(dataset.schema, dataset.table_name):
        if not required:
            logger.info("Rule data: linked %s has no rows yet, read as empty", dataset.name)
            return []
        logger.info("Rule data: %s has no saved rows yet", dataset.name)
        raise RuleError(f"“{dataset.name}” has no saved rows yet. Load some data first.")
    limit = conf.get("RULE_MAX_ROWS")
    query = sql.SQL("SELECT {} FROM {}").format(
        sql.SQL(", ").join(sql.Identifier(name) for name in names),
        sql.Identifier(dataset.schema, dataset.table_name),
    )
    condition, params = where_of(days, where)
    if condition is not None:
        query = sql.SQL("{} WHERE {}").format(query, condition)
    pg_connection.ensure_connection()
    with pg_connection.cursor() as cursor:
        cursor.execute(query.as_string(pg_connection.connection), params or None)
        rows = cursor.fetchmany(limit + 1)
    if len(rows) > limit:
        logger.warning("Rule data: %s has more than %s rows", dataset.name, limit)
        raise RuleError(
            f"“{dataset.name}” has more than {limit:,} rows, too many to check at once."
        )
    return rows


def _load_table(
    duck: duckdb.DuckDBPyConnection,
    dataset: Dataset,
    required: bool = True,
    days=None,
    where=None,
) -> int:
    columns = own_columns(dataset)
    rows = _read_rows(dataset, [name for name, _ in columns], required, days, where)
    table = f"t{dataset.pk}"
    ddl = ", ".join(f"{quote(name)} {kind}" for name, kind in columns)
    duck.execute(f"CREATE TABLE {table} ({ddl})")
    if rows:
        frame = pd.DataFrame(rows, columns=[name for name, _ in columns], dtype=object)
        duck.register("_frame", frame)
        try:
            duck.execute(f"INSERT INTO {table} SELECT * FROM _frame")
        except duckdb.Error as error:
            logger.warning("Rule data: %s could not be read: %s", dataset.name, error)
            raise RuleError(
                f"“{dataset.name}” could not be read for checking ({error})."
            ) from error
        finally:
            duck.unregister("_frame")
    return len(rows)


def _set_time_zone(duck: duckdb.DuckDBPyConnection) -> None:
    """Times read as the site's local time (Django's TIME_ZONE), not the server's: a check like
    "outside working hours" must see 21:30 in India even on a server set to UTC."""
    zone = getattr(settings, "TIME_ZONE", "") or "UTC"
    if not TIME_ZONE_NAME.fullmatch(zone):
        logger.warning("Rule data: time zone %r not used", zone[:50])
        return
    try:
        duck.execute(f"SET TimeZone = '{zone}'")
    except duckdb.Error as error:
        logger.warning("Rule data: time zone %s not set: %s", zone, error)


def _others_read(dataset: Dataset, wanted: set[str] | None, loaded: set[int]) -> list[Dataset]:
    """The company's other datasets the rule's SQL names (e.g. Missing match in Dispatches)."""
    if not wanted:
        return []
    found = Dataset.objects.filter(company_key=dataset.company_key).exclude(pk__in=loaded)
    return [item for item in found if item.name.casefold() in wanted]


def load(dataset: Dataset, sqls: tuple[str, ...] | list[str] = ()) -> RuleData:
    """Load the dataset and its linked datasets, and the company's other datasets the rules'
    SQL (`sqls`) reads by name, e.g. Missing match in Dispatches. The caller closes `data.connection`.
    Raises RuleError (with a message for the user) when a table has no rows saved yet."""
    duck = duckdb.connect(":memory:")
    try:
        # DuckDB guesses a column's type from a sample of 1,000 values: one big number it did
        # not sample failed the load ("out of range for type INT"). Look at every row instead.
        duck.execute(f"SET pandas_analyze_sample = {int(conf.get('RULE_MAX_ROWS')) + 1}")
        _set_time_zone(duck)
        wanted = set().union(*(tables_read(text, duck) for text in sqls))
        data = RuleData(connection=duck)
        try:
            data.row_count = _load_table(duck, dataset)
        except MainDataError:
            raise
        except RuleError as error:
            raise MainDataError(str(error)) from error
        data.plain_select = f"SELECT *, {key_expression(dataset)} AS {ROW_KEY} FROM t{dataset.pk}"
        joins, extra = [], []
        loaded = set()
        for number, (link, target, key) in enumerate(links(dataset)):
            if target.pk not in loaded:
                _load_table(duck, target, required=False)
                loaded.add(target.pk)
                data.sources[target.name] = (
                    f"SELECT *, {key_expression(target)} AS {ROW_KEY} FROM t{target.pk}"
                )
            alias = f"l{number}"
            joins.append(
                f"LEFT JOIN t{target.pk} AS {alias} "
                f"ON m.{quote(link.name)} = {alias}.{quote(key.name)}"
            )
            extra += [
                f"{alias}.{quote(column.name)} AS {quote(link.name + LINK_SEPARATOR + column.name)}"
                for column in target.columns.all()
            ]
        select = ", ".join(["m.*", f"{key_expression(dataset, 'm')} AS {ROW_KEY}", *extra])
        data.sources = {
            dataset.name: f"SELECT {select} FROM t{dataset.pk} AS m {' '.join(joins)}",
            **data.sources,
        }
        for other in _others_read(dataset, wanted, loaded | {dataset.pk}):
            _load_table(duck, other, required=False)
            data.sources[other.name] = (
                f"SELECT *, {key_expression(other)} AS {ROW_KEY} FROM t{other.pk}"
            )
        return data
    except Exception:
        duck.close()
        raise
