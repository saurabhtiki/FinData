"""Read rows from a database, read-only: an uploaded SQLite file, or a live PostgreSQL / MySQL
server. Moved from My Insights (db_connect / db_loading) so other apps can share it.

    limits = Limits(connect_seconds=10, query_seconds=60, max_rows=500_000)
    with reading(server, limits) as reader:          # a live server
        tables = reader.tables()                     # [Table("orders", "table", 1200, ...)]
        headers, rows = reader.rows("SELECT * FROM orders")
    with open_sqlite(path, limits) as reader:        # an uploaded .db file
        headers, rows = reader.rows(reader.tables()[0].select)

- Rows come as the database's own Python values (Decimal, date, int, str …), in batches.
  `rows` stops with UploadRejected past `max_rows`.
- Every read runs in a READ ONLY transaction (a SQLite file is opened read-only) with a time
  limit, so nothing can be changed, even by a hand-written query.
- Drivers are optional: psycopg (always installed with FinData) and PyMySQL (findata[mysql]).
- Nothing is kept open, and the password is never logged (Server's repr hides it).
- The caller decides the limits and which hosts are allowed (no settings are read here).
"""

import itertools
import logging
import os
import re
import sqlite3
import ssl
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from .loading import UploadRejected

logger = logging.getLogger(__name__)

FETCH_ROWS = 5_000
MAX_QUERY_CHARS = 20_000
SQLITE_HEADER = b"SQLite format 3\x00"
_cursor_numbers = itertools.count(1)


@dataclass
class Server:
    """A Postgres / MySQL server to read from. `repr` hides the password."""

    kind: str  # "postgres" | "mysql"
    host: str
    port: int
    database: str
    user: str
    password: str = field(default="", repr=False)
    require_ssl: bool = False

    @property
    def label(self) -> str:
        """e.g. erp on 192.168.1.20"""
        return f"{self.database} on {self.host}"


@dataclass
class Limits:
    connect_seconds: int = 10
    query_seconds: int = 60
    max_rows: int = 500_000
    allow_servers: bool = True  # False: live servers are refused (SQLite files still work)
    allowed_hosts: tuple[str, ...] = ()  # () = any host


@dataclass
class Link:
    """A foreign key: `columns` of this table point to `target_columns` of `target`.
    target_columns may be [] when a SQLite key names no columns (it means the target's key)."""

    columns: list[str]
    target: str  # the target table's name as Table.name shows it, e.g. "parties"
    target_columns: list[str]


@dataclass
class Table:
    """A table or view in a database's pick list."""

    name: str  # as shown, e.g. "orders" or "sales.orders"
    kind: str  # "table" | "view"
    row_count: int | None  # None = not known (a server's view, or never analysed)
    columns: list[str] = field(default_factory=list)
    select: str = ""  # the SQL that reads it, e.g. SELECT * FROM "sales"."orders"
    estimated: bool = False  # True: row_count is the server's estimate
    primary_key: list[str] = field(default_factory=list)  # [] = none (or not readable)
    links: list[Link] = field(default_factory=list)  # its foreign keys


Keys = dict[str, tuple[list[str], list[Link]]]  # table name → (primary key, links)


def _add_keys(tables: list[Table], keys: Keys) -> None:
    for table in tables:
        if table.name in keys:
            table.primary_key, table.links = keys[table.name]


def _first_line(error) -> str:
    return (str(error).strip().splitlines() or ["unknown error"])[0][:300]


def _display(schema: str, table: str, default_schema: str) -> str:
    """orders in the default schema; sales.orders elsewhere."""
    return table if schema == default_schema else f"{schema}.{table}"


def _too_long(limits: Limits) -> str:
    return (
        f"It ran longer than {limits.query_seconds} seconds and was stopped. "
        "Read fewer rows, e.g. add a WHERE."
    )


