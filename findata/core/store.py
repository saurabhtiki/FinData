"""Each user gets a private in-memory DuckDB database (a DataStore), kept in this process.

Nothing is written to disk: DuckDB runs with no temp folder, so a job that needs more memory
than allowed stops with a message instead of spilling to a file. The server must run as ONE
process (many threads are fine), because the data lives in that process's memory.

An app keeps its own extra state next to the data by subclassing DataStore, and gets its own
registry with StoreRegistry(MyStore, "my_session_key").
"""

import logging
import secrets
import threading
import time
from dataclasses import dataclass, field

import duckdb
import psutil

from . import conf

logger = logging.getLogger(__name__)

MB = 1024 * 1024
# JSON: the row number column of a main dataset, and its children's link back to it.
ROW_COLUMN = "_row"
PARENT_COLUMN = "_parent_row"


class ServerBusy(Exception):
    """Too much memory in use across all users to take a new upload right now."""


@dataclass
class ColumnProfile:
    name: str
    kind: str  # integer | number | date | datetime | boolean | text
    blanks: int
    samples: list[str] = field(default_factory=list)
    # e.g. "dd-mm-yyyy": for date columns, and for mixed text columns that are mostly dates
    # (mixed_kind == "date"), so check `kind` before showing it as the column's format
    date_format: str = ""
    note: str = ""  # why a column is text when it looks like something else
    mixed: bool = False  # mostly one type, but some values don't fit, so kept as text
    mixed_examples: list[str] = field(default_factory=list)  # e.g. ['"N/A" (row 57)']
    mixed_kind: str = ""  # when mixed: what most values are, "number" | "date" | "boolean"


@dataclass
class Dataset:
    dataset_id: int
    name: str
    table_name: str  # the DuckDB table holding the rows, e.g. ds_3
    source_file: str  # e.g. "sales.xlsx › Jan"
    row_count: int
    columns: list[ColumnProfile]
    # JSON: a list of objects inside each row becomes a child dataset, e.g. "orders – items"
    parent_id: int | None = None
    child_path: str = ""
    list_path: str = ""  # JSON: where its rows were, e.g. "data.orders" ("" = top level)

    @property
    def flagged_count(self) -> int:
        return sum(1 for column in self.columns if column.mixed)


class DataStore:
    """One user's data: a private DuckDB database plus the list of loaded datasets."""

    def __init__(self, memory_mb: int | None = None):
        memory_mb = int(memory_mb or conf.get("SESSION_MEMORY_MB"))
        self.connection = duckdb.connect(":memory:")
        self.connection.execute(f"SET memory_limit = '{memory_mb}MB'")
        self.connection.execute("SET temp_directory = ''")  # never spill data to disk
        self.memory_limit_bytes = memory_mb * MB
        # One request at a time per user; DuckDB connections are not shared between threads.
        self.lock = threading.RLock()
        self.datasets: dict[int, Dataset] = {}
        self._next_id = 1
        self.last_seen = time.monotonic()
        self.memory_used_bytes = 0  # updated after each load / remove

    def new_dataset_id(self) -> int:
        dataset_id = self._next_id
        self._next_id += 1
        return dataset_id

    def unique_name(self, wanted: str, ignore_id: int | None = None) -> str:
        """`wanted`, or "wanted (2)" if a dataset already has that name (any capitals)."""
        taken = {d.name.casefold() for d in self.datasets.values() if d.dataset_id != ignore_id}
        name, number = wanted, 2
        while name.casefold() in taken:
            name = f"{wanted} ({number})"
            number += 1
        return name

    def remove_dataset(self, dataset_id: int) -> list[str]:
        """Remove a dataset and its JSON children. Returns the names removed."""
        removed = [d for d in self.datasets.values() if d.parent_id == dataset_id]
        removed.append(self.datasets[dataset_id])
        for dataset in removed:
            self.connection.execute(f'DROP TABLE IF EXISTS "{dataset.table_name}"')
            del self.datasets[dataset.dataset_id]
        self.refresh_memory()
        return [dataset.name for dataset in removed]

    def refresh_memory(self) -> None:
        """Re-measure this database's memory. Call while holding `lock`."""
        try:
            row = self.connection.execute(
                "SELECT coalesce(sum(memory_usage_bytes), 0) FROM duckdb_memory()"
            ).fetchall()[0]
            self.memory_used_bytes = int(row[0])
        except duckdb.Error:
            logger.exception("Could not read DuckDB memory use")

    def close(self) -> None:
        with self.lock:
            self.datasets.clear()
            self.connection.close()


