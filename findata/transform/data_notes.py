"""Column descriptions and relationships (Phase 22).

Descriptions: what each column of a Transform table means, e.g. "Inv_No" = "Invoice number,
one per bill". Typed on the "Column descriptions" tab, kept on the store as
{table: {column: text}} and in the recipe (so workspaces, versions and recipe files keep them).
A description whose column (or table) is gone stays, shown as "column not found", until the
user removes it: nothing is lost quietly.

Relationships: parent → child links between columns, e.g. Invoices.Inv_No →
Invoice_Lines.Inv_No (or inside one table: Accounts.Account → Accounts.Parent). Kept on the
store as a list and in the recipe the same way, and checked on the tables as they are now.
Later an AI assistant reads both.
"""

import logging

import pandas as pd

from .engine.workspace import name_key
from .state import TransformStore

logger = logging.getLogger(__name__)

MAX_NOTE = 500  # characters in one description
SAMPLES = 3  # example values shown beside each column
SAMPLE_CHARS = 30


class NoteRefused(Exception):
    """The description can't be kept. The message is shown to the user as it is."""


def _type_label(series: pd.Series) -> str:
    kind = series.dtype.kind
    if kind == "b":
        return "Yes / No"
    if kind in "iu":
        return "Whole number"
    if kind == "f":
        return "Number"
    if kind == "M":
        return "Date"
    return "Text"


def _samples(series: pd.Series) -> list[str]:
    """The first few different filled values, shortened, e.g. ["INV-1", "INV-2", "INV-3"]."""
    shown = []
    for value in series.dropna().head(200).unique():
        text = str(value).strip()
        if not text or text in shown:
            continue
        shown.append(text if len(text) <= SAMPLE_CHARS else text[: SAMPLE_CHARS - 1] + "…")
        if len(shown) == SAMPLES:
            break
    return shown


def _notes_of(store: TransformStore, table: str) -> dict[str, str]:
    """The table's descriptions; a table matches whatever its case (as table names do)."""
    for name, notes in store.column_notes.items():
        if name_key(name) == name_key(table):
            return notes
    return {}


def column_rows(store: TransformStore, table: str) -> tuple[list[dict], list[dict]]:
    """The tab's rows for `table`: one per column (name, type, samples, description), then
    the descriptions whose column isn't in the table now (shown with a warning)."""
    notes = _notes_of(store, table)
    found = store.table(table)
    columns = [str(column) for column in found.frame.columns] if found is not None else []
    rows = [
        {
            "column": column,
            "type": _type_label(found.frame[column]),
            "samples": _samples(found.frame[column]),
            "note": notes.get(column, ""),
        }
        for column in columns
        if isinstance(found.frame[column], pd.Series)  # a repeated name gives a frame: skip it
    ]
    present = set(columns)
    gone = [
        {"column": column, "note": text} for column, text in notes.items() if column not in present
    ]
    return rows, gone


def tables_with_gone_notes(store: TransformStore) -> list[str]:
    """Tables that have descriptions but aren't on the page now (removed or renamed)."""
    shown = {name_key(name) for name in store.result}
    return [
        name for name, notes in store.column_notes.items() if notes and name_key(name) not in shown
    ]


def counts(store: TransformStore) -> tuple[int, int]:
    """(described columns, all columns) over the tables on the page, e.g. (12, 20)."""
    described = total = 0
    for table in store.result.values():
        notes = _notes_of(store, table.name)
        columns = [str(column) for column in table.frame.columns]
        total += len(columns)
        described += sum(1 for column in columns if notes.get(column))
    return described, total