class Postgres:
    kind, title, extra, default_port = "postgres", "PostgreSQL", "postgres", 5432

    def load(self):
        import psycopg

        self.driver = psycopg
        self.errors = (psycopg.Error,)

    def quote(self, name: str) -> str:
        return '"' + name.replace('"', '""') + '"'

    def connect(self, server: Server, limits: Limits):
        connection = self.driver.connect(
            host=server.host,
            port=server.port,
            dbname=server.database,
            user=server.user,
            password=server.password,
            connect_timeout=limits.connect_seconds,
            sslmode="require" if server.require_ssl else "prefer",
            application_name="data-core",
            passfile=os.devnull,  # never a password from this machine's own ~/.pgpass
        )
        try:
            connection.read_only = True  # every transaction is READ ONLY
            milliseconds = str(int(limits.query_seconds) * 1000)
            connection.execute("SELECT set_config('statement_timeout', %s, false)", [milliseconds])
        except BaseException:
            connection.close()
            raise
        return connection

    def stream(self, connection, select: str):
        cursor = connection.cursor(name=f"findata_core_{next(_cursor_numbers)}")
        cursor.execute(select)  # a server-side cursor: rows come in batches
        return cursor

    def tables(self, connection, server: Server) -> list[Table]:
        rows = connection.execute(
            "SELECT n.nspname, c.relname, c.relkind, c.reltuples::bigint, "
            "array(SELECT a.attname::text FROM pg_attribute a WHERE a.attrelid = c.oid "
            "AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum) "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f') AND NOT c.relispartition "
            "AND n.nspname <> 'information_schema' AND n.nspname NOT LIKE 'pg\\_%' "
            "AND has_schema_privilege(n.oid, 'USAGE') AND has_table_privilege(c.oid, 'SELECT') "
            "ORDER BY n.nspname <> 'public', n.nspname, c.relname"
        ).fetchall()
        tables = []
        for schema, name, relkind, estimate, columns in rows:
            is_view = relkind in ("v", "m")
            tables.append(
                Table(
                    _display(schema, name, "public"),
                    "view" if is_view else "table",
                    None if is_view or estimate < 0 else estimate,  # -1 = never analysed
                    list(columns),
                    f"SELECT * FROM {self.quote(schema)}.{self.quote(name)}",
                    estimated=True,
                )
            )
        return tables

    def keys(self, connection, server: Server) -> Keys:
        def names(key: str, table: str) -> str:  # a key's column names, in the key's order
            return (
                f"array(SELECT a.attname::text FROM unnest(con.{key}) WITH ORDINALITY k(num, pos) "
                f"JOIN pg_attribute a ON a.attrelid = con.{table} AND a.attnum = k.num "
                "ORDER BY k.pos)"
            )

        with connection.transaction():  # a savepoint: a refusal here leaves the reading working
            rows = connection.execute(
                "SELECT n.nspname, c.relname, con.contype, "
                f"{names('conkey', 'conrelid')}, fn.nspname, fc.relname, "
                f"{names('confkey', 'confrelid')} "
                "FROM pg_constraint con JOIN pg_class c ON c.oid = con.conrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "LEFT JOIN pg_class fc ON fc.oid = con.confrelid "
                "LEFT JOIN pg_namespace fn ON fn.oid = fc.relnamespace "
                "WHERE con.contype IN ('p', 'f') AND n.nspname <> 'information_schema' "
                "AND n.nspname NOT LIKE 'pg\\_%' ORDER BY con.conname"
            ).fetchall()
        found: Keys = {}
        for schema, name, kind, columns, target_schema, target, target_columns in rows:
            primary_key, links = found.setdefault(_display(schema, name, "public"), ([], []))
            if kind == "p":
                primary_key.extend(columns)
            else:
                target_name = _display(target_schema, target, "public")
                links.append(Link(list(columns), target_name, list(target_columns)))
        return found

    def message(self, error, server: Server, limits: Limits) -> str:
        errors = self.driver.errors
        text = str(error)
        lowered = text.lower()
        if isinstance(error, errors.QueryCanceled):
            return _too_long(limits)
        if isinstance(error, errors.ReadOnlySqlTransaction):
            return "Only reading is allowed here: this query tries to change data."
        if isinstance(error, errors.InsufficientPrivilege):
            return f"The user “{server.user}” may not read this (permission denied)."
        if "password authentication failed" in lowered or (
            "role" in lowered and "does not exist" in lowered
        ):
            return "The user name or password is wrong."
        if "database" in lowered and "does not exist" in lowered:
            return f"There is no database “{server.database}” on this server."
        if "pg_hba.conf" in lowered:
            return (
                "The server does not let this user connect from here (its pg_hba.conf rules). "
                "Ask the database admin, or try ticking Require SSL."
            )
        if "server does not support ssl" in lowered:
            return "This server does not support SSL. Untick Require SSL."
        return (
            _network_message(lowered, server, limits) or f"The database said: {_first_line(text)}"
        )


