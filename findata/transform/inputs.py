"""Where each input table came from, so a recipe can read next month's data the same way.

Every uploaded table keeps an `input_source` (a plain dict, saved in the recipe's `tables`):

    file:     {"type": "file", "file_name": "sales.xlsx", "part": "Data", "header_row": 4,
               "skip_bottom": 1, "odd_values": {"Amount": "blank"}}
    sqlite:   {"type": "sqlite", "file_name": "shop.sqlite", "select": "SELECT …", "table": "orders",
               "odd_values": {}}
    database: {"type": "database", "kind": "postgres", "host": "db1", "port": 5432,
               "database": "erp", "user": "report", "password": "…", "require_ssl": False,
               "select": "SELECT …", "table": "public.orders", "odd_values": {}}
    api:      {"type": "api", "url": "https://…", "method": "GET", "headers": "Name: value",
               "body": "", "rows_at": "", "part": "", "odd_values": {}}
    company:  {"type": "company", "dataset": "Payments", "odd_values": {}}  (company_data.py;
              + "dates", + "filters": [{"column", "op", "values"}] when picked)
              ("dates": "month_ends" when only some As-of dates of a periodic report are read)
              or {"type": "company", "select": "SELECT … FROM Payments", "odd_values": {}}

`part` is the Excel sheet or the JSON list ("" for a CSV or a single list). `odd_values` holds
the choice made for each column that had values not fitting its type ("blank", "zero" or
"keep"; columns left as text are "keep"). A column with odd values and no choice is new.

A host (My Insights) replays a recipe without the page:

    result = read_inputs(store, recipe, {"sales.xlsx": ("sales_dec.xlsx", data)}, request)
    tables = run_recipe_tables(recipe, result.tables)       # unless result.problems

Secrets (the password, key-like headers / address / body parts) are kept unless the recipe
goes through `blank_secrets` (Transform Data's own download, RECIPE_KEEP_SECRETS off).
"""

import copy
import json
import logging
import re
from dataclasses import dataclass, field
from urllib.parse import quote_plus, unquote_plus, urlsplit, urlunsplit

import pandas as pd

from findata.core.api_fetch import ApiRequest, fetch_json, parse_headers, safe_url
from findata.core.databases import Server, check_select, check_server, reading
from findata.core.fixes import FixRejected, convert_column
from findata.core.frames import dataset_frame
from findata.core.loading import (
    CSV_TYPES,
    EXCEL_TYPES,
    UploadRejected,
    load_file,
    load_rows,
    preview_file,
)
from findata.periods import DATE_PICKS

from . import conf

logger = logging.getLogger(__name__)

FILE_TYPES = ("file", "sqlite")  # the user gives the file again
KEY_LIKE = re.compile(r"key|token|secret|pass|sig|auth|access|credential", re.IGNORECASE)
HEADER_SEARCH_ROWS = 20  # a moved header is looked for in this many first rows


class InputFailed(Exception):
    """An input can't be read at all (file missing, server down …). Shown as it is."""


@dataclass
class ReadInputs:
    """Next month's input tables, read like last month's.

    tables: recipe table name → pandas table. sources: the same names → the source to keep
    (a header found on another row, new odd values marked "keep"). problems: why the steps
    should not run silently, e.g. "sales: Region has values that don't fit (N/A)". With
    problems the tables are still given, so the host can open the page with them."""

    tables: dict[str, pd.DataFrame] = field(default_factory=dict)
    sources: dict[str, dict] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # e.g. "sales: header found on row 5"


# ---------- recording, while a table is added ----------


def part_of(dataset) -> str:
    """The sheet / JSON list of a findata.core dataset: "sales.xlsx › Data" → "Data"."""
    return dataset.source_file.split(" › ", 1)[1] if " › " in dataset.source_file else ""


def file_source(file_name: str, dataset, header_row=None, skip_bottom: int = 0) -> dict:
    return {
        "type": "file",
        "file_name": file_name,
        "part": part_of(dataset),
        "header_row": header_row,
        "skip_bottom": int(skip_bottom or 0),
        "odd_values": {},
    }


