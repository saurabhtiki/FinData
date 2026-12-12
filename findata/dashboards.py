"""Dashboards of a workspace (Phase 26): HTML plus named SQL queries.

    <script type="text/findata-sql" name="sales_by_month">
      SELECT "Month", SUM("Amount") AS "Total" FROM "Sales" GROUP BY 1 ORDER BY 1
    </script>

Each time a dashboard is opened (or 🔄 Refresh is clicked) its queries run on the workspace's
current version — the tables as Transform shows them, after the steps — through the same locked
DuckDB as Ask AI (ask.chat_store). The rows go into the page as

    window.FINDATA = {"sales_by_month": {"columns": ["Month", "Total"],
                                         "rows": [{"Month": "Jan", "Total": 120000}, …],
                                         "total": 12, "cut": false}}

with Chart.js inline, so the page needs no internet and never reads the data itself. It is shown
in a sandboxed frame (see dashboard_views). A query that breaks later (a column renamed) is named
in a red note; the others still run.

Option 2: the kit (kit_zip) gives someone's own AI agent the schema, sample rows, rules, the
workspace's house style (findata.dashboard_style) and a working example to build the HTML from.

Linked queries (Phase 27), for big tables: <script type="text/findata-sql" name="…" mode="linked">
is not run on open. The page asks for it a page at a time, with its filters as $values:

    const page = await FINDATA.query("invoices", {year: 2025}, {offset: 0, limit: 100});

The frame still has no network: BRIDGE_SCRIPT sends a message to the FinData page around it,
which asks the server (dashboard_views.workspace_dashboard_query). Only a query saved with the
dashboard runs, and the values are bound as parameters, never pasted into the SQL.
"""

import csv
import difflib
import io
import json
import logging
import math
import re
import threading
import zipfile
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from functools import cache
from time import monotonic

import duckdb
import pandas as pd
from django.contrib.staticfiles import finders
from django.template.loader import render_to_string

from . import ask, dashboard_style
from .rules import sqlguard
from .rules.frames import DATE, NUMBER, TEXT, kind_of

logger = logging.getLogger(__name__)

MAX_ROWS = 50_000  # rows kept per query (Q5)
TOTAL_ROWS = 200_000  # rows kept for the whole page
TOTAL_SECONDS = 120  # the whole page's queries; the ones left are noted, not run
MAX_BYTES = 50 * 1024 * 1024  # an uploaded HTML file (Phase 27: was 10 MB)
MAX_QUERIES = 50
MAX_NAME = 100
SAMPLE_ROWS = 500  # rows per table in the kit
FAKE_ROWS = 20  # made-up rows for a table with none yet
QUERY_SECONDS = ask.QUERY_SECONDS
CHART_JS = "findata/vendor/chart-4.6.3.umd.min.js"
LINKED_FROM = 50_000  # a table with more rows: the kit says to use linked queries for it
PAGE_ROWS = 100  # a linked query's page when the page doesn't say
MAX_PAGE = 1_000  # rows per call of a linked query
CSV_ROWS = 1_000_000  # rows in a linked query's full CSV
CSV_SECONDS = 120
MAX_VALUE = 1_000  # characters in one text value, items in one list
RESERVED = {"query", "downloadcsv"}  # FINDATA.query and FINDATA.downloadCsv

