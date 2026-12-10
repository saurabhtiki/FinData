"""Run a rule's SQL safely. Ported from My Insights' sql_check.

Before anything runs, DuckDB's own parser (json_serialize_sql) reads the SQL, and it must be:
  - ONE SELECT (no INSERT, DROP, SET, ATTACH, COPY … and no second statement);
  - reading only the datasets it was given, by name (no files, no other tables). Behind that
    check, the connection itself is locked (lock()): even a trick past it can't open a file;
  - free of table functions (read_csv, glob …) and a few risky functions.
Datasets are reached by name through a WITH block put around the SQL. Named settings are
bound as parameters ($limit → 0), never pasted into the SQL. A timer stops a slow query.
"""

import json
import logging
import re
import threading
import time
from dataclasses import dataclass

import duckdb

logger = logging.getLogger(__name__)

MAX_SQL = 20_000
PARAMETER = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)")
QUOTED = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"")
DENIED_FUNCTIONS = {
    "getenv",
    "read_text",
    "read_blob",
    "glob",
    "current_setting",
    "query",
    "query_table",
    "sql_auto_complete",
}


class SqlRefused(Exception):
    """The SQL can't be run. The message is shown to the user as it is."""


@dataclass
class SqlResult:
    columns: list[str]
    rows: list[tuple]
    seconds: float
    total: int | None = None  # all the rows found; more than len(rows) when cut at max_rows

    def __post_init__(self):
        if self.total is None:
            self.total = len(self.rows)


def _walk(node, found: dict) -> None:
    if isinstance(node, dict):
        kind = node.get("type")
        if kind == "BASE_TABLE":
            found["tables"].append(
                (node.get("catalog_name") or "", node.get("schema_name") or "", node["table_name"])
            )
        elif kind == "TABLE_FUNCTION":
            found["table_functions"].append((node.get("function") or {}).get("function_name", "?"))
        if node.get("class") == "FUNCTION":
            found["functions"].append(str(node.get("function_name", "")).lower())
        for key, value in node.items():
            if key == "cte_map":
                for entry in value.get("map", []):
                    name = entry["key"].casefold()
                    found["ctes"].add(name)
                    # WITH payments AS (SELECT … FROM "Payments"): inside its own body the name
                    # is the dataset, so it is still data to load
                    inner = {"tables": [], "table_functions": [], "functions": [], "ctes": set()}
                    _walk(entry.get("value"), inner)
                    if any(table.casefold() == name for _, _, table in inner["tables"]):
                        found.setdefault("also_data", set()).add(name)
                    found.setdefault("also_data", set()).update(inner.get("also_data", ()))
            _walk(value, found)
    elif isinstance(node, list):
        for value in node:
            _walk(value, found)


def parameters(sql: str) -> list[str]:
    """The $settings the SQL uses, in order of first use: ["months", "pct"]. A "$" inside
    quotes ('Price $USD', "Rate $USD") is text or a column name, not a setting."""
    return list(dict.fromkeys(PARAMETER.findall(QUOTED.sub(" ", sql))))


def lock(connection) -> None:
    """No files, no network, no extensions, and no SET to undo it. Call once the data is in;
    a second call does nothing."""
    if connection.execute("SELECT current_setting('lock_configuration')").fetchone()[0]:
        return
    for setting in (
        "enable_external_access = false",
        "autoinstall_known_extensions = false",
        "autoload_known_extensions = false",
        "lock_configuration = true",
    ):
        connection.execute(f"SET {setting}")


def tables_read(sql: str, connection=None) -> set[str]:
    """The table names the SQL reads (lower case), or an empty set when it can't be read.
    `connection`: a DuckDB to read it with (a new one costs about 60 ms)."""
    if not sql.strip():
        return set()
    if connection is None:
        with duckdb.connect(":memory:") as own:
            lock(own)
            return tables_read(sql, own)
    try:
        parsed = json.loads(connection.execute("SELECT json_serialize_sql(?)", [sql]).fetchone()[0])
    except duckdb.Error:
        return set()
    found = {"tables": [], "table_functions": [], "functions": [], "ctes": set()}
    _walk(parsed.get("statements") or [], found)
    # a WITH block's own name (base, _other …) is not data to load, unless its body reads
    # a dataset of that name
    only_blocks = found["ctes"] - found.get("also_data", set())
    return {table.casefold() for _, _, table in found["tables"]} - only_blocks


