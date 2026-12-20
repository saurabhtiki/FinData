"""New datasets from a database: tick tables of a saved connection or a SQLite file, and get one
dataset per table, with the database's own keys and links.

Example: findb has parties (key id) and sales (party_id → parties.id). Ticking both gives
two datasets, Parties and Sales, with Sales' Party id linked to Parties.

1. `read_tables` reads up to SAMPLE_ROWS rows of each ticked table and guesses the columns,
   the same way as a sample file (sample.guess_dataset). The table's primary key is the key.
2. Links are kept when the target table is ticked too and has a one-column key; others are
   dropped with a note, and the column stays plain data.
3. `create_all` saves them all, or none, link targets first. No rows are saved: each dataset
   remembers its table, so Pull again (or a SQLite upload) fills it with the normal checks.
"""

import json
import logging
from dataclasses import dataclass

from django.db import transaction

from findata.core.databases import Table
from findata.core.loading import UploadRejected, load_rows
from findata.core.store import DataStore

from . import definition, naming
from .db_source import remember
from .models import Dataset, DatasetColumn, DbConnection
from .sample import SAMPLE_STORE_MB, guess_dataset

logger = logging.getLogger(__name__)

SAMPLE_ROWS = 1000
MAX_TABLES = 50


class DefineProblems(Exception):
    """Plain-words problems that stop the datasets from being created."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass
class _Read:
    table: Table
    guess: dict
    source_names: list[str]  # the database's column name of each guessed column


def tick_list(tables: list[Table]) -> list[dict]:
    """The tables to tick, with what they link to (e.g. "links to parties")."""
    return [
        {
            "name": table.name,
            "kind": table.kind,
            "row_count": table.row_count,
            "estimated": table.estimated,
            "key": " + ".join(table.primary_key),
            "links_to": sorted({link.target for link in table.links if link.target != table.name}),
        }
        for table in tables
    ]


def read_tables(reader, tables: list[Table], picked: list[str], source_label: str) -> list[dict]:
    """A guess per ticked table: {source, name, kind, row_count, key_note, notes, columns}.
    Each column may have "link_to": the source table it links to. Raises DefineProblems."""
    by_name = {table.name: table for table in tables}
    chosen = [by_name[name] for name in dict.fromkeys(picked) if name in by_name]
    if not chosen:
        raise DefineProblems(["Tick at least one table."])
    if len(chosen) > MAX_TABLES:
        raise DefineProblems([f"Tick at most {MAX_TABLES} tables at a time."])
    store = DataStore(memory_mb=SAMPLE_STORE_MB)
    try:
        reads = {table.name: _read_one(store, reader, table, source_label) for table in chosen}
    finally:
        store.close()
    _add_links(reads)
    _guess_kinds(reads)
    return [read.guess for read in reads.values()]


def _read_one(store: DataStore, reader, table: Table, source_label: str) -> _Read:
    label = f"{source_label} › {table.name}"
    try:
        headers, rows = reader.rows(f"{table.select} LIMIT {SAMPLE_ROWS}")
        try:
            sample = list(rows)
        finally:
            rows.close()  # closes the cursor now, so the next table can be read
        if not sample:
            return _empty(table)
        loaded = load_rows(store, table.name.split(".")[-1], label, headers, sample)
    except UploadRejected as error:
        logger.warning("Reading %s for a new dataset failed: %s", label, error)
        raise DefineProblems([f"{table.name}: {error}"]) from error
    # The database's names, by position (a database header is never blank or repeated, so
    # every column is kept in order), even when the loader tidied a name (" no " → "no").
    profiles = [profile.name for profile in loaded.columns]
    source_names = list(headers) if len(headers) == len(profiles) else profiles
    profile_of = dict(zip(source_names, profiles, strict=True))
    key_names = [profile_of[name] for name in table.primary_key if name in profile_of]
    if len(key_names) != len(table.primary_key):
        key_names = []
    sheet = guess_dataset(store, loaded, key_names=key_names)
    guess = {
        "source": table.name,
        "name": _pretty(table.name),
        "kind": Dataset.MASTER,
        "row_count": table.row_count,
        "key_note": sheet.key_note,
        "notes": [],
        "columns": sheet.columns,
    }
    return _Read(table, guess, source_names)


def _empty(table: Table) -> _Read:
    """An empty table: its columns as Text, its own key if it has one."""
    columns, used = [], set()
    for name in table.columns:
        column = definition.blank_column()
        column["label"] = name[:100]
        column["name"] = _unique(naming.to_db_name(name) or "column", used)
        column["is_key"] = column["required"] = name in table.primary_key
        columns.append(column)
    guess = {
        "source": table.name,
        "name": _pretty(table.name),
        "kind": Dataset.MASTER,
        "row_count": 0,
        "key_note": (
            f"Key: {' + '.join(table.primary_key)} (the table's own primary key)."
            if table.primary_key
            else "No key found. Tick Key on the column(s) that identify one row."
        ),
        "notes": ["The table has no rows, so every column is Text. Change types in the editor."],
        "columns": columns,
    }
    return _Read(table, guess, list(table.columns))


def _pretty(table_name: str) -> str:
    """sales_lines → Sales lines; a schema is left out (erp.sales_lines → Sales lines)."""
    words = table_name.split(".")[-1].replace("_", " ").strip()[:100]
    return words[:1].upper() + words[1:]


def _unique(name: str, used: set[str]) -> str:
    candidate, number = name, 2
    while candidate in used:
        candidate = f"{name}_{number}"
        number += 1
    used.add(candidate)
    return candidate


def _key_column(read: _Read) -> dict | None:
    keys = [column for column in read.guess["columns"] if column["is_key"]]
    return keys[0] if len(keys) == 1 else None


def _add_links(reads: dict[str, _Read]) -> None:
    for read in reads.values():
        positions = {name: index for index, name in enumerate(read.source_names)}
        for link in read.table.links:
            shown = " + ".join(link.columns)
            target = reads.get(link.target)
            if len(link.columns) != 1:
                why = f"its link to {link.target} uses {len(link.columns)} columns"
            elif link.target == read.table.name:
                why = "a link to the same dataset (e.g. parent account) isn't supported yet"
            elif target is None:
                why = f"it links to {link.target}, which wasn't ticked"
            elif _key_column(target) is None:
                why = f"{link.target} has no one-column key to link to"
            elif link.columns[0] not in positions:
                why = "the column wasn't read"
            elif link.target_columns and [_key_source(target)] != link.target_columns:
                why = f"it links to {link.target}.{link.target_columns[0]}, which isn't its key"
            else:
                column = read.guess["columns"][positions[link.columns[0]]]
                key = _key_column(target)
                column["link_to"] = link.target
                column["data_type"] = key["data_type"]
                column["decimal_places"] = key["decimal_places"]
                continue
            read.guess["notes"].append(f"{shown}: {why}, so it was kept as plain data.")


def _key_source(read: _Read) -> str:
    """The database name of the read table's one key column."""
    for name, column in zip(read.source_names, read.guess["columns"], strict=False):
        if column["is_key"]:
            return name
    return ""