# a comment (skipped: an old query kept commented out) or a script block
SCRIPT = re.compile(r"<!--.*?-->|<script\b([^>]*)>(.*?)</script\s*>", re.IGNORECASE | re.DOTALL)
SQL_TYPE = re.compile(r"""(?:^|\s)type\s*=\s*["']?text/findata-sql["']?""", re.IGNORECASE)
LINKED_ATTR = re.compile(r"""(?:^|\s)mode\s*=\s*["']?linked["'\s>]""", re.IGNORECASE)
NAME_ATTR = re.compile(r"""(?:^|\s)name\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.IGNORECASE)
QUERY_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,59}$")
OUTSIDE = re.compile(
    r"""(?:\b(?:src|href|action)\s*=\s*["']?|@import\s+(?:url\()?\s*["']?|\burl\(\s*["']?"""
    r"""|\bfrom\s+["']|\bimport\(\s*["']|\bfetch\(\s*["'])\s*((?:https?:)?//[^\s"'<>)]+)""",
    re.IGNORECASE,
)
UNKNOWN_TABLE = re.compile(r"reads “([^”]+)”")
CANDIDATES = re.compile(r"Candidate bindings:\s*(.+)", re.IGNORECASE)
HEAD = re.compile(r"<head\b[^>]*>", re.IGNORECASE)
HTML_TAG = re.compile(r"<html\b[^>]*>", re.IGNORECASE)
DOCTYPE = re.compile(r"<!doctype\b[^>]*>", re.IGNORECASE)
CODE = re.compile(r"<!--.*?-->|<script\b.*?</script\s*>", re.IGNORECASE | re.DOTALL)


class DashboardProblem(Exception):
    """The dashboard can't be saved or shown. The message is shown as it is."""


# ---------- reading the HTML ----------


def parse_queries(text: str) -> list[dict]:
    """The <script type="text/findata-sql" name="…"> blocks, in order: [{"name", "sql"}], with
    "linked": True for mode="linked". Raises DashboardProblem for none, a bad or repeated
    name, or too many."""
    queries, seen = [], set()
    for found_block in SCRIPT.finditer(text):
        if found_block.group(0).startswith("<!--"):
            continue
        attributes, body = found_block.group(1), found_block.group(2)
        if not SQL_TYPE.search(attributes):
            continue
        found = NAME_ATTR.search(attributes)
        name = next((part for part in found.groups() if part is not None), "") if found else ""
        if not QUERY_NAME.match(name):
            shown = f"“{name}”" if name else "with no name"
            raise DashboardProblem(
                f"A query block is named {shown}. Give each one a name of letters, digits and _, "
                'starting with a letter, e.g. name="sales_by_month".'
            )
        if name.casefold() in RESERVED:
            raise DashboardProblem(
                f"A query can't be named “{name}”: FINDATA.{name} is taken. Pick another name."
            )
        if name.casefold() in seen:
            raise DashboardProblem(f"Two query blocks are named “{name}”. Give each its own name.")
        seen.add(name.casefold())
        query = {"name": name, "sql": body.strip()}
        if LINKED_ATTR.search(attributes + ">"):
            query["linked"] = True
        queries.append(query)
    if not queries:
        raise DashboardProblem(
            'No query found. Put each SQL in <script type="text/findata-sql" name="…">…</script> '
            "(see README-for-your-AI.md in the kit)."
        )
    if len(queries) > MAX_QUERIES:
        raise DashboardProblem(f"Use at most {MAX_QUERIES} queries (this page has {len(queries)}).")
    return queries


def outside_links(text: str) -> list[str]:
    """Web addresses the page tries to load (blocked in the dashboard's frame), at most 5."""
    return list(dict.fromkeys(OUTSIDE.findall(text)))[:5]


# ---------- running the queries ----------


def check(store, queries: list[dict]) -> list[str]:
    """Every query's problem (refused, unknown table or column), with a "Did you mean" where
    one is close. Runs each with LIMIT 0, so it is quick. Empty when all are fine."""
    problems = []
    with store.lock:
        duck, sources = store.ask_duck, dict(getattr(store, "ask_sources", {}))
        for query in queries:
            try:
                sqlguard.check(duck, query["sql"], sources)
                _run_empty(duck, query["sql"], sources)
            except sqlguard.SqlRefused as error:
                problems.append(f"Query “{query['name']}”: {_with_hint(str(error), sources)}")
    if problems:
        logger.info("Dashboard check: %s queries refused", len(problems))
    return problems


def _empty_values(sql: str) -> dict:
    """Every $value the SQL uses, as NULL: what a page that sends no filters gets."""
    return dict.fromkeys(sqlguard.parameters(sql))


def _run_empty(duck, sql: str, sources: dict) -> None:
    timer = threading.Timer(QUERY_SECONDS, duck.interrupt)
    timer.start()
    try:
        duck.execute(
            f"{sqlguard.wrap(sql, sources)}\nLIMIT 0", _empty_values(sql) or None
        ).fetchall()
    except duckdb.InterruptException as error:
        raise sqlguard.SqlRefused(
            f"it took longer than {QUERY_SECONDS:g} seconds and was stopped. Make it simpler."
        ) from error
    except duckdb.Error as error:
        lines = str(error).splitlines()
        message = lines[0][:400]
        found = CANDIDATES.search(str(error))
        if found:
            message += f" Did you mean {found.group(1).strip()[:200]}?"
        raise sqlguard.SqlRefused(f"The SQL did not run: {message}") from error
    finally:
        timer.cancel()


def _with_hint(message: str, sources: dict) -> str:
    found = UNKNOWN_TABLE.search(message)
    if found:
        close = difflib.get_close_matches(found.group(1), list(sources), n=1, cutoff=0.5)
        if close:
            return f"{message} Did you mean “{close[0]}”?"
    return message


def refresh(store, queries: list[dict]) -> tuple[dict, list[str]]:
    """Run every query: ({name: {"columns", "rows", "total", "cut"}}, notes). A query that
    fails is left out of the data and named in the notes (Q8); a cut one is noted (Q5).
    The whole page has a budget too: TOTAL_SECONDS and TOTAL_ROWS across its queries, so one
    dashboard can't hold the server for minutes or build a page of millions of rows."""
    data, notes = {}, []
    started, rows_left = monotonic(), TOTAL_ROWS
    for query in queries:
        name = query["name"]
        if query.get("linked"):  # asked for by the page, a page at a time
            continue
        if monotonic() - started > TOTAL_SECONDS or rows_left <= 0:
            why = f"{TOTAL_SECONDS} seconds" if rows_left > 0 else f"{TOTAL_ROWS:,} rows"
            logger.info("Dashboard query %s not run: the page reached %s", name, why)
            notes.append(f"Query “{name}” was not run: the page already used {why}.")
            continue
        try:
            with store.lock:  # one query at a time on this browser's DuckDB
                result = sqlguard.run(
                    store.ask_duck,
                    query["sql"],
                    getattr(store, "ask_sources", {}),
                    _empty_values(query["sql"]),
                    QUERY_SECONDS,
                    min(MAX_ROWS, rows_left),
                )
        except sqlguard.SqlRefused as error:
            logger.info("Dashboard query %s failed: %s", name, error)
            notes.append(f"Query “{name}” no longer works: {error}")
            continue
        rows_left -= len(result.rows)
        columns = _unique(result.columns)
        data[name] = {
            "columns": columns,
            "rows": [dict(zip(columns, map(_plain, row), strict=False)) for row in result.rows],
            "total": result.total,
            "cut": result.total > len(result.rows),
        }
        if data[name]["cut"]:
            notes.append(f"“{name}”: showing {len(result.rows):,} of {result.total:,} rows.")
    return data, notes


# ---------- linked queries (Phase 27) ----------


def linked_query(queries: list[dict], name) -> dict:
    """The dashboard's linked query of this name. Raises DashboardProblem."""
    for query in queries:
        if query["name"] == name and query.get("linked"):
            return query
    shown = f"“{name}”" if isinstance(name, str) and name else "(no name)"
    raise DashboardProblem(
        f"This dashboard has no linked query {shown}. Only queries saved with the dashboard with "
        'mode="linked" can be asked for.'
    )


def clean_values(sql: str, values) -> dict:
    """The filter values for the $values the SQL uses: text, a number, true/false, empty, or a
    list of these. One the page didn't send is empty (NULL). Raises DashboardProblem."""
    if values is None:
        values = {}
    if not isinstance(values, dict):
        raise DashboardProblem('Send the filter values as an object, e.g. {"year": 2025}.')
    cleaned = {}
    for name in sqlguard.parameters(sql):
        value = values.get(name)
        items = value if isinstance(value, list) else [value]
        if isinstance(value, list) and len(value) > MAX_VALUE:
            raise DashboardProblem(f"${name} has {len(value):,} items; at most {MAX_VALUE:,}.")
        for item in items:
            if item is not None and not isinstance(item, (bool, int, float, str)):
                raise DashboardProblem(
                    f"${name} must be text, a number, true/false, empty, or a list of these."
                )
            if isinstance(item, float) and not math.isfinite(item):
                raise DashboardProblem(f"${name} must be a real number.")
            if isinstance(item, str) and len(item) > MAX_VALUE:
                raise DashboardProblem(
                    f"${name} is too long; keep it under {MAX_VALUE:,} characters."
                )
        cleaned[name] = value
    return cleaned


def _whole_number(value, label: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise DashboardProblem(f"{label} must be a whole number from {low:,} to {high:,}.")
    return value


def _inner(sql: str) -> str:
    return sql.strip().rstrip(";")


def run_linked(store, query: dict, values, page=None) -> dict:
    """One page of a linked query: {"columns", "rows", "total", "offset"}. page:
    {"offset": 0, "limit": 100, "sort": "Amount", "desc": true}, all optional. The values are
    bound as parameters; sort must be one of the result's columns. Raises DashboardProblem."""
    page = page if isinstance(page, dict) else {}
    offset = _whole_number(page.get("offset", 0), "offset", 0, 10**12)
    limit = _whole_number(page.get("limit", PAGE_ROWS), "limit", 1, MAX_PAGE)
    sort, descending = page.get("sort"), bool(page.get("desc"))
    bound = clean_values(query["sql"], values)
    inner = _inner(query["sql"])
    sources = getattr(store, "ask_sources", {})
    if sort is not None and not isinstance(sort, str):
        raise DashboardProblem("sort must be the name of one of the query's columns.")
    # Every page is a new run, so the order must be fixed, else pages repeat or skip rows
    order = "ALL"
    try:
        with store.lock:  # one query at a time on this browser's DuckDB
            duck = store.ask_duck
            if sort is not None:
                columns = _sql_columns(duck, inner, sources, bound)
                if sort not in columns:
                    raise DashboardProblem(
                        f"Sort by one of the query's columns ({', '.join(columns)}); "
                        f"“{sort}” is not one."
                    )
                # ties keep a fixed order too: then by every column, by position
                direction = "DESC" if descending else "ASC"
                positions = ", ".join(str(number) for number in range(1, len(columns) + 1))
                order = f"{sqlguard.quote(sort)} {direction} NULLS LAST, {positions}"
            paged = sqlguard.run(
                duck,
                f"SELECT * FROM (\n{inner}\n) AS q ORDER BY {order} LIMIT {limit} OFFSET {offset}",
                sources,
                bound,
                QUERY_SECONDS,
            )
            counted = sqlguard.run(
                duck,
                f'SELECT count(*) AS "n" FROM (\n{inner}\n) AS q',
                sources,
                bound,
                QUERY_SECONDS,
            )
    except sqlguard.SqlRefused as error:
        logger.info("Linked query %s failed: %s", query["name"], error)
        raise DashboardProblem(f"Query “{query['name']}” did not run: {error}") from error
    columns = _unique(paged.columns)
    return {
        "columns": columns,
        "rows": [dict(zip(columns, map(_plain, row), strict=False)) for row in paged.rows],
        "total": counted.rows[0][0],
        "offset": offset,
    }


def _sql_columns(duck, inner: str, sources: dict, bound: dict) -> list[str]:
    """The result's column names, from a LIMIT 0 run (quick)."""
    sql = f"SELECT * FROM (\n{inner}\n) AS q LIMIT 0"
    return [
        str(column) for column in sqlguard.run(duck, sql, sources, bound, QUERY_SECONDS).columns
    ]


def linked_csv(store, query: dict, values) -> tuple[bytes, int, int]:
    """(UTF-8 CSV with a BOM for Excel, rows in it, rows found) of a linked query with these
    values, up to CSV_ROWS. Written in chunks as the rows come, so the server never holds a
    million rows as a list as well as the file. Raises DashboardProblem."""
    bound = clean_values(query["sql"], values)
    sources = getattr(store, "ask_sources", {})
    out = io.StringIO()
    out.write("\ufeff")
    writer = csv.writer(out)
    kept = total = 0
    try:
        with store.lock:
            duck = store.ask_duck
            sqlguard.lock(duck)
            sqlguard.check(duck, query["sql"], sources)
            wrapped = sqlguard.wrap(query["sql"], sources)
            timer = threading.Timer(CSV_SECONDS, duck.interrupt)
            timer.start()
            try:
                cursor = duck.execute(wrapped, bound or None)
                writer.writerow(_unique(column[0] for column in cursor.description))
                while kept < CSV_ROWS:
                    chunk = cursor.fetchmany(min(10_000, CSV_ROWS - kept))
                    if not chunk:
                        break
                    for row in chunk:
                        writer.writerow(["" if value is None else _plain(value) for value in row])
                    kept += len(chunk)
                total = kept
                if kept == CSV_ROWS:
                    counted = f"SELECT count(*) FROM (\n{wrapped}\n) AS counted"
                    total = duck.execute(counted, bound or None).fetchone()[0]
            except duckdb.InterruptException as error:
                raise sqlguard.SqlRefused(
                    f"it took longer than {CSV_SECONDS} seconds and was stopped."
                ) from error
            except duckdb.Error as error:
                raise sqlguard.SqlRefused(str(error).splitlines()[0][:400]) from error
            finally:
                timer.cancel()
    except sqlguard.SqlRefused as error:
        logger.info("Linked query %s CSV failed: %s", query["name"], error)
        raise DashboardProblem(f"Query “{query['name']}” did not run: {error}") from error
    return out.getvalue().encode("utf-8"), kept, total


def snapshot_linked(store, queries: list[dict]) -> tuple[dict, list[str]]:
    """For the offline snapshot: the first PAGE_ROWS rows of each linked query with no filters,
    and one note that filters and more rows work only inside FinData (Q1)."""
    pages, names = {}, []
    for query in queries:
        if not query.get("linked"):
            continue
        names.append(query["name"])
        try:
            pages[query["name"]] = run_linked(store, query, {}, {"limit": PAGE_ROWS})
        except DashboardProblem as error:
            logger.info("Snapshot of linked query %s skipped: %s", query["name"], error)
    notes = []
    if names:
        shown = ", ".join(f"“{name}”" for name in names)
        notes.append(
            f"This is a saved copy. {shown}: only the first {PAGE_ROWS} rows, without filters. "
            "Filters, more rows and full CSV downloads work only inside FinData."
        )
    return pages, notes


def _unique(columns) -> list[str]:
    """Column names with repeats made unique ("Amount", "Amount 2"), so no column's values are
    lost when a row becomes {column: value}."""
    names, used = [], set()
    for column in map(str, columns):
        name, number = column, 2
        while name.casefold() in used:
            name, number = f"{column} {number}", number + 1
        used.add(name.casefold())
        names.append(name)
    return names


def _plain(value):
    """A DuckDB value as JSON can hold it: numbers, text, dates as 2026-03-31, lists, dicts."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Decimal):
        return float(value) if value.is_finite() else None
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "(binary)"
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return str(value)


# ---------- the page ----------


@cache
def _chart_js() -> str:
    path = finders.find(CHART_JS)
    with open(path, encoding="utf-8") as file:
        return file.read().replace("</script", "<\\/script")


def _script_json(value) -> str:
    """JSON safe inside <script>: no "</script>" or "<!--" can end it early."""
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    for char, escaped in (
        ("<", "\\u003c"),
        (">", "\\u003e"),
        ("&", "\\u0026"),
        ("\u2028", "\\u2028"),
        ("\u2029", "\\u2029"),
    ):
        text = text.replace(char, escaped)
    return text


# Shows the notes as a red bar at the top of the page once it has loaded (a script, so it
# never has to be spliced into the page's own HTML)
NOTES_SCRIPT = """document.addEventListener("DOMContentLoaded", function () {
  var bar = document.createElement("div"), list = document.createElement("ul"),
      hide = document.createElement("button");
  bar.id = "findata-notes"; bar.setAttribute("role", "alert");
  bar.style.cssText = "position:sticky;top:0;z-index:2147483647;margin:0;" +
    "padding:8px 40px 8px 12px;background:#fde8e8;color:#8a1c1c;" +
    "font:13px/1.4 system-ui,sans-serif;border-bottom:1px solid #f5b5b5";
  hide.type = "button"; hide.title = "Hide this note"; hide.textContent = "\\u2715";
  hide.style.cssText = "position:absolute;right:8px;top:6px;border:0;background:none;" +
    "color:inherit;font-size:16px;cursor:pointer";
  hide.onclick = function () { bar.remove(); };
  list.style.cssText = "margin:0;padding-left:18px";
  window.FINDATA_NOTES.forEach(function (note) {
    var item = document.createElement("li"); item.textContent = note; list.appendChild(item);
  });
  bar.append(hide, list); document.body.prepend(bar);
});"""


# Script errors of the page (Phase 29): told to the FinData page around the frame, which shows
# them under ✨ Make with AI's preview with 🔧 Ask AI to fix (the open dashboard ignores them).
ERRORS_SCRIPT = """(function () {
  if (window.parent === window) return;
  var told = 0;
  function tell(message) {
    if (told++ >= 5) return;
    window.parent.postMessage({findata: "error", message: String(message).slice(0, 500)}, "*");
  }
  window.addEventListener("error", function (event) {
    tell(event.message || "Script error");  // no line number: FinData's own scripts come first
  });
  window.addEventListener("unhandledrejection", function (event) {
    var reason = event.reason;
    tell("Unhandled: " + (reason && reason.message ? reason.message : reason));
  });
})();"""


# FINDATA.query and FINDATA.downloadCsv (Phase 27). The frame has no network, so it asks the
# FinData page around it by message; that page checks the message came from its own frame and
# asks the server. In the offline snapshot (FINDATA_OFFLINE) query gives the saved first page.
BRIDGE_SCRIPT = """(function () {
  var waiting = {}, next = 0, offline = window.FINDATA_OFFLINE;
  var token = Math.random().toString(36).slice(2) + Date.now().toString(36);  // this load only
  var inside = window.parent !== window;
  function send(kind, name, values, page) {
    return new Promise(function (resolve, reject) {
      if (offline || !inside) {
        var saved = offline && offline[name];
        if (kind === "query" && saved) {
          var start = (page && page.offset) || 0;
          resolve({columns: saved.columns, rows: start ? [] : saved.rows, total: saved.total,
                   offset: start, offline: true});
        } else {
          reject(new Error("This works only when the dashboard is opened inside FinData."));
        }
        return;
      }
      var id = ++next;
      waiting[id] = {resolve: resolve, reject: reject};
      window.parent.postMessage({findata: kind, id: id, token: token, name: name,
                                 values: values || {}, page: page || {}}, "*");
    });
  }
  window.addEventListener("message", function (event) {
    var reply = event.data;
    if (event.source !== window.parent || !reply || !reply.findataReply ||
        reply.token !== token) return;
    var promise = waiting[reply.id];
    if (!promise) return;
    delete waiting[reply.id];
    if (reply.error) promise.reject(new Error(reply.error)); else promise.resolve(reply.result);
  });
  Object.defineProperty(window.FINDATA, "query", {value: function (name, values, page) {
    return send("query", name, values, page); }});
  Object.defineProperty(window.FINDATA, "downloadCsv", {value: function (name, values) {
    return send("csv", name, values); }});
})();"""


def render(text: str, data: dict, notes: list[str], info: dict, offline=None) -> str:
    """The dashboard's HTML with Chart.js, window.FINDATA (with FINDATA.query and
    FINDATA.downloadCsv), window.FINDATA_INFO and window.FINDATA_NOTES added at the top of
    <head> (before the page's own scripts), and the notes shown as a red bar at the top. The
    added part starts with <meta charset>: the browser looks for it only in the first 1024
    bytes, and Chart.js is 200 KB. offline: the linked queries' saved first pages, for the
    snapshot (snapshot_linked)."""
    added = (
        '<meta charset="utf-8">\n'
        f"<script>{ERRORS_SCRIPT}</script>\n"
        f"<script>{_chart_js()}</script>\n"
        f"<script>window.FINDATA = {_script_json(data)};\n"
        f"window.FINDATA_INFO = {_script_json(info)};\n"
        f"window.FINDATA_NOTES = {_script_json(notes)};\n"
        f"window.FINDATA_OFFLINE = {_script_json(offline)};</script>\n"
        f"<script>{BRIDGE_SCRIPT}</script>\n"
    )
    if notes:
        added += f"<script>{NOTES_SCRIPT}</script>\n"
    for place in (HEAD, HTML_TAG, DOCTYPE):
        found = _outside_code(place, text)
        if found is not None:
            return text[:found] + "\n" + added + text[found:]
    return added + text


def _outside_code(pattern: re.Pattern, text: str) -> int | None:
    """Where the first match of the tag ends, not counting one inside a script or comment."""
    hidden = [span.span() for span in CODE.finditer(text)]
    for found in pattern.finditer(text):
        if not any(start <= found.start() < end for start, end in hidden):
            return found.end()
    return None


# ---------- the kit (Option 2) ----------


def kit_context(store, workspace, company: str = "") -> tuple[dict, dict, dict]:
    """What the kit's README and schema are made from (also the rules the AI in the app gets,
    Phase 29): (context, {table: frame}, {sample path: frame}). Raises DashboardProblem."""
    with store.lock:
        tables = {name: table.frame for name, table in store.result.items()}
    if not tables:
        raise DashboardProblem("This workspace has no tables yet. Load a table first.")
    samples, fake = {}, []
    big = [name for name, frame in tables.items() if len(frame) > LINKED_FROM]
    style = getattr(workspace, "dashboard_style", None) or {}
    for name, frame in tables.items():
        part = _file_part(name)
        base, number = part, 2
        while any(path.startswith(f"sample/{part}.") for path in samples):
            # "Sales 2025" and "Sales-2025" would both be Sales-2025
            part, number = f"{base}-{number}", number + 1
        if len(frame):
            samples[f"sample/{part}.csv"] = frame.head(SAMPLE_ROWS)
        else:
            fake.append(name)
            samples[f"sample/{part}.FAKE.csv"] = _fake_rows(frame)
    context = {
        "workspace": workspace.name,
        "version": getattr(store, "ask_version", ""),
        "schema": ask.describe(store),
        "notes": (workspace.ai_notes or "").strip(),
        "tables": list(tables),
        "fake": fake,
        "samples": list(samples),
        "max_rows": MAX_ROWS,
        "sample_rows": SAMPLE_ROWS,
        "max_mb": MAX_BYTES // (1024 * 1024),
        "linked_from": LINKED_FROM,
        "max_page": MAX_PAGE,
        "csv_rows": CSV_ROWS,
        "big": big,
        "style": dashboard_style.rules(style, company),
    }
    return context, tables, samples


def kit_zip(store, workspace, company: str = "") -> bytes:
    """schema.md, sample/<table>.csv (or <table>.FAKE.csv), README-for-your-AI.md (with the
    workspace's house style), a working example-dashboard.html made from the workspace's own
    first table, and the logo when the style has one."""
    context, tables, samples = kit_context(store, workspace, company)
    style = getattr(workspace, "dashboard_style", None) or {}
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as kit:
        kit.writestr("schema.md", render_to_string("findata/dashboard_kit/schema.md", context))
        kit.writestr(
            "README-for-your-AI.md", render_to_string("findata/dashboard_kit/README.md", context)
        )
        kit.writestr("example-dashboard.html", example_html(tables))
        logo = dashboard_style.logo_bytes(style)
        if logo:
            kit.writestr(*logo)
            kit.writestr("logo-data-url.txt", dashboard_style.logo_data_url(style))
        for path, frame in samples.items():
            out = io.StringIO()
            frame.to_csv(out, index=False, quoting=csv.QUOTE_MINIMAL, date_format="%Y-%m-%d")
            kit.writestr(path, out.getvalue())
    logger.info("Dashboard kit of workspace %s made (%s tables)", workspace.pk, len(tables))
    return buffer.getvalue()


def _file_part(name: str) -> str:
    kept = "".join(char if char.isalnum() else "-" for char in str(name))
    return "-".join(part for part in kept.split("-") if part)[:60] or "table"


def _fake_rows(frame: pd.DataFrame) -> pd.DataFrame:
    """FAKE_ROWS made-up rows for an empty table, from its column types, marked FAKE."""
    rows = {}
    for position, column in enumerate(frame.columns):
        kind = kind_of(frame.iloc[:, position])
        if kind == NUMBER:
            rows[str(column)] = [round(1000 + number * 125.5, 2) for number in range(FAKE_ROWS)]
        elif kind == DATE:
            rows[str(column)] = [
                (date(2026, 1, 1) + timedelta(days=number * 7)).isoformat()
                for number in range(FAKE_ROWS)
            ]
        elif kind == TEXT:
            rows[str(column)] = [f"FAKE {column} {number % 5 + 1}" for number in range(FAKE_ROWS)]
        else:
            rows[str(column)] = [number % 2 == 0 for number in range(FAKE_ROWS)]
    return pd.DataFrame(rows)


def example_html(tables: dict[str, pd.DataFrame]) -> str:
    """A small working dashboard on the first table: a filter, 2 cards, a bar chart, a table.
    When the table has more than LINKED_FROM rows its detail table is a linked query."""
    name, frame = next(iter(tables.items()))
    kinds = [
        (str(column), kind_of(frame.iloc[:, index])) for index, column in enumerate(frame.columns)
    ]
    group = next((column for column, kind in kinds if kind == TEXT), None)
    amount = next((column for column, kind in kinds if kind == NUMBER), None)
    quoted = sqlguard.quote
    group_sql = quoted(group) if group else "'All'"
    total_sql = f', ROUND(SUM({quoted(amount)}), 2) AS "Total"' if amount else ""
    summary = (
        f'SELECT {group_sql} AS "Group", COUNT(*) AS "Rows"{total_sql}\n'
        f"  FROM {quoted(name)} GROUP BY 1 ORDER BY 2 DESC LIMIT 50"
    )
    linked = len(frame) > LINKED_FROM
    if linked and group:  # a big table: the server filters it, a page at a time
        detail = (
            f"SELECT * FROM {quoted(name)}\n"
            f"  WHERE ($group IS NULL OR CAST({group_sql} AS VARCHAR) = $group)"
        )
    else:
        detail = f"SELECT * FROM {quoted(name)}"  # all rows (up to MAX_ROWS), for the drill-down
    return render_to_string(
        "findata/dashboard_kit/example-dashboard.html",
        {
            "linked": linked,
            "table": name,
            "summary_sql": summary,
            "detail_sql": detail,
            "settings_json": _script_json(
                {"table": name, "group": group, "amount": amount and "Total"}
            ),
        },
    )