def check(connection, sql: str, names) -> None:
    """Refuse anything but one SELECT reading only these dataset names. Raises SqlRefused."""
    if not sql.strip():
        raise SqlRefused("There is no SQL to run.")
    if len(sql) > MAX_SQL:
        raise SqlRefused(f"The SQL is longer than {MAX_SQL:,} characters.")
    try:
        parsed = json.loads(connection.execute("SELECT json_serialize_sql(?)", [sql]).fetchone()[0])
    except duckdb.Error as error:
        logger.info("Rule SQL not parsed: %s", error)
        raise SqlRefused("The SQL could not be read.") from error
    if parsed.get("error"):
        message = parsed.get("error_message", "")
        logger.info("Rule SQL refused by the parser: %s", message)
        if "Only SELECT" in message:
            raise SqlRefused("Only a SELECT is allowed: nothing may be changed or deleted.")
        raise SqlRefused(f"The SQL has a mistake: {message[:300]}")
    statements = parsed.get("statements") or []
    if len(statements) != 1:
        raise SqlRefused("Write one SELECT only (no ; with a second statement).")
    found = {"tables": [], "table_functions": [], "functions": [], "ctes": set()}
    _walk(statements, found)
    if found["table_functions"]:
        name = found["table_functions"][0]
        logger.warning("Rule SQL refused, table function: %s", name)
        raise SqlRefused(f"“{name}(…)” is not allowed: read only the data by its name.")
    denied = sorted(set(found["functions"]) & DENIED_FUNCTIONS)
    if denied:
        logger.warning("Rule SQL refused, function: %s", denied)
        raise SqlRefused(f"The function “{denied[0]}” is not allowed here.")
    allowed = {name.casefold() for name in names} | found["ctes"]
    for catalog, schema, table in found["tables"]:
        if catalog or schema or table.casefold() not in allowed:
            label = ".".join(part for part in (catalog, schema, table) if part)
            logger.info("Rule SQL refused, unknown table: %s", label)
            raise SqlRefused(
                f"The SQL reads “{label}”, which is not this dataset or other data it can read."
            )


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def wrap(sql: str, sources: dict[str, str]) -> str:
    """The SQL with each dataset name defined as a WITH block: {name: its SELECT}."""
    blocks = ",\n".join(f"{quote(name)} AS ({select})" for name, select in sources.items())
    return f"WITH {blocks}\nSELECT * FROM (\n{sql.strip().rstrip(';')}\n) AS result"


def run(
    connection,
    sql: str,
    sources: dict[str, str],
    settings: dict,
    timeout: float,
    max_rows: int | None = None,
):
    """Check, then run the SQL on these datasets. Returns SqlResult. Raises SqlRefused.
    max_rows: keep only the first rows; SqlResult.total still counts them all."""
    lock(connection)
    check(connection, sql, sources)
    used = parameters(sql)
    missing = [name for name in used if name not in settings]
    if missing:
        raise SqlRefused(
            f"The SQL uses ${missing[0]}, but there is no setting called {missing[0]}."
        )
    params = {name: settings[name] for name in used}
    timer = threading.Timer(timeout, connection.interrupt)
    started = time.monotonic()
    timer.start()
    wrapped = wrap(sql, sources)
    total = None
    try:
        cursor = connection.execute(wrapped, params or None)
        columns = [column[0] for column in cursor.description]
        if max_rows is None:
            rows = cursor.fetchall()
        else:
            rows = cursor.fetchmany(max_rows + 1)
            if len(rows) > max_rows:
                rows = rows[:max_rows]
                counted = f"SELECT count(*) FROM (\n{wrapped}\n) AS counted"
                total = connection.execute(counted, params or None).fetchone()[0]
    except duckdb.InterruptException as error:
        logger.info("Rule SQL stopped after %s seconds", timeout)
        raise SqlRefused(
            f"The SQL took longer than {timeout:g} seconds and was stopped. Make it simpler."
        ) from error
    except duckdb.Error as error:
        message = str(error).splitlines()[0][:400]
        logger.info("Rule SQL failed: %s", message)
        raise SqlRefused(f"The SQL did not run: {message}") from error
    finally:
        timer.cancel()
    return SqlResult(columns, rows, time.monotonic() - started, total)