def _guess_kinds(reads: dict[str, _Read]) -> None:
    """Transaction: links to other tables and has a date (sales: party + day), or links to a
    transaction (sales lines → sales). Everything else: Master (parties, items)."""
    dated = (DatasetColumn.DATE, DatasetColumn.DATETIME)
    links = {
        name: {column["link_to"] for column in read.guess["columns"] if column.get("link_to")}
        for name, read in reads.items()
    }
    events = {
        name
        for name, read in reads.items()
        if links[name] and any(column["data_type"] in dated for column in read.guess["columns"])
    }
    while True:  # lines of lines: each round adds tables that link to a transaction
        more = {name for name in reads if name not in events and links[name] & events}
        if not more:
            break
        events |= more
    for name in events:
        reads[name].guess["kind"] = Dataset.TRANSACTION


# ---------- creating them ----------


def parse_guesses(raw: str) -> list[dict]:
    """The review page's guesses, posted back as JSON ([] when unreadable)."""
    try:
        value = json.loads(raw or "")
    except ValueError:
        logger.warning("New datasets: the posted tables could not be read")
        return []
    if not isinstance(value, list):
        return []
    guesses = []
    for guess in value:
        if not isinstance(guess, dict) or not isinstance(guess.get("source"), str):
            continue
        columns = guess.get("columns")
        if not isinstance(columns, list) or not all(isinstance(item, dict) for item in columns):
            continue
        for column in columns:
            if not isinstance(column.get("link_to"), str | None):
                column["link_to"] = None
        guesses.append(guess)
    if len(guesses) != len(value):
        logger.warning("New datasets: %s posted tables were unreadable", len(value) - len(guesses))
    return guesses


