"""The step types, written out for the AI. Built from the registry, so a new step type
is offered to the AI with no change here.

    - add_calculated_column: Add a calculated column. Work out a new column …
      inputs: source = Table
      params:
        new_column (text, required): What the answer column is called.
        expression (formula on source's columns, required): Columns go in square brackets …
"""

from functools import cache

from findata.core.formula import AGGREGATES, FUNCTIONS

from ..engine import ops_rows
from ..engine.ops_common import AGGREGATIONS
from ..engine.params import ParamKind, ParamSpec
from ..engine.registry import CATEGORY_ORDER, OperationSpec, operations_by_category

_ROWS = {
    ParamKind.COLUMN_AGGREGATIONS: (
        '[{"column": <column>, "calc": one of ' + ", ".join(AGGREGATIONS) + "}, …]"
    ),
    ParamKind.COLUMN_ORDER: '[{"column": <column>, "direction": "asc" or "desc"}, …]',
    ParamKind.CONDITIONS: (
        '[{"column": <column>, "comparison": <test>, "value": <text>, "value2": <text, the upper end, '
        'only for the "between" tests>}, …] where <test> is one of: '
        + "; ".join(f'"{name}"' for name in ops_rows.ALL_COMPARISONS)
        + '. Dates as dd-mm-yyyy. For "is one of", separate values with commas.'
    ),
}


def _kind(param: ParamSpec, many_inputs: bool) -> str:
    """What the value looks like, e.g. 'column of source' or 'one of "sum", "mean"'."""
    of = f" of {param.from_role}" if many_inputs else ""
    if param.kind is ParamKind.COLUMN:
        return f"a column name{of}"
    if param.kind is ParamKind.COLUMNS:
        return f"a list of column names{of}"
    if param.kind is ParamKind.EXPRESSION:
        return f"a formula on the columns{of}"
    if param.kind is ParamKind.CHOICE:
        return "one of " + ", ".join(f'"{choice}"' for choice in param.choices)
    if param.kind is ParamKind.CHOICES:
        return "a list from " + ", ".join(f'"{choice}"' for choice in param.choices)
    if param.kind is ParamKind.BOOLEAN:
        return "true or false"
    if param.kind in (ParamKind.NUMBER, ParamKind.INTEGER):
        word = "a whole number" if param.kind is ParamKind.INTEGER else "a number"
        if param.min_value is not None and param.max_value is not None:
            return f"{word} {param.min_value:g} to {param.max_value:g}"
        return word
    if param.kind in _ROWS:
        return f"rows{of}: {_ROWS[param.kind]}"
    return "text"


def _param_line(param: ParamSpec, many_inputs: bool) -> str:
    notes = ["required" if param.required else "optional"]
    if param.depends_on:
        notes.append(f'only when {param.depends_on} is "{param.depends_value}"')
    if isinstance(param.default, bool):
        notes.append(f"default {str(param.default).lower()}")
    elif param.default not in (None, "", [], ()):
        notes.append(f'default "{param.default}"')
    if param.placeholder:
        notes.append(f"e.g. {param.placeholder}")
    return f"    {param.name} ({_kind(param, many_inputs)}; {'; '.join(notes)}): {param.help}"


def _operation(spec: OperationSpec) -> str:
    roles = ", ".join(
        f"{role.name} = {role.label}{' (a list of 2 or more tables)' if role.multi else ''}"
        for role in spec.inputs
    )
    lines = [
        f"- {spec.operation}: {spec.label}. {spec.summary}",
        f"  inputs: {roles}",
        f"  output: usually {'a new table' if spec.default_output == 'new' else 'in_place'}",
    ]
    if spec.params:
        lines.append("  params:")
        lines += [_param_line(param, len(spec.inputs) > 1) for param in spec.params]
    return "\n".join(lines)


@cache
def catalogue_text() -> str:
    """Every step type, grouped like the step picker."""
    grouped = operations_by_category()
    blocks = []
    for category in CATEGORY_ORDER:
        specs = [spec for spec in grouped.get(category) or [] if spec.ai_ready]
        if specs:
            blocks.append(f"## {category}\n" + "\n".join(_operation(spec) for spec in specs))
    return "\n\n".join(blocks)


@cache
def formula_text() -> str:
    """The functions a formula may use (not the totals, which need a group)."""
    return "\n".join(
        f"- {help_text}" for name, help_text in FUNCTIONS.items() if name not in AGGREGATES
    )