def set_note(store: TransformStore, table: str, column: str, text: str) -> str:
    """Keep (or with "" remove) one description. Returns the text kept. Raises NoteRefused."""
    text = (text or "").strip()
    if len(text) > MAX_NOTE:
        logger.info("Column description refused: %s characters", len(text))
        raise NoteRefused(
            f"A description can be at most {MAX_NOTE} characters (this one has {len(text)}). "
            "Make it shorter."
        )
    with store.lock:
        key = next((name for name in store.column_notes if name_key(name) == name_key(table)), "")
        notes = dict(store.column_notes.get(key, {}))
        if text:
            found = store.table(table)
            if found is None or column not in {str(each) for each in found.frame.columns}:
                logger.info("Column description refused: %s.%s not found", table, column)
                raise NoteRefused(
                    f"“{table}” has no column “{column}” now. Reload the page to see its columns."
                )
            notes[column] = text
        else:
            notes.pop(column, None)
        name = key or table
        if notes:
            store.column_notes = {**store.column_notes, name: notes}
        else:
            store.column_notes = {k: v for k, v in store.column_notes.items() if k != name}
    return text


def fill_empty(store: TransformStore, table: str, descriptions: dict[str, str]) -> int:
    """Put `descriptions` ({column: text}, e.g. a company dataset's own) into the empty boxes of
    `table`; text the user typed is never changed. Returns how many were filled."""
    found = store.table(table)
    if found is None or not descriptions:
        return 0
    columns = {str(column) for column in found.frame.columns}
    with store.lock:
        key = next((name for name in store.column_notes if name_key(name) == name_key(table)), "")
        notes = dict(store.column_notes.get(key, {}))
        filled = 0
        for column, text in descriptions.items():
            text = str(text or "").strip()[:MAX_NOTE]
            if text and column in columns and not notes.get(column):
                notes[column] = text
                filled += 1
        if filled:
            store.column_notes = {**store.column_notes, key or table: notes}
    return filled


# ---------- in the recipe ----------


def for_recipe(store: TransformStore) -> dict[str, dict[str, str]]:
    return {table: dict(notes) for table, notes in store.column_notes.items() if notes}


def clean(raw) -> dict[str, dict[str, str]]:
    """A recipe's "column_notes", checked: text only, each at most MAX_NOTE characters.
    Anything else (an older recipe, a hand-edited file) gives {}."""
    if not isinstance(raw, dict):
        return {}
    kept = {}
    for table, notes in raw.items():
        if not isinstance(table, str) or not isinstance(notes, dict):
            continue
        good = {
            str(column): text.strip()[:MAX_NOTE]
            for column, text in notes.items()
            if isinstance(text, str) and text.strip()
        }
        if good:
            kept[table] = good
    return kept


# ---------- relationships (parent → child) ----------

MAX_LINKS = 50
LINK_FIELDS = ("parent_table", "parent_column", "child_table", "child_column")


def _link_key(link: dict) -> tuple:
    """Two links are the same whatever the case of their table names."""
    return (
        name_key(link["parent_table"]),
        link["parent_column"],
        name_key(link["child_table"]),
        link["child_column"],
    )


def _has_column(store: TransformStore, table: str, column: str) -> bool:
    found = store.table(table)
    return found is not None and column in {str(each) for each in found.frame.columns}


def add_link(store: TransformStore, link: dict) -> dict:
    """Keep one relationship {parent_table, parent_column, child_table, child_column}.
    Returns it. Raises NoteRefused with a plain message."""
    link = {field: str(link.get(field, "") or "").strip() for field in LINK_FIELDS}
    if not all(link.values()):
        logger.info("Relationship refused: a box is empty")
        raise NoteRefused("Pick the parent table and column, and the child table and column.")
    for side in ("parent", "child"):
        table, column = link[f"{side}_table"], link[f"{side}_column"]
        if not _has_column(store, table, column):
            logger.info("Relationship refused: %s.%s not found", table, column)
            raise NoteRefused(f"“{table}” has no column “{column}” now. Reload the page.")
    if name_key(link["parent_table"]) == name_key(link["child_table"]) and (
        link["parent_column"] == link["child_column"]
    ):
        logger.info("Relationship refused: a column linked to itself")
        raise NoteRefused("A column can't be its own parent. Pick another child column.")
    with store.lock:
        if any(_link_key(each) == _link_key(link) for each in store.relationships):
            logger.info("Relationship refused: already there")
            raise NoteRefused("This relationship is already there.")
        if len(store.relationships) >= MAX_LINKS:
            logger.info("Relationship refused: %s already", MAX_LINKS)
            raise NoteRefused(f"You can keep at most {MAX_LINKS} relationships. Remove one first.")
        store.relationships = [*store.relationships, link]
    return link


