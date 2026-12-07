"""Errors & flags on Transform Data's result tables (Phase 17).

A rule here is a plain dict, kept on the store and in the recipe:
    {"id": "a1b2…", "table": "Sales clean", "name": "Negative amount", "kind": "error" | "flag",
     "sql": "SELECT _row_key AS row_key …", "settings": {"limit": 0}, "explanation": "…",
     "check_kind": "limit", "check_form": {…}, "prompt": ""}
Rules run on the tables in memory (findata.rules.frames); a row's key is its row number.
Nothing is saved on the server: no findings, no waive. The download gets Errors / Flags sheets.
"""

import logging
import uuid
from dataclasses import dataclass

import pandas as pd

from ..rules import engine
from ..rules.frames import FrameTarget
from ..rules.sources import RuleError
from ..rules.sqlguard import SqlRefused
from .engine.workspace import name_key
from .state import TransformStore

logger = logging.getLogger(__name__)

ERROR, FLAG = "error", "flag"
KINDS = (ERROR, FLAG)
MAX_RULES = 50
SHEET_COLUMNS = ["Table", "Rule", "Row", "What is wrong", "Amount", "Details"]


class RuleRefused(Exception):
    """The rule can't be added. The message is shown to the user as it is."""


@dataclass
class RuleResult:
    """One rule's run: what it found, or why it could not run."""

    rule: dict
    found: engine.Found | None = None
    problem: str = ""

    @property
    def count(self) -> int:
        return len(self.found.rows) if self.found else 0

    def rows(self) -> list[tuple[str, dict]]:
        """(row key, values), in row order: "2" before "10"."""
        if self.found is None:
            return []
        return sorted(self.found.rows.items(), key=lambda item: engine.row_order(item[0]))

    def shown(self, limit: int) -> list[dict]:
        """The first rows for the page: {"label": "Row 5" (or a group's name), "message": …}."""
        return [
            {
                "label": f"Row {key}" if key.isdigit() else key,
                "message": values["message"],
                "details": values["details"],
            }
            for key, values in self.rows()[:limit]
        ]


def held_name(store: TransformStore, table: str) -> str:
    """The table's name as the store holds it ("" when there is no such table)."""
    return next((name for name in store.result if name_key(name) == name_key(table)), "")


def target(store: TransformStore, table: str) -> FrameTarget:
    """The table to check, with every result table readable by name. Raises RuleError."""
    name = held_name(store, table)
    if not name:
        raise RuleError(f"There is no table called “{table}” now.")
    return FrameTarget(name, {held: t.frame for held, t in store.result.items()})


def clean(raw) -> list[dict]:
    """The rules of a recipe, checked: anything odd is left out (and logged)."""
    if not isinstance(raw, list):
        return []
    found = []
    for item in raw[:MAX_RULES]:
        if not isinstance(item, dict):
            continue
        rule = {
            "id": uuid.uuid4().hex[:12],
            "table": str(item.get("table") or "").strip(),
            "name": str(item.get("name") or "").strip()[:200],
            "kind": item.get("kind"),
            "sql": str(item.get("sql") or "").strip(),
            "settings": item.get("settings") if isinstance(item.get("settings"), dict) else {},
            "explanation": str(item.get("explanation") or "")[:2000],
            "check_kind": str(item.get("check_kind") or ""),
            "check_form": item.get("check_form")
            if isinstance(item.get("check_form"), dict)
            else {},
            "prompt": str(item.get("prompt") or "")[:2000],
        }
        if rule["table"] and rule["name"] and rule["sql"] and rule["kind"] in KINDS:
            found.append(rule)
        else:
            logger.info("Recipe rule left out (not complete): %r", rule["name"])
    return found


def for_recipe(store: TransformStore) -> list[dict]:
    """The rules as the recipe keeps them (no ids: a loaded recipe gets fresh ones)."""
    return [{key: value for key, value in rule.items() if key != "id"} for rule in store.rules]


def add(store: TransformStore, rule: dict) -> dict:
    """Keep a new rule. Raises RuleRefused (same name on the table, or too many rules)."""
    with store.lock:
        if len(store.rules) >= MAX_RULES:
            raise RuleRefused(f"There can be at most {MAX_RULES} rules. Remove one first.")
        for other in store.rules:
            same_table = name_key(other["table"]) == name_key(rule["table"])
            if same_table and other["name"].casefold() == rule["name"].casefold():
                raise RuleRefused(
                    f"“{rule['table']}” already has a rule called “{rule['name']}”. Pick another name."
                )
        kept = {**rule, "id": uuid.uuid4().hex[:12]}
        store.rules = [*store.rules, kept]
    logger.info("Transform rule %r added on table %r", kept["name"], kept["table"])
    return kept


def remove(store: TransformStore, rule_id: str) -> dict | None:
    with store.lock:
        gone = next((rule for rule in store.rules if rule["id"] == rule_id), None)
        store.rules = [rule for rule in store.rules if rule["id"] != rule_id]
    return gone


def run_all(store: TransformStore) -> list[RuleResult]:
    """Run every rule on the tables as they are now. A rule that can't run says why."""
    results = []
    for rule in list(store.rules):
        try:
            found = engine.find(target(store, rule["table"]), rule["sql"], rule["settings"])
        except (SqlRefused, RuleError) as error:
            logger.info("Transform rule %r could not run: %s", rule["name"], error)
            results.append(RuleResult(rule, problem=str(error)))
        else:
            results.append(RuleResult(rule, found))
    return results


def sheet_frames(results: list[RuleResult]) -> dict[str, pd.DataFrame]:
    """{"error": table, "flag": table}: one line per row found (or per rule that can't run)."""
    lines: dict[str, list] = {ERROR: [], FLAG: []}
    for result in results:
        rule = result.rule
        if result.problem:
            lines[rule["kind"]].append(
                [rule["table"], rule["name"], None, f"Could not run: {result.problem}", None, ""]
            )
            continue
        for key, values in result.rows():
            lines[rule["kind"]].append(
                [
                    rule["table"],
                    rule["name"],
                    int(key) if key.isdigit() else key,
                    values["message"],
                    values["amount"],
                    values["details"],
                ]
            )
    return {kind: pd.DataFrame(rows, columns=SHEET_COLUMNS) for kind, rows in lines.items()}