class MySql:
    kind, title, extra, default_port = "mysql", "MySQL", "mysql", 3306
    SYSTEM = "('mysql', 'information_schema', 'performance_schema', 'sys')"

    def load(self):
        import pymysql
        import pymysql.cursors

        self.driver = pymysql
        self.errors = (pymysql.Error,)

    def quote(self, name: str) -> str:
        return "`" + name.replace("`", "``") + "`"

    def connect(self, server: Server, limits: Limits):
        context = None
        if server.require_ssl:  # encrypted, without checking the certificate (like Postgres)
            context = ssl.create_default_context()
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        connection = self.driver.connect(
            host=server.host,
            port=server.port,
            user=server.user,
            password=server.password,
            database=server.database,
            charset="utf8mb4",
            connect_timeout=limits.connect_seconds,
            read_timeout=limits.query_seconds,
            ssl=context,
        )
        seconds = int(limits.query_seconds)
        try:
            with connection.cursor() as cursor:
                for setting in (
                    f"SET SESSION max_execution_time = {seconds * 1000}",  # MySQL
                    f"SET SESSION max_statement_time = {seconds}",  # MariaDB
                ):
                    try:
                        cursor.execute(setting)
                    except self.driver.Error:
                        pass  # the other kind of server: this setting is not known there
                cursor.execute("START TRANSACTION READ ONLY")
        except BaseException:
            connection.close()
            raise
        return connection

    def _all(self, connection, query: str) -> list[tuple]:
        with connection.cursor() as cursor:
            cursor.execute(query)
            return list(cursor.fetchall())

    def stream(self, connection, select: str):
        cursor = connection.cursor(self.driver.cursors.SSCursor)  # rows come in batches
        cursor.execute(select)
        return cursor

    def tables(self, connection, server: Server) -> list[Table]:
        columns: dict[tuple[str, str], list[str]] = {}
        for schema, table, column in self._all(
            connection,
            "SELECT table_schema, table_name, column_name FROM information_schema.columns "
            f"WHERE table_schema NOT IN {self.SYSTEM} "
            "ORDER BY table_schema, table_name, ordinal_position",
        ):
            columns.setdefault((schema, table), []).append(column)
        tables = []
        for schema, name, table_type, estimate in self._all(
            connection,
            "SELECT table_schema, table_name, table_type, table_rows "
            f"FROM information_schema.tables WHERE table_schema NOT IN {self.SYSTEM} "
            "ORDER BY table_schema <> DATABASE(), table_schema, table_name",
        ):
            is_view = "VIEW" in table_type
            tables.append(
                Table(
                    _display(schema, name, server.database),
                    "view" if is_view else "table",
                    None if is_view or estimate is None else int(estimate),
                    columns.get((schema, name), []),
                    f"SELECT * FROM {self.quote(schema)}.{self.quote(name)}",
                    estimated=True,
                )
            )
        return tables

    def keys(self, connection, server: Server) -> Keys:
        rows = self._all(
            connection,
            "SELECT table_schema, table_name, constraint_name, column_name, "
            "referenced_table_schema, referenced_table_name, referenced_column_name "
            f"FROM information_schema.key_column_usage WHERE table_schema NOT IN {self.SYSTEM} "
            "AND (constraint_name = 'PRIMARY' OR referenced_table_name IS NOT NULL) "
            "ORDER BY table_schema, table_name, constraint_name, ordinal_position",
        )
        found: Keys = {}
        links_by_name: dict[tuple, Link] = {}
        for schema, name, constraint, column, target_schema, target, target_column in rows:
            table_name = _display(schema, name, server.database)
            primary_key, links = found.setdefault(table_name, ([], []))
            if target is None:  # the PRIMARY key
                primary_key.append(column)
                continue
            link = links_by_name.get((table_name, constraint))
            if link is None:
                link = Link([], _display(target_schema, target, server.database), [])
                links_by_name[(table_name, constraint)] = link
                links.append(link)
            link.columns.append(column)
            link.target_columns.append(target_column)
        return found

    def message(self, error, server: Server, limits: Limits) -> str:
        code = error.args[0] if error.args and isinstance(error.args[0], int) else None
        text = str(error.args[1]) if len(error.args) > 1 else str(error)
        known = {
            1045: "The user name or password is wrong.",
            1044: f"The user “{server.user}” may not open the database “{server.database}”.",
            1049: f"There is no database “{server.database}” on this server.",
            1142: f"The user “{server.user}” may not read this (permission denied).",
            1792: "Only reading is allowed here: this query tries to change data.",
            3024: _too_long(limits),
            1969: _too_long(limits),
            3159: "This server only accepts encrypted connections. Tick Require SSL.",
        }
        if code in known:
            return known[code]
        if code in (2003, 2013, 2006):
            return _network_message(text.lower(), server, limits) or (
                f"The connection to {server.host} was lost or took longer than "
                f"{limits.query_seconds} seconds."
            )
        return f"The database said: {_first_line(text)}"


