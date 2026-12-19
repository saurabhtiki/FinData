"""Reading FinData from another app (Phase 37). Read-only; the only part of FinData another app
should import, so FinData can change its insides without breaking the host.

    from findata.reading import dataset_rows, dataset_frame, workspace_table, FinDataReadError

    dataset_rows(request, "sales").filter(customer="Ravi")        # Django queryset
    dataset_frame(request, "stock", as_of=date(2026, 3, 31))      # pandas, one date
    dataset_frame(None, "sales", company_key="acme")              # a background job (no user)
    workspace_table(request, "Bank recon", "Recon result")        # a table after the steps ran
    workspace_tables(request, "Bank recon", version="March")      # {"Bank": ..., ...}
    list_datasets(request), list_workspaces(request)              # names for pick-lists

The company comes from the request (the host's GET_COMPANY hook). With no request, pass
company_key: the host's own code is then responsible for that call being allowed. With a request,
only the datasets and workspaces that person may see are found (Phase 39, ITEM_ACCESS); with
none, all of them. A reader sees every row and column (system columns too). Every problem with the request or the data
raises FinDataReadError with a message that can be shown to users as it is.

Workspace tables are built from the version's saved inputs and steps, the same way Ask AI does,
and kept in memory until that version is saved again.
"""

import logging
import threading
from datetime import date

import duckdb
import pandas as pd
from django.core.exceptions import ImproperlyConfigured
from django.db import DatabaseError

from . import access
from .company import current_company
from .core.store import ServerBusy
from .models import OWNER, OWNER_BY_HAND, RECHECK, ROW_ID, Dataset, Workspace, WorkspaceVersion
from .schema_builder import AS_OF, table_exists
from .transform.engine.workspace import name_key
from .transform.state import TransformStore, registry
from .transform.workspaces import WorkspaceGone, load_tables, restore

logger = logging.getLogger(__name__)

ALL_DATES = "all"
BUSY_FILE = (
    "Workspace '{name}' is being saved just now, so its tables can't be read. Try again in a "
    "moment."
)
SYSTEM_LABELS = {
    ROW_ID: "Row ID",
    AS_OF: "As of",
    "_batch_id": "Upload batch",
    "_updated_at": "Updated at",
    OWNER: "Owner id",
    OWNER_BY_HAND: "Allotted by hand",
    RECHECK: "Recheck",
}

# version pk -> (saved stamp, registry store id) of the tables built for it
_built: dict[int, tuple[tuple, str]] = {}
_built_guard = threading.Lock()
_build_locks: dict[int, threading.Lock] = {}


class FinDataReadError(Exception):
    """Something could not be read. The message is written for the user, e.g.
    "Dataset 'sales' not found for company ACME Ltd"."""


def _fail(message: str) -> FinDataReadError:
    logger.warning("FinData read refused: %s", message)
    return FinDataReadError(message)


# ---------- company ----------


def _company(request, company_key: str | None) -> tuple[str, str]:
    """(key, name) of the company to read: the request's current one, or `company_key` for a
    caller with no request."""
    if request is None:
        if not company_key:
            raise _fail("Say which company to read: pass a request or company_key='acme'.")
        return company_key, company_key
    try:
        company = current_company(request)
    except ImproperlyConfigured as error:  # GET_COMPANY missing or giving a bad key
        logger.error("Reading: FinData's company setting is wrong: %s", error)
        raise FinDataReadError(str(error)) from error
    if company is None:
        raise _fail("No company is selected. Pick a company first.")
    if company_key and company_key != company.key:
        raise _fail(f"Company '{company_key}' is not the current company ({company.name}).")
    return company.key, company.name


# ---------- datasets ----------


def list_datasets(request, company_key: str | None = None) -> list[str]:
    """The company's datasets by table name, e.g. ["customers", "sales"]."""
    key, _ = _company(request, company_key)
    found = access.visible(request, access.DATASET, Dataset.objects.filter(company_key=key))
    return sorted(found.values_list("table_name", flat=True))


def _dataset(request, name: str, company_key: str | None) -> Dataset:
    key, company_name = _company(request, company_key)
    found = Dataset.objects.filter(company_key=key, table_name__iexact=name).first()
    found = found or Dataset.objects.filter(company_key=key, name__iexact=name).first()
    if found is not None and not access.can_view(request, access.DATASET, found.pk):
        found = None  # Phase 39: said like a missing one, so the name stays hidden
    if found is None:
        raise _fail(f"Dataset '{name}' not found for company {company_name}.")
    if not table_exists(found.schema, found.table_name):
        raise _fail(f"Dataset '{found.name}' has no table yet. Upload its data first.")
    return found