def api_source(request: ApiRequest, rows_at: str, dataset) -> dict:
    return {
        "type": "api",
        "url": request.url,
        "method": request.method,
        "headers": request.headers,
        "body": request.body,
        "rows_at": rows_at,
        "part": part_of(dataset),
        "odd_values": {},
    }


def database_source(server: Server | None, file_name: str, select: str, table: str) -> dict:
    if server is None:
        return {
            "type": "sqlite",
            "file_name": file_name,
            "select": select,
            "table": table,
            "odd_values": {},
        }
    return {
        "type": "database",
        "kind": server.kind,
        "host": server.host,
        "port": server.port,
        "database": server.database,
        "user": server.user,
        "password": server.password,
        "require_ssl": server.require_ssl,
        "select": select,
        "table": table,
        "odd_values": {},
    }


def keep_odd_columns(source: dict | None, dataset) -> dict | None:
    """Columns still holding odd values when the table is added were left as text: "keep"."""
    if source is None:
        return None
    odd = source.setdefault("odd_values", {})
    for column in dataset.columns:
        if column.mixed and column.mixed_kind:
            odd.setdefault(column.name, "keep")
    return source


# ---------- for the screen ----------


def has_sources(recipe: dict) -> bool:
    """Every input table knows where it came from (recipes saved before this don't)."""
    tables = recipe.get("tables") or []
    return bool(tables) and all(isinstance(t.get("source"), dict) for t in tables)


def describe(source: dict) -> str:
    """For the screen, never with a key: "sales.xlsx - Data (header row 4, skip last 1)"."""
    kind = source.get("type")
    if kind == "file":
        name = source["file_name"] + (f" - {source['part']}" if source.get("part") else "")
        details = []
        if source.get("header_row"):
            details.append(f"header row {source['header_row']}")
        if source.get("skip_bottom"):
            details.append(f"skip last {source['skip_bottom']}")
        return name + (f" ({', '.join(details)})" if details else "")
    if kind == "sqlite":
        return f"{source['file_name']} - {source.get('table') or 'query'}"
    if kind == "database":
        return f"{source['database']} on {source['host']} - {source.get('table') or 'query'}"
    if kind == "api":
        part = f" - {source['part']}" if source.get("part") else ""
        return f"{safe_url(source['url'])}{part}"
    if kind == "company":
        if source.get("select"):
            return "a SELECT over company data"
        dates = source.get("dates")
        which = f", {DATE_PICKS.get(dates, dates).lower()}" if dates else ""
        from .company_data import filters_text

        filters = filters_text(source)
        which += f", only {filters}" if filters else ""
        return f"{source['dataset']} (company data{which})"
    return "unknown source"


# ---------- secrets ----------


def _query_parts(url: str) -> list[tuple[str, str]]:
    query = urlsplit(url).query
    return [
        (piece, unquote_plus(piece.partition("=")[0]))
        for piece in (query.split("&") if query else [])
    ]


def _blank_body(value):
    if isinstance(value, dict):
        return {
            name: "" if isinstance(item, str) and KEY_LIKE.search(name) else _blank_body(item)
            for name, item in value.items()
        }
    return value


def blank_source(source: dict) -> dict:
    """The source with its secrets empty: password; key-like headers, ?parts and body values."""
    blank = copy.deepcopy(source)
    if blank.get("type") == "database":
        blank["password"] = ""
    elif blank.get("type") == "api":
        try:
            headers = parse_headers(blank.get("headers", ""))
        except UploadRejected:
            headers = {}
        blank["headers"] = "\n".join(
            f"{name}: {'' if KEY_LIKE.search(name) else value}".rstrip()
            for name, value in headers.items()
        )
        parts = _query_parts(blank["url"])
        if parts:
            pieces = [
                f"{piece.partition('=')[0]}=" if KEY_LIKE.search(name) else piece
                for piece, name in parts
            ]
            address = urlsplit(blank["url"])
            blank["url"] = urlunsplit(address._replace(query="&".join(pieces)))
        try:
            body = json.loads(blank.get("body") or "null")
        except ValueError:
            body = None
        if isinstance(body, dict):
            blank["body"] = json.dumps(_blank_body(body), ensure_ascii=False)
    return blank