def _network_message(lowered: str, server: Server, limits: Limits) -> str:
    """The usual "can't reach it" problems, in plain words ("" when it is none of them)."""
    if any(
        hint in lowered
        for hint in (
            "could not translate host",
            "name or service not known",
            "getaddrinfo",
            "nodename nor servname",
            "no such host",
            "unknown host",
        )
    ):
        return f"The server “{server.host}” could not be found. Check the host name."
    if "refused" in lowered:
        return (
            f"Nothing answered at {server.host}, port {server.port}. "
            "Check the port and that the database server is running."
        )
    if "timeout" in lowered or "timed out" in lowered:
        return (
            f"{server.host} did not answer within {limits.connect_seconds} seconds. "
            "Check the host, the port and the firewall."
        )
    return ""


DIALECTS = {"postgres": Postgres(), "mysql": MySql()}
KINDS = {kind: dialect.title for kind, dialect in DIALECTS.items()}


def check_server(server: Server, limits: Limits) -> None:
    """Field and safety checks before anything is sent. Raises UploadRejected."""
    if not limits.allow_servers:
        raise UploadRejected("Connecting to a database server is switched off on this site.")
    if server.kind not in DIALECTS:
        raise UploadRejected("Choose PostgreSQL or MySQL.")
    host = server.host
    # Only a plain name or IP: no socket path (/var/run/postgresql) or host list (a,b), which
    # could reach this machine's own database without a password.
    if not host or any(character.isspace() or character in "/\\,=@" for character in host):
        raise UploadRejected("Type the server's host name or IP, e.g. 192.168.1.20 or erp.local.")
    if not 0 < server.port < 65536:
        raise UploadRejected("The port must be a number, e.g. 5432 for PostgreSQL, 3306 for MySQL.")
    if not server.database:
        raise UploadRejected("Type the database name, e.g. erp.")
    if not server.user:
        raise UploadRejected("Type the database user, e.g. report.")
    allowed = {name.casefold() for name in limits.allowed_hosts}
    if allowed and host.casefold() not in allowed:
        raise UploadRejected(
            f"The server “{host}” is not on this site's list of allowed databases. "
            "Ask the admin to add it to DB_ALLOWED_HOSTS."
        )


def _dialect_for(server: Server, limits: Limits):
    check_server(server, limits)
    if not server.password:  # an empty one may let the driver use this machine's own login
        raise UploadRejected("Type the user's password.")
    dialect = DIALECTS[server.kind]
    try:
        dialect.load()
    except ImportError as error:
        logger.warning("%s driver missing: %s", dialect.title, error)
        raise UploadRejected(
            f"{dialect.title} support is not installed on this site. Ask the admin to run: "
            f'uv add "findata[{dialect.extra}]"'
        ) from error
    return dialect


def _batches(cursor, before_fetch=None) -> Iterator[list]:
    """Rows in batches, then the cursor is closed. `before_fetch` runs before each fetch."""
    try:
        while True:
            if before_fetch:
                before_fetch()
            batch = cursor.fetchmany(FETCH_ROWS)
            if not batch:
                break
            yield batch
    finally:
        cursor.close()


def _limited(batches, limits: Limits, hint: str) -> Iterator[tuple]:
    """Rows one by one; UploadRejected past max_rows. Closes the cursor at the end."""
    count = 0
    try:
        for batch in batches:
            for row in batch:
                count += 1
                if count > limits.max_rows:
                    raise UploadRejected(
                        f"It has more than {limits.max_rows:,} rows (the limit).{hint}"
                    )
                yield tuple(row)
    finally:
        batches.close()