def _dated(dataset: Dataset, queryset, as_of):
    """A dated dataset (periodic report) on one date: the latest unless `as_of` says otherwise."""
    if not dataset.is_snapshot:
        if as_of not in (None, ALL_DATES):
            raise _fail(f"Dataset '{dataset.name}' is not kept by date, so as_of can't be used.")
        return queryset
    if as_of == ALL_DATES:
        return queryset
    if as_of is None:
        latest = queryset.order_by(f"-{AS_OF}").values_list(AS_OF, flat=True).first()
        return queryset.filter(**{AS_OF: latest}) if latest else queryset
    if not isinstance(as_of, date):
        raise _fail(f"as_of must be a date or '{ALL_DATES}', not {as_of!r}.")
    if not queryset.filter(**{AS_OF: as_of}).exists():
        raise _fail(f"Dataset '{dataset.name}' has no rows for {as_of:%d-%m-%Y}.")
    return queryset.filter(**{AS_OF: as_of})


def dataset_rows(request, name: str, company_key: str | None = None, as_of=None):
    """A dataset's rows as a Django queryset (filter, sort and count run in PostgreSQL).
    `name`: the table name ("sales") or the dataset's name ("Sales"). `as_of` (dated datasets
    only): a date, or "all"; the latest date when left out.
    Fields are the column names, except a name Django can't use as a field (e.g. "id", or
    one with "__" or ending in "_"): that column is `col<column id>` here. dataset_frame always
    uses the real names."""
    from .browse import rows  # builds the table's model on the fly

    dataset = _dataset(request, name, company_key)
    return _dated(dataset, rows(dataset), as_of)


def _headings(dataset: Dataset, labels: bool) -> dict[str, str]:
    """Model field -> heading, in the table's order: Row ID, As of, the columns, then the
    system columns."""
    from .browse import attr

    headings = {}
    if dataset.has_row_id:
        headings[ROW_ID] = SYSTEM_LABELS[ROW_ID] if labels else ROW_ID
    if dataset.is_snapshot:
        headings[AS_OF] = SYSTEM_LABELS[AS_OF] if labels else AS_OF
    columns = list(dataset.columns.all())
    for column in columns:
        headings[attr(column)] = column.label if labels else column.name
    system = ["_batch_id", "_updated_at"]
    if dataset.has_follow_ups:
        system += [OWNER, OWNER_BY_HAND, RECHECK]
    for name in system:
        headings[name] = SYSTEM_LABELS[name] if labels else name
    if labels:  # two columns labelled "Amount": "Amount (amount)", "Amount (amount_inr)"
        names = {attr(column): column.name for column in columns}
        seen = [heading.lower() for heading in headings.values()]
        headings = {
            field: f"{heading} ({names.get(field, field)})"
            if seen.count(heading.lower()) > 1
            else heading
            for field, heading in headings.items()
        }
    return headings


def dataset_frame(
    request, name: str, company_key: str | None = None, as_of=None, labels: bool = False
) -> pd.DataFrame:
    """A dataset's rows as a pandas table. Headings are column names ("invoice_no"), or the
    labels ("Invoice No.") with labels=True. Money stays exact (Decimal)."""
    dataset = _dataset(request, name, company_key)
    from .browse import rows

    headings = _headings(dataset, labels)
    try:
        registry.check_capacity()  # the rows are about to come into memory
    except ServerBusy as error:
        raise _fail(str(error)) from error
    try:
        queryset = _dated(dataset, rows(dataset), as_of)
        records = list(queryset.values_list(*headings))
    except DatabaseError as error:
        logger.exception("Reading: dataset %s rows not read", dataset.pk)
        raise FinDataReadError(
            f"Dataset '{dataset.name}' can't be read just now. Try again in a moment."
        ) from error
    frame = pd.DataFrame.from_records(records, columns=list(headings))
    return frame.rename(columns=headings)


# ---------- workspaces ----------


def list_workspaces(request, company_key: str | None = None) -> list[str]:
    """The company's saved workspaces by name, e.g. ["Bank recon", "GST"]."""
    key, _ = _company(request, company_key)
    found = access.visible(request, access.WORKSPACE, Workspace.objects.filter(company_key=key))
    return sorted(found.values_list("name", flat=True))