def _body_slots(value, path: str = "") -> list[str]:
    if not isinstance(value, dict):
        return []
    found = []
    for name, item in value.items():
        here = f"{path}.{name}" if path else str(name)
        if item == "" and KEY_LIKE.search(str(name)):
            found.append(here)
        else:
            found.extend(_body_slots(item, here))
    return found


def secret_slots(source: dict) -> list[tuple[str, str]]:
    """The secrets a saved source lacks (blank_source left them empty), as (slot, label):
    [("password", "Password")], [("header:X-Api-Key", "Header X-Api-Key"),
    ("query:token", "token= in the address"), ("body:auth.key", "auth.key in the body")]."""
    kind = source.get("type")
    if kind == "database":
        return [] if source.get("password") else [("password", "Password")]
    if kind != "api":
        return []
    slots = []
    try:
        headers = parse_headers(source.get("headers", ""))
    except UploadRejected:
        headers = {}
    slots += [
        (f"header:{n}", f"Header {n}") for n, v in headers.items() if KEY_LIKE.search(n) and not v
    ]
    slots += [
        (f"query:{name}", f"{name}= in the address")
        for piece, name in _query_parts(source.get("url", ""))
        if KEY_LIKE.search(name) and not piece.partition("=")[2]
    ]
    try:
        body = json.loads(source.get("body") or "null")
    except ValueError:
        body = None
    slots += [(f"body:{path}", f"{path} in the body") for path in _body_slots(body)]
    return slots


def fill_secrets(source: dict, values: dict[str, str]) -> dict:
    """A copy of `source` with the secrets typed for its slots (secret_slots) put back."""
    filled = copy.deepcopy(source)
    if filled.get("type") == "database":
        filled["password"] = values.get("password", filled.get("password", ""))
        return filled
    if filled.get("type") != "api":
        return filled
    try:
        headers = parse_headers(filled.get("headers", ""))
    except UploadRejected:
        headers = {}
    for name in headers:
        if f"header:{name}" in values:
            headers[name] = values[f"header:{name}"].strip()
    filled["headers"] = "\n".join(f"{name}: {value}".rstrip() for name, value in headers.items())
    parts = _query_parts(filled.get("url", ""))
    if parts:
        pieces = [
            f"{piece.partition('=')[0]}={quote_plus(values[f'query:{name}'].strip())}"
            if f"query:{name}" in values
            else piece
            for piece, name in parts
        ]
        address = urlsplit(filled["url"])
        filled["url"] = urlunsplit(address._replace(query="&".join(pieces)))
    try:
        body = json.loads(filled.get("body") or "null")
    except ValueError:
        body = None
    if isinstance(body, dict):
        for slot, value in values.items():
            if not slot.startswith("body:"):
                continue
            *path, last = slot.removeprefix("body:").split(".")
            place = body
            for name in path:
                place = place.get(name) if isinstance(place, dict) else None
            if isinstance(place, dict) and last in place:
                place[last] = value.strip()
        filled["body"] = json.dumps(body, ensure_ascii=False)
    return filled


def blank_secrets(recipe: dict) -> dict:
    """A copy of the recipe with every input's secrets empty."""
    blank = copy.deepcopy(recipe)
    for table in blank.get("tables") or []:
        if isinstance(table.get("source"), dict):
            table["source"] = blank_source(table["source"])
    return blank


# ---------- reading next month's data ----------