def _in_order(guesses: list[dict]) -> list[dict]:
    """Link targets first. Raises DefineProblems for tables that link to each other."""
    by_source = {guess["source"]: guess for guess in guesses}
    ordered: list[dict] = []
    placed: set[str] = set()
    waiting = list(guesses)
    while waiting:
        ready = [
            guess
            for guess in waiting
            if all(
                column.get("link_to") in placed or column.get("link_to") not in by_source
                for column in guess["columns"]
                if column.get("link_to")
            )
        ]
        if not ready:
            names = ", ".join(guess["name"] for guess in waiting)
            raise DefineProblems(
                [f"{names} link to each other in a circle. Untick one of them and try again."]
            )
        for guess in ready:
            ordered.append(guess)
            placed.add(guess["source"])
        waiting = [guess for guess in waiting if guess["source"] not in placed]
    return ordered


def _payload(guess: dict, created: dict[str, Dataset], source_label: str) -> dict:
    columns = []
    for column in guess.get("columns") or []:
        if not isinstance(column, dict):
            continue
        target = created.get(column.get("link_to") or "")
        columns.append({**column, "references": target.id if target else None})
    return {
        "name": guess.get("name", ""),
        "kind": guess.get("kind", ""),
        "description": f"Made from {source_label} › {guess.get('source', '')}"[:2000],
        "columns": columns,
    }


def create_all(
    company_key: str,
    guesses: list[dict],
    connection: DbConnection | None,
    source_label: str,
    created_by: str = "",
) -> list[Dataset]:
    """Create every dataset, or none, made by `created_by` (a username). Raises DefineProblems
    naming the table and the problem."""
    guesses = [guess for guess in guesses if isinstance(guess, dict)]
    if not guesses:
        raise DefineProblems(["Tick at least one table."])
    problems = _name_problems(company_key, guesses, source_label)
    if problems:
        raise DefineProblems(problems)
    created: dict[str, Dataset] = {}
    with transaction.atomic():
        for guess in _in_order(guesses):
            checked = definition.check(company_key, _payload(guess, created, source_label))
            if not checked.ok:
                raise DefineProblems(_problems_of(guess, checked))
            dataset = definition.save(company_key, checked, created_by=created_by)
            remember(dataset, connection.id if connection else None, guess["source"], "")
            created[guess["source"]] = dataset
    logger.info("Created %s datasets from %s for %s", len(created), source_label, company_key)
    return list(created.values())


def _name_problems(company_key: str, guesses: list[dict], source_label: str) -> list[str]:
    """Every table's own problems (names, keys) at once, before anything is saved."""
    problems, names = [], {}
    for guess in guesses:
        unlinked = {**guess, "columns": [
            {**column, "link_to": None} for column in guess.get("columns") or []
            if isinstance(column, dict)
        ]}  # fmt: skip
        checked = definition.check(company_key, _payload(unlinked, {}, source_label))
        if not checked.ok:
            problems.extend(_problems_of(guess, checked))
        table_name = naming.to_db_name(str(guess.get("name", "")))
        if table_name and table_name in names:
            problems.append(
                f"{guess.get('name')}: the same name as {names[table_name]}. Rename one of them."
            )
        names.setdefault(table_name, guess.get("name"))
    return problems


def _problems_of(guess: dict, checked: definition.Checked) -> list[str]:
    name = guess.get("name") or guess.get("source") or "A table"
    columns = checked.payload["columns"]
    found = [f"{name}: {text}" for text in checked.form_errors]
    for index, texts in sorted(checked.row_errors.items()):
        label = columns[index]["label"] if index < len(columns) else f"column {index + 1}"
        found.extend(f"{name} › {label}: {text}" for text in texts)
    for text in found:
        logger.info("New dataset from database refused: %s", text)
    return found
