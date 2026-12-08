"""The "🏢 Company data" source: the host's own tables, read with no login.

A host turns it on with a module path, and "company" in SOURCES:

    TRANSFORM_DATA = {"COMPANY_DATA": "myapp.transform_hooks", "SOURCES": ("company", "file")}

The module gives two functions:

    datasets(request) -> [{"name": "Payments", "kind": "Transaction", "rows": 120}, …]
    read(request, name: str, max_rows: int) -> pandas DataFrame
        The rows, column names as the user knows them ("Invoice No"). Raises DatasetGone when
        there is no such dataset now, or UploadRejected with a message shown as it is.
    query(request, select: str, max_rows: int) -> pandas DataFrame      (optional)
        The result of the user's own SELECT over the datasets by name, e.g.
        SELECT "Invoice No", Amount FROM Payments WHERE Amount > 1000. Same errors.

A table read this way remembers {"type": "company", "dataset": "Payments"} (or "select": the
SQL) for its recipe; a replay reads it again, in whatever company is open then.
"""

import logging
from importlib import import_module

from findata.core.loading import UploadRejected

from . import conf

logger = logging.getLogger(__name__)

SOURCE_TYPE = "company"
LABEL_PREFIX = "company:"
QUERY_TABLE = "query"  # the table a SELECT loads into, like the Database source's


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


def source_of(name: str) -> dict:
    """What a recipe keeps for a table read from the dataset `name`."""
    return {"type": SOURCE_TYPE, "dataset": name, "odd_values": {}}


def query_source(select: str) -> dict:
    """What a recipe keeps for a table made by the user's own SELECT."""
    return {"type": SOURCE_TYPE, "select": select, "odd_values": {}}


def label_of(source: dict) -> str:
    """The table's source label: "company: Payments", or "company: SQL" for a SELECT."""
    return f"{LABEL_PREFIX} {'SQL' if source.get('select') else source['dataset']}"


def _host():
    host = provider()
    if host is None:
        logger.info("Company data refused: switched off")
        raise UploadRejected("Reading company data is switched off on this site.")
    return host


def read(request, name: str):
    """The dataset's rows, at most DB_MAX_ROWS. Raises DatasetGone / UploadRejected."""
    return _host().read(request, name, conf.get("DB_MAX_ROWS"))


def query(request, select: str):
    """The rows of the user's SELECT, at most DB_MAX_ROWS. Raises DatasetGone / UploadRejected."""
    host = _host()
    if not hasattr(host, "query"):
        logger.info("Company data SELECT refused: the host has no query()")
        raise UploadRejected("Writing your own SELECT over company data is not possible here.")
    return host.query(request, select, conf.get("DB_MAX_ROWS"))


def read_source(request, source: dict):
    """Read a recipe's company table again: the dataset by name, or the SELECT."""
    if source.get("select"):
        return query(request, source["select"])
    return read(request, source["dataset"])