def read_inputs(
    store, recipe: dict, files: dict[str, tuple[str, bytes]], request=None
) -> ReadInputs:
    """Read every input of `recipe` the way it was read last time.

    store: a findata.core store to load into (its datasets are removed again).
    files: for file / SQLite inputs, saved file name → (the new file's name, its bytes), e.g.
        {"sales.xlsx": ("sales_dec.xlsx", b"…")}. Databases and APIs are fetched again,
        with the secrets the recipe holds (fill them in first when they were saved empty).
    request: for company-data inputs, read again by dataset name in the company open now.
    Raises InputFailed (nothing kept) when an input can't be read at all."""
    from .recipes import read

    pipeline = read(recipe)
    if not has_sources(recipe):
        raise InputFailed("This recipe doesn't say where its tables came from.")
    result = ReadInputs()
    by_file: dict[str, list] = {}
    by_api: dict[str, list] = {}
    others = []
    for table in pipeline.tables:
        source = table.source
        if source["type"] in FILE_TYPES:
            by_file.setdefault(source["file_name"], []).append(table)
        elif source["type"] == "api":
            same = {k: v for k, v in source.items() if k not in ("part", "odd_values")}
            by_api.setdefault(json.dumps(same, sort_keys=True), []).append(table)
        elif source["type"] in ("database", "company"):
            others.append(table)
        else:
            raise InputFailed(f"“{table.name}”: this kind of source can't be read again.")
    try:
        for file_name, tables in by_file.items():
            if file_name not in files:
                raise InputFailed(f"Add the file for “{file_name}”.")
            new_name, data = files[file_name]
            if tables[0].source["type"] == "sqlite":
                for table in tables:
                    _read_sqlite(store, table, new_name, data, result)
            else:
                _read_file(store, tables, new_name, data, result)
        for tables in by_api.values():
            _read_api(store, tables, result)
        for table in others:
            if table.source["type"] == "company":
                _read_company(table, request, result)
            else:
                _read_database(store, table, result)
    except UploadRejected as error:  # findata.core logged it
        logger.info("Recipe input refused: %s", error)
        raise InputFailed(str(error)) from error
    return result


def _switched_on(source: str, what: str) -> None:
    if source not in conf.get("SOURCES"):
        logger.info("Recipe input refused: %s is switched off", source)
        raise InputFailed(f"Reading from {what} is switched off on this site.")


def _take(store, table, dataset, source: dict, result: ReadInputs) -> None:
    """Apply last time's odd-value choices, then keep the rows as a pandas table."""
    source = copy.deepcopy(source)
    odd = source.setdefault("odd_values", {})
    new = []
    for column in list(dataset.columns):
        if not (column.mixed and column.mixed_kind):
            continue
        choice = odd.get(column.name)
        if choice is None:
            new.append(f"{column.name} ({', '.join(column.mixed_examples[:2])})")
            odd[column.name] = "keep"  # seen now: next time it is not new
        elif choice != "keep":
            try:
                convert_column(store, dataset, column.name, bad_values=choice)
            except FixRejected as error:  # findata.core logged it
                new.append(f"{column.name} ({error})")
    if new:
        result.problems.append(
            f"“{table.name}”: values that don't fit the column's type, not seen last time: "
            + "; ".join(new)
            + ". Add a step that fixes them, or send as it is."
        )
    result.tables[table.name] = dataset_frame(store, dataset)
    result.sources[table.name] = source


def _drop(store, datasets) -> None:
    for dataset in datasets:
        if dataset.dataset_id in store.datasets:
            store.remove_dataset(dataset.dataset_id)


def _matches(cells, expected: set[str]) -> int:
    return len({str(cell).strip() for cell in cells if cell} & expected)


def _header_rows(store, tables, file_name: str, data: bytes, result: ReadInputs) -> dict:
    """part → the header row to use. The saved row, unless last time's column names are on
    another of the first rows (a title line added above them)."""
    rows = {t.source.get("part", ""): t.source.get("header_row") for t in tables}
    if not any(rows.values()):
        return rows
    previews = {
        (p.name if file_name.lower().endswith(tuple(EXCEL_TYPES)) else ""): p
        for p in preview_file(store, file_name, data, top=HEADER_SEARCH_ROWS, bottom=0)
    }
    for table in tables:
        part, saved = table.source.get("part", ""), table.source.get("header_row")
        preview, expected = previews.get(part), set(table.columns)
        if not saved or preview is None or not expected:
            continue
        found = {row_no: _matches(cells, expected) for row_no, cells in preview.top_rows}
        if found.get(saved, 0) * 2 >= len(expected):
            continue
        best = max(found, key=lambda row_no: (found[row_no], -row_no), default=None)
        if best is not None and found[best] * 2 >= len(expected):
            rows[part] = best
            result.notes.append(f"“{table.name}”: the header is on row {best} now (was {saved}).")
    return rows