def _version(request, workspace_name: str, version: str | None, company_key) -> WorkspaceVersion:
    key, company_name = _company(request, company_key)
    workspace = Workspace.objects.filter(company_key=key, name__iexact=workspace_name).first()
    if workspace is not None and not access.can_view(request, access.WORKSPACE, workspace.pk):
        workspace = None  # Phase 39: said like a missing one
    if workspace is None:
        raise _fail(f"Workspace '{workspace_name}' not found for company {company_name}.")
    if version is None:
        chosen = workspace.current
    else:
        chosen = workspace.versions.filter(name__iexact=version).first()
        if chosen is None:
            names = ", ".join(workspace.versions.values_list("name", flat=True))
            raise _fail(
                f"Workspace '{workspace.name}' has no version '{version}'. Versions: {names}."
            )
    if chosen is None or chosen.saved_at is None:
        raise _fail(f"Workspace '{workspace.name}' has no saved version yet.")
    return chosen


def _build_lock(version_pk: int) -> threading.Lock:
    with _built_guard:
        return _build_locks.setdefault(version_pk, threading.Lock())


def _tables_of(version: WorkspaceVersion) -> dict:
    """The version's tables after its steps (name -> NamedFrame), built once and kept until it is
    saved again. The dict is taken under the store's lock: a store let go later (a newer save,
    an idle sweep) gets a new empty dict, so this one stays whole for the caller."""
    stamp = (version.pk, version.saved_at)
    with _build_lock(version.pk):
        held = _built.pop(version.pk, None)
        store = registry.get(held[1]) if held and held[0] == stamp else None
        if store is None:
            if held:  # saved since, or cleared for being idle
                registry.discard(held[1])
            store, store_id = _build(version)
        else:
            store_id = held[1]
        _built[version.pk] = (stamp, store_id)
        with store.lock:
            return dict(store.result)


def _build(version: WorkspaceVersion) -> tuple[TransformStore, str]:
    from .transform_workspaces import version_file

    name = version.workspace.name
    try:
        registry.check_capacity()  # the tables are about to come into memory
    except ServerBusy as error:
        raise _fail(str(error)) from error
    state = version.state or {}
    try:
        frames = load_tables(version_file(version), state)
    except WorkspaceGone as error:
        raise _fail(str(error)) from error
    except (duckdb.Error, OSError) as error:  # another server process holds the file
        logger.exception("Reading: workspace %s saved copy not read", version.workspace_id)
        raise _fail(BUSY_FILE.format(name=name)) from error
    saved = [entry for entry in state.get("tables", []) if entry.get("table")]
    missing = [entry["name"] for entry in saved if entry["table"] not in frames]
    if missing:
        logger.error("Reading: workspace %s file lacks %s", version.workspace_id, missing)
        raise _fail(
            f"Workspace '{name}' ({version.name}): the saved copy of {', '.join(missing)} is "
            "missing. Open the workspace in Transform and load the table again."
        )
    store_id, store = registry.create()
    problem = None
    try:
        restore(store, frames, state)
    except Exception:  # a saved state this version can't replay: say so, never a 500
        logger.exception("Reading: workspace %s not rebuilt", version.workspace_id)
        problem = "its saved work can't be rebuilt. Open it in Transform to check it."
    if problem is None and state.get("recipe", {}).get("steps") and not store.steps:
        problem = "its saved steps can't be read. Open it in Transform to check them."
    failed = next((outcome for outcome in store.outcomes if not outcome.ok), None)
    if problem is None and failed is not None:
        problem = f"step {failed.index + 1} '{failed.label}' failed: {failed.message}"
    if problem is not None:
        registry.discard(store_id)
        raise _fail(f"Workspace '{name}' ({version.name}): {problem}")
    logger.info(
        "Reading: workspace %s (%s) built, %s inputs",
        version.workspace_id,
        version.name,
        len(saved),
    )
    return store, store_id


def workspace_tables(
    request, workspace: str, version: str | None = None, company_key: str | None = None
) -> dict[str, pd.DataFrame]:
    """Every table of a saved workspace after its steps ran: {"Bank": ..., "Recon result": ...},
    the same list as in Transform. The current version unless `version` names one ("March").
    Only saved work is read. The tables are copies: changing them changes nothing in FinData."""
    tables = _tables_of(_version(request, workspace, version, company_key))
    return {name: table.frame.copy() for name, table in tables.items()}


def workspace_table(
    request,
    workspace: str,
    table: str,
    version: str | None = None,
    company_key: str | None = None,
) -> pd.DataFrame:
    """One table of a saved workspace after its steps ran, e.g. "Recon result"."""
    chosen = _version(request, workspace, version, company_key)
    tables = _tables_of(chosen)
    found = next((held for name, held in tables.items() if name_key(name) == name_key(table)), None)
    if found is not None:
        return found.frame.copy()
    names = ", ".join(tables)
    raise _fail(
        f"Workspace '{chosen.workspace.name}' has no table '{table}'. Tables: {names or 'none'}."
    )