class StoreRegistry:
    """All stores of one app in this process, keyed by a random id kept in the session."""

    def __init__(self, store_class: type[DataStore], session_key: str):
        self.store_class = store_class
        self.session_key = session_key
        self._stores: dict[str, DataStore] = {}
        self._lock = threading.Lock()

    def create(self) -> tuple[str, DataStore]:
        store_id = secrets.token_urlsafe(16)
        store = self.store_class()
        with self._lock:
            self._stores[store_id] = store
        logger.info("Data store %s… created", store_id[:6])
        return store_id, store

    def get(self, store_id: str | None) -> DataStore | None:
        if not store_id:
            return None
        with self._lock:
            store = self._stores.get(store_id)
        if store is not None:
            store.last_seen = time.monotonic()
        return store

    def discard(self, store_id: str | None) -> bool:
        with self._lock:
            store = self._stores.pop(store_id, None) if store_id else None
        if store is None:
            return False
        store.close()
        logger.info("Data store %s… cleared", store_id[:6])
        return True

    def discard_all(self) -> None:
        for store_id in list(self._stores):
            self.discard(store_id)

    def sweep_idle(self) -> int:
        """Delete stores nobody touched for IDLE_CLEAR_MINUTES. Returns how many."""
        limit = conf.get("IDLE_CLEAR_MINUTES") * 60
        now = time.monotonic()
        with self._lock:
            idle = [key for key, store in self._stores.items() if now - store.last_seen > limit]
        for store_id in idle:
            self.discard(store_id)
        return len(idle)

    def total_memory_bytes(self) -> int:
        with self._lock:
            stores = list(self._stores.values())
        return sum(store.memory_used_bytes for store in stores)

    def check_capacity(self) -> None:
        """Refuse new uploads when the memory budget is used up. Raises ServerBusy."""
        self.sweep_idle()
        budget_mb = conf.get("TOTAL_MEMORY_MB") or psutil.virtual_memory().total / MB / 2
        if self.total_memory_bytes() / MB >= budget_mb:
            logger.warning("Upload refused: memory budget of %s MB is full", budget_mb)
            raise ServerBusy(
                "The server is busy (its memory is full). Please try again in a few minutes."
            )

    # ---------- session glue ----------

    def for_request(
        self, request, create: bool = False, keep_notice: bool = False
    ) -> tuple[DataStore | None, bool]:
        """This browser's store, and whether an older one was wiped for being idle.
        `keep_notice`: a page that can't show "your data was cleared" leaves the old id in the
        session, so the next page that can still says it."""
        self.sweep_idle()
        key = self.session_key_for(request)
        store_id = request.session.get(key)
        store = self.get(store_id)
        expired = store_id is not None and store is None
        if expired and not (keep_notice and not create):
            del request.session[key]
        if store is None and create:
            store_id, store = self.create()
            request.session[key] = store_id
        return store, expired

    def session_key_for(self, request) -> str:
        """The session key holding this request's store id. An app with several stores per
        browser (e.g. one per company) overrides it and returns session_key + ":<name>"."""
        return self.session_key

    def clear(self, request) -> bool:
        return self.discard(request.session.pop(self.session_key_for(request), None))

    def clear_all(self, request) -> None:
        """Every store of this browser (all its session keys)."""
        keys = list(request.session.keys())  # a session has no __iter__
        for key in [key for key in keys if key.split(":")[0] == self.session_key]:
            self.discard(request.session.pop(key, None))

    def forget_on_logout(self, sender, request, user, **kwargs):
        """Signal receiver for user_logged_out: wipe that user's data."""
        if request is not None and hasattr(request, "session"):
            self.clear_all(request)

    def __len__(self) -> int:
        return len(self._stores)