def remove_link(store: TransformStore, link: dict) -> dict | None:
    """Take one relationship away. Returns it, or None when it is already gone."""
    wanted = {field: str(link.get(field, "") or "") for field in LINK_FIELDS}
    with store.lock:
        for each in store.relationships:
            if _link_key(each) == _link_key(wanted):
                store.relationships = [kept for kept in store.relationships if kept is not each]
                return each
    return None


def _as_text(series: pd.Series) -> pd.Series:
    """Values as trimmed text, so 1001, 1001.0 and "1001 " match; blanks are dropped."""

    def whole(value):  # also in a mixed column, e.g. an Excel sheet with 1001.0 and "N/A"
        return f"{value:.0f}" if isinstance(value, float) and value.is_integer() else value

    text = series.dropna().map(whole).astype(str).str.strip()
    return text[text != ""]


def check_link(store: TransformStore, link: dict) -> dict:
    """How the tables as they are now fit the relationship:
    {"missing": "" or why it can't be checked, "repeats": parent values seen more than once,
    "orphans": child rows whose value isn't a parent value}. Blank child values are fine
    (blank = "no parent", e.g. a top account)."""
    for side in ("parent", "child"):
        table, column = link[f"{side}_table"], link[f"{side}_column"]
        found = store.table(table)
        if found is None:
            return {"missing": f"table “{table}” not found"}
        if column not in {str(each) for each in found.frame.columns}:
            return {"missing": f"column “{column}” not found in “{table}”"}
    parent = store.table(link["parent_table"]).frame[link["parent_column"]]
    child = store.table(link["child_table"]).frame[link["child_column"]]
    if not isinstance(parent, pd.Series) or not isinstance(child, pd.Series):
        return {"missing": "the column name is used twice in its table"}
    parents = _as_text(parent)
    counted = parents.value_counts()
    children = _as_text(child)
    return {
        "missing": "",
        "repeats": int((counted > 1).sum()),
        "orphans": int((~children.isin(counted.index)).sum()),
    }


def link_rows(store: TransformStore) -> list[dict]:
    """The Relationships tab's list: each link with its check."""
    return [{**link, **check_link(store, link)} for link in store.relationships]


def add_company_links(store: TransformStore, links: list[dict]) -> int:
    """Add the company's own links between tables on the page (e.g. Invoices.Customer →
    Customers.Code), skipping any already there or not fitting. Returns how many were added."""
    added = 0
    for link in links:
        try:
            add_link(store, link)
        except NoteRefused:
            continue
        added += 1
    return added


def links_for_recipe(store: TransformStore) -> list[dict]:
    return [dict(link) for link in store.relationships]


def clean_links(raw) -> list[dict]:
    """A recipe's "relationships", checked: four text names each, at most MAX_LINKS.
    Anything else (an older recipe, a hand-edited file) is left out."""
    if not isinstance(raw, list):
        return []
    kept, seen = [], set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        link = {field: item.get(field) for field in LINK_FIELDS}
        if not all(isinstance(value, str) and value.strip() for value in link.values()):
            continue
        link = {field: value.strip() for field, value in link.items()}
        key = _link_key(link)
        if key in seen or (key[0] == key[2] and key[1] == key[3]):  # a repeat, or to itself
            continue
        seen.add(key)
        kept.append(link)
    return kept[:MAX_LINKS]
