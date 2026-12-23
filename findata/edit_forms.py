"""The inputs of the Add / Edit row form and of "Set a column", and reading them back.

Each column gets a typed input: Date → date picker, Decimal → number with its decimal places,
Yes / No → a pick of Yes / No / blank, a pick-list → its choices, a linked column → a search list of the master's rows
("A100 · Cash in hand"). What comes back is converted with values.convert, the same as a file
cell, so "1,500.50" or "Yes" work too.
"""

from django.urls import reverse
from django.utils import timezone

from . import browse, edits, values
from .models import DatasetColumn

INPUT_TYPES = {
    DatasetColumn.TEXT: "text",
    DatasetColumn.INTEGER: "number",
    DatasetColumn.DECIMAL: "number",
    DatasetColumn.DATE: "date",
    DatasetColumn.DATETIME: "datetime-local",
    DatasetColumn.BOOLEAN: "yesno",
}


def input_value(column: DatasetColumn, value) -> str:
    """A saved (or draft) value as the input shows it: 2026-04-01 for a date picker, Yes / No."""
    value = browse._typed(column, value)
    if value is None:
        return ""
    if column.data_type == DatasetColumn.BOOLEAN:
        return "Yes" if value in (True, "true", "True") else "No"
    if column.data_type == DatasetColumn.DATETIME and hasattr(value, "hour"):
        return timezone.localtime(value).strftime("%Y-%m-%dT%H:%M")
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def is_required(column: DatasetColumn) -> bool:
    return column.required or column.is_key


def field(column: DatasetColumn, value="", error="", prefix="c_") -> dict:
    step = ""
    if column.data_type == DatasetColumn.INTEGER:
        step = "1"
    elif column.data_type == DatasetColumn.DECIMAL:
        step = "any"
    tip = column.help_text or DatasetColumn.TYPE_HELP[column.data_type]
    pick_url = ""
    if column.references_id:
        pick_url = reverse("findata:edit_pick", args=[column.dataset_id, column.id])
        tip = (
            f"{tip} Pick one of {column.references.name}."
            if column.help_text
            else (f"A row of {column.references.name}: type its code or name and pick it.")
        )
    return {
        "name": column.name,
        "input_name": prefix + column.name,
        "label": column.label,
        "input_type": INPUT_TYPES[column.data_type],
        "choices": column.choices or [],
        "value": value,
        "required": is_required(column),
        "tip": tip,
        "error": error,
        "is_key": column.is_key,
        "step": step,
        "pick_url": pick_url,
        "type_label": column.type_label,
    }


def fields(columns, cells: dict, errors: dict) -> list[dict]:
    return [
        field(column, input_value(column, cells.get(column.name)), errors.get(column.name, ""))
        for column in columns
    ]


def read_one(column: DatasetColumn, text: str):
    """(value, error) for one input; links come back in the master's spelling (a100 → A100)."""
    text = (text or "").strip()
    if column.data_type == DatasetColumn.DATETIME:
        text = text.replace("T", " ")
    try:
        value = values.convert(text, column)
    except values.BadValue as error:
        return None, f"“{text[:40]}” {error}."
    if value is None:
        return None, (f"{column.label} is required." if is_required(column) else "")
    if column.references_id:
        target = column.references
        target_key = target.key_columns()[0]
        found = edits.saved_row(target, {target_key.name: value})
        if found is None:
            return None, f"“{value}” is not in {target.name}."
        value = getattr(found, browse.attr(target_key))
    return value, ""


def read(post, columns, prefix="c_") -> tuple[dict, dict]:
    """({column name: value}, {column name: error}) from a posted form."""
    cells, errors = {}, {}
    for column in columns:
        value, error = read_one(column, post.get(prefix + column.name, ""))
        cells[column.name] = value
        if error:
            errors[column.name] = error
    return cells, errors