def _check_headers(headers: list[str]) -> list[str]:
    if not headers:
        raise UploadRejected("The result has no columns.")
    seen: set[str] = set()
    for header in headers:
        if header.casefold() in seen:
            raise UploadRejected(
                f"Two columns are both called “{header}”. Give them different names in the "
                f"query, e.g. SELECT a.{header}, b.{header} AS other_{header}."
            )
        seen.add(header.casefold())
    return headers


class ServerReader:
    """One open, read-only connection to a live server."""

    hint = " Use your own query with a WHERE to read fewer rows."

    def __init__(self, dialect, connection, server: Server, limits: Limits):
        self.dialect, self.connection, self.server, self.limits = (
            dialect,
            connection,
            server,
            limits,
        )
        self.errors = dialect.errors

    def message(self, error) -> str:
        return self.dialect.message(error, self.server, self.limits)

    def tables(self) -> list[Table]:
        """The pick list, with each table's primary key and links where the server shows them."""
        try:
            tables = self.dialect.tables(self.connection, self.server)
        except self.errors as error:
            logger.info("Listing tables on %s failed: %s", self.server.label, error)
            raise UploadRejected(self.message(error)) from error
        try:
            _add_keys(tables, self.dialect.keys(self.connection, self.server))
        except self.errors as error:  # e.g. no rights to see the keys: the tables still work
            logger.warning("Reading the keys on %s failed: %s", self.server.label, error)
        return tables

    def rows(self, select: str) -> tuple[list[str], Iterator[tuple]]:
        """(headers, rows). Read the rows inside the `with reading(...)` block."""
        try:
            cursor = self.dialect.stream(self.connection, select)
            headers = _check_headers([column[0] for column in cursor.description or []])
        except self.errors as error:
            logger.info("Query on %s failed: %s", self.server.label, error)
            raise UploadRejected(self.message(error)) from error
        return headers, self._guarded(_limited(_batches(cursor), self.limits, self.hint))

    def _guarded(self, rows):
        try:
            yield from rows
        except self.errors as error:
            logger.info("Reading from %s failed: %s", self.server.label, error)
            raise UploadRejected(self.message(error)) from error


@contextmanager
def reading(server: Server, limits: Limits):
    """Connect (read-only) and close again. Problems become UploadRejected."""
    dialect = _dialect_for(server, limits)
    try:
        connection = dialect.connect(server, limits)
    except dialect.errors as error:
        logger.info("Could not connect to %s (%s): %s", server.label, dialect.title, error)
        raise UploadRejected(dialect.message(error, server, limits)) from error
    try:
        yield ServerReader(dialect, connection, server, limits)
    finally:
        try:
            connection.close()
        except dialect.errors as error:
            logger.info("Closing %s failed: %s", server.label, error)


def list_tables(server: Server, limits: Limits) -> list[Table]:
    """The tables and views the user may read, with the server's row estimates."""
    with reading(server, limits) as reader:
        tables = reader.tables()
    if not tables:
        raise UploadRejected(
            f"No tables found that the user “{server.user}” may read in “{server.database}”."
        )
    return tables


_FIRST_WORD = re.compile(r"(?:\s+|--[^\n]*(?:\n|$)|/\*.*?\*/|\()*(\w+)", re.DOTALL)


def check_select(query: str) -> str:
    """One SELECT (or WITH … SELECT) only, checked before it is sent. The read-only
    transaction is the real guard; this gives a clear message early."""
    text = query.strip().rstrip(";").strip()
    if not text:
        raise UploadRejected("Write a query, e.g. SELECT * FROM orders WHERE city = 'Pune'.")
    if len(text) > MAX_QUERY_CHARS:
        raise UploadRejected(f"The query is longer than {MAX_QUERY_CHARS:,} characters.")
    if ";" in text:
        raise UploadRejected("Write one query only (no ; between two queries).")
    first = _FIRST_WORD.match(text)
    if not first or first.group(1).lower() not in ("select", "with"):
        raise UploadRejected(
            "Only a SELECT query can run here (it may start with WITH). It can't change data."
        )
    return text


# ---------- an uploaded SQLite file ----------


def is_sqlite(start: bytes) -> bool:
    return start[: len(SQLITE_HEADER)] == SQLITE_HEADER