def _read_file(store, tables, file_name: str, data: bytes, result: ReadInputs) -> None:
    suffix = "." + file_name.rsplit(".", 1)[-1].lower() if "." in file_name else ""
    excel = suffix in EXCEL_TYPES
    rows = (
        _header_rows(store, tables, file_name, data, result)
        if suffix in CSV_TYPES | EXCEL_TYPES
        else {}
    )
    if excel:
        header = {part: row for part, row in rows.items() if row}
        skip = {
            t.source["part"]: t.source["skip_bottom"] for t in tables if t.source.get("skip_bottom")
        }
    elif suffix in CSV_TYPES:
        header = rows.get(tables[0].source.get("part", ""))
        skip = tables[0].source.get("skip_bottom") or 0
    else:
        header, skip = None, None
    try:
        datasets = load_file(
            store, file_name, data, header_row=header or None, skip_bottom=skip or None
        )
    except UploadRejected as error:
        raise UploadRejected(f"{file_name}: {error}") from error
    try:
        for table in tables:
            part = table.source.get("part", "")
            dataset = next(
                (d for d in datasets if part_of(d).casefold() == part.casefold()),
                datasets[0] if len(datasets) == 1 and len(tables) == 1 else None,
            )
            if dataset is None:
                raise InputFailed(f"{file_name} has no sheet or list “{part}”.")
            source = table.source | {"header_row": rows.get(part, table.source.get("header_row"))}
            _take(store, table, dataset, source, result)
    finally:
        _drop(store, datasets)


def _read_api(store, tables, result: ReadInputs) -> None:
    _switched_on("api", "a web API")
    source = tables[0].source
    request = ApiRequest(
        url=source["url"], method=source["method"], headers=source["headers"], body=source["body"]
    )
    reply = fetch_json(request, conf.api_limits())
    file_name = f"{safe_url(request.url).rsplit('/', 1)[-1] or 'api'}.json"
    datasets = load_file(store, file_name, reply, rows_at=source.get("rows_at", ""))
    try:
        for table in tables:
            part = table.source.get("part", "")
            dataset = next((d for d in datasets if part_of(d) == part), None)
            if dataset is None:
                raise InputFailed(
                    f"The API {safe_url(request.url)} no longer gives the list “{part or 'rows'}”."
                )
            _take(store, table, dataset, table.source, result)
    finally:
        _drop(store, datasets)


def _read_database(store, table, result: ReadInputs) -> None:
    from .state import check_db_host

    _switched_on("sql", "a database")
    source = table.source
    server = Server(
        kind=source["kind"],
        host=source["host"],
        port=int(source["port"]),
        database=source["database"],
        user=source["user"],
        password=source.get("password", ""),
        require_ssl=bool(source.get("require_ssl")),
    )
    limits = conf.db_limits()
    check_server(server, limits)
    check_db_host(server.host, conf.get("DB_BLOCK_INTERNAL"), limits.allowed_hosts)
    with reading(server, limits) as reader:
        headers, rows = reader.rows(check_select(source["select"]))
        dataset = load_rows(store, table.name, f"sql: {server.label}", headers, rows)
    try:
        _take(store, table, dataset, source, result)
    finally:
        _drop(store, [dataset])


def _read_company(table, request, result: ReadInputs) -> None:
    from . import company_data

    _switched_on("company", "company data")
    if request is None or company_data.provider() is None:
        logger.info("Recipe input refused: no company data here")
        raise InputFailed(f"“{table.name}” comes from company data, which this site can't read.")
    result.tables[table.name] = company_data.read_source(request, table.source)
    result.sources[table.name] = copy.deepcopy(table.source)


def _read_sqlite(store, table, file_name: str, data: bytes, result: ReadInputs) -> None:
    from .state import _sqlite_reader

    _switched_on("sql", "a database")
    with _sqlite_reader(data, conf.db_limits()) as reader:
        headers, rows = reader.rows(check_select(table.source["select"]))
        dataset = load_rows(store, table.name, f"sql: {file_name}", headers, rows)
    try:
        _take(store, table, dataset, table.source, result)
    finally:
        _drop(store, [dataset])