def quote_sqlite(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


class SqliteReader:
    """A SQLite file opened read-only (see `open_sqlite`)."""

    hint = " Use your own query with a WHERE to read fewer rows."

    def __init__(self, connection, limits: Limits):
        self.connection, self.limits = connection, limits
        self.deadline = 0.0

    def _arm(self) -> None:
        self.deadline = time.monotonic() + self.limits.query_seconds

    def _message(self, error) -> str:
        if "interrupted" in str(error).lower():
            return _too_long(self.limits)
        if "readonly" in str(error).lower() or "read-only" in str(error).lower():
            return "Only reading is allowed here: this query tries to change data."
        return f"The database file said: {_first_line(error)}"

    def tables(self) -> list[Table]:
        self._arm()
        try:
            names = self.connection.execute(
                "SELECT name, type FROM sqlite_master WHERE type IN ('table', 'view') "
                "AND name NOT LIKE 'sqlite_%' ORDER BY type, name"
            ).fetchall()
        except sqlite3.DatabaseError as error:
            logger.warning("Unreadable SQLite file: %s", error)
            raise UploadRejected(
                "The database file could not be read. It may be damaged or encrypted."
            ) from error
        tables = []
        for name, kind in names:
            select = f"SELECT * FROM {quote_sqlite(name)}"
            try:
                cursor = self.connection.execute(f"{select} LIMIT 0")
                columns = [column[0] for column in cursor.description]
                count = self.connection.execute(f"SELECT count(*) FROM {quote_sqlite(name)}")
                row_count = count.fetchone()[0]
            except sqlite3.DatabaseError as error:  # e.g. a view on a missing table
                logger.info("Skipped %s %s: %s", kind, name, error)
                continue
            table = Table(name, kind, row_count, columns, select)
            if kind == "table":
                self._add_keys(table)
            tables.append(table)
        return tables

    def _add_keys(self, table: Table) -> None:
        quoted = quote_sqlite(table.name)
        try:
            info = self.connection.execute(f"PRAGMA table_info({quoted})").fetchall()
            foreign = self.connection.execute(f"PRAGMA foreign_key_list({quoted})").fetchall()
        except sqlite3.DatabaseError as error:
            logger.warning("Reading the keys of %s failed: %s", table.name, error)
            return
        # table_info: cid, name, type, notnull, default, pk (1, 2 … = its place in the key)
        in_key = sorted((row for row in info if row[5]), key=lambda row: row[5])
        table.primary_key = [row[1] for row in in_key]
        links: dict[int, Link] = {}
        for key_id, _, target, column, target_column, *_ in foreign:  # id, seq, table, from, to
            link = links.setdefault(key_id, Link([], target, []))
            link.columns.append(column)
            if target_column is not None:
                link.target_columns.append(target_column)
        table.links = list(links.values())

    def rows(self, select: str) -> tuple[list[str], Iterator[tuple]]:
        self._arm()
        try:
            cursor = self.connection.execute(select)
            headers = _check_headers([column[0] for column in cursor.description or []])
        except sqlite3.DatabaseError as error:
            logger.info("SQLite query failed: %s", error)
            raise UploadRejected(self._message(error)) from error
        # The time limit is for SQLite's own work: it starts again at each fetch, so time the
        # caller spends on the rows in between doesn't count.
        batches = _batches(cursor, before_fetch=self._arm)
        return headers, self._guarded(_limited(batches, self.limits, self.hint))

    def _guarded(self, rows):
        try:
            yield from rows
        except sqlite3.DatabaseError as error:
            logger.info("Reading the SQLite file failed: %s", error)
            raise UploadRejected(self._message(error)) from error


@contextmanager
def open_sqlite(path: Path, limits: Limits):
    """Open a SQLite file read-only, with the query time limit. Raises UploadRejected."""
    path = Path(path)
    with path.open("rb") as handle:
        if not is_sqlite(handle.read(len(SQLITE_HEADER))):
            raise UploadRejected(
                "This is not a SQLite database file. Only SQLite (.db, .sqlite, .sqlite3) "
                "is supported."
            )
    try:
        connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    except sqlite3.DatabaseError as error:
        logger.warning("Could not open SQLite file %s: %s", path, error)
        raise UploadRejected("The database file could not be opened.") from error
    try:
        connection.execute("PRAGMA query_only = ON")
        reader = SqliteReader(connection, limits)
        # Checked every 10,000 steps: past the deadline the query is interrupted.
        connection.set_progress_handler(lambda: time.monotonic() > reader.deadline, 10_000)
        yield reader
    finally:
        connection.close()
