"""The "add a step" form: drawn from the operation's ParamSpecs, read back into a step.

The form posts plain names:
    in_<role>      the table(s) for an input role (a list for a multi role like Append)
    p_<param>      a parameter (a list for COLUMNS / CHOICES; a checkbox for BOOLEAN)
    p_<param>__<key>  one box of a "rows" parameter (calculations, sort order, filter
                   tests): lists side by side, one entry per row
    output_mode    in_place | new
    output_name    the new table's name
"""

from dataclasses import dataclass, field

from .engine import ops_aggregate, ops_derive, ops_rows
from .engine.ops_common import AGGREGATIONS_BY_KIND, column_kinds
from .engine.params import (
    ROW_KINDS,
    ParamKind,
    ParamSpec,
    collect_params,
    default_value,
    option_columns,
    visible_params,
)
from .engine.pipeline import TransformStep, make_step, suggested_output_name
from .engine.registry import CATEGORY_ORDER, OperationSpec, get_operation, operations_by_category
from .engine.workspace import NamedFrame, name_key

LIST_KINDS = {ParamKind.COLUMNS, ParamKind.CHOICES}
NUMBER_KINDS = {ParamKind.INTEGER, ParamKind.NUMBER}


@dataclass
class FieldView:
    """One box on the form, ready for the template."""

    spec: ParamSpec
    value: object
    options: list[str] = field(default_factory=list)
    refresh: bool = False  # changing it redraws the form (other boxes depend on it)
    kinds: dict[str, str] = field(default_factory=dict)  # column -> number / date / text
    row_options: dict[str, list[list[str]]] = field(default_factory=dict)  # kind -> [value, label]
    id_prefix: str = ""  # "ai-" when the form is shown in the AI dialog (ids stay unique)
    pair_options: list[str] = field(default_factory=list)  # right-hand columns of a pairs box

    @property
    def is_rows(self) -> bool:
        return self.spec.kind in ROW_KINDS

    @property
    def is_pairs(self) -> bool:
        """A Reconcile box: column pairs or Replace rows (drawn by pairs_field.html)."""
        return self.spec.kind in (ParamKind.COLUMN_PAIRS, ParamKind.REPLACE_ROWS)

    @property
    def rows_script_id(self) -> str:
        return f"{self.id_prefix}rows-{self.input_name}"

    @property
    def picked_script_id(self) -> str:
        """Id of the JSON list holding a column box's ticks in their saved order."""
        return f"{self.id_prefix}picked-{self.input_name}"

    @property
    def rows_setup(self) -> dict:
        """Everything the rows box needs, handed to Alpine as JSON."""
        rows = [dict(row) for row in (self.value or []) if isinstance(row, dict)]
        return {
            "name": self.input_name,
            "keys": list(ROW_KINDS.get(self.spec.kind, ())),
            "rows": rows,
            "columns": self.options,
            "kinds": self.kinds,
            "options": self.row_options,
            "pair_columns": self.pair_options,
        }

    @property
    def input_name(self) -> str:
        return f"p_{self.spec.name}"

    @property
    def kind(self) -> str:
        return str(self.spec.kind)

    @property
    def selected(self) -> list[str]:
        if isinstance(self.value, list):
            return [str(item) for item in self.value]
        return [] if self.value in (None, "") else [str(self.value)]


@dataclass
class RoleView:
    name: str
    label: str
    help: str
    multi: bool
    selected: list[str]


@dataclass
class StepForm:
    spec: OperationSpec
    roles: list[RoleView]
    fields: list[FieldView]
    table_names: list[str]
    output_mode: str
    output_name: str
    columns: list[str]  # the first input's columns (for the formula chips)
    editing: bool = False
    # {column: number / text / date / yes/no} of the first input, for a formula box
    formula_kinds: dict[str, str] = field(default_factory=dict)


def picker_groups() -> list[tuple[str, list[OperationSpec]]]:
    """Operations grouped for the picker, in the picker's category order."""
    grouped = operations_by_category()
    return [(category, grouped[category]) for category in CATEGORY_ORDER if grouped.get(category)]


def _find(tables: dict[str, NamedFrame], name: str) -> NamedFrame | None:
    key = name_key(name)
    return next((t for held, t in tables.items() if name_key(held) == key), None)


#: The second box of each rows kind: the choices it offers for a number / date / text column.
SORT_DIRECTIONS_BY_KIND = {
    "number": [["asc", "smallest first"], ["desc", "largest first"]],
    "date": [["asc", "oldest first"], ["desc", "newest first"]],
    "text": [["asc", "A → Z"], ["desc", "Z → A"]],
}
ROW_OPTIONS = {
    ParamKind.COLUMN_AGGREGATIONS: {
        kind: [list(pair) for pair in pairs] for kind, pairs in AGGREGATIONS_BY_KIND.items()
    },
    ParamKind.COLUMN_ORDER: SORT_DIRECTIONS_BY_KIND,
    ParamKind.CONDITIONS: {
        kind: [[name, name] for name in names]
        for kind, names in ops_rows.COMPARISONS_BY_KIND.items()
    },
}


def _read_rows(spec: ParamSpec, data) -> list[dict]:
    """A rows box's posted lists, zipped back into one dict per row (blank rows dropped)."""
    keys = ROW_KINDS[spec.kind]
    lists = [data.getlist(f"p_{spec.name}__{key}") for key in keys]
    count = max((len(values) for values in lists), default=0)
    rows = []
    for index in range(count):
        row = {
            key: (values[index] if index < len(values) else "")
            for key, values in zip(keys, lists, strict=True)
        }
        # A pair counts once either side is picked (the check then asks for the other side);
        # every other row needs its first box.
        boxes = keys if spec.kind is ParamKind.COLUMN_PAIRS else keys[:1]
        if any(str(row[key]).strip() for key in boxes):
            rows.append(row)
    return rows


def upgrade_rows(operation: str, params: dict) -> dict:
    """A saved step's params with older single-value settings shown as rows.

    A step saved before these boxes became rows (one calculation for all columns, one
    sort direction, one filter test) opens in the edit form already filled in.
    """
    params = dict(params)
    if operation == "groupby_aggregate" and not params.get("calculations"):
        params["calculations"] = [
            {"column": column, "calc": calc}
            for column, calc in ops_aggregate.read_calculations(params)
        ]
    elif operation == "pivot" and not params.get("calculations"):
        params["calculations"] = [
            {"column": column, "calc": calc}
            for column, calc in ops_aggregate.read_calculations(params, "value_column")
        ]
    elif operation == "sort_rows" and not params.get("order"):
        params["order"] = [
            {"column": column, "direction": "asc" if ascending else "desc"}
            for column, ascending in ops_rows.read_sort_order(params)
        ]
    elif operation == "filter_rows" and not params.get("conditions"):
        params["conditions"] = ops_rows.read_conditions(params)
    return params


def read_raw(spec: OperationSpec, data) -> tuple[dict, dict]:
    """(inputs, raw param values) from the posted form (a QueryDict)."""
    inputs: dict = {}
    for role in spec.inputs:
        key = f"in_{role.name}"
        inputs[role.name] = data.getlist(key) if role.multi else data.get(key, "")
    raw: dict = {}
    for param in spec.params:
        key = f"p_{param.name}"
        if param.kind in ROW_KINDS:
            raw[param.name] = _read_rows(param, data)
        elif param.kind in LIST_KINDS:
            raw[param.name] = [value for value in data.getlist(key) if value]
        elif param.kind is ParamKind.BOOLEAN:
            raw[param.name] = data.get(key) == "on"
        else:
            value = data.get(key)
            # An empty optional number box means "not set", not "0".
            raw[param.name] = None if param.kind in NUMBER_KINDS and value in ("", None) else value
    return inputs, raw


def build_form(
    operation: str,
    tables: dict[str, NamedFrame],
    *,
    data=None,
    existing: TransformStep | None = None,
    preferred_table: str = "",
) -> StepForm:
    """The form for an operation. `data` = what the user has filled in so far (a redraw),
    `existing` = the step being edited, else defaults."""
    spec = get_operation(operation)
    names = list(tables)
    if data is not None:
        inputs, raw = read_raw(spec, data)
        output_mode = data.get("output_mode") or spec.default_output
        output_name = data.get("output_name", "")
    elif existing is not None:
        inputs = dict(existing.get("inputs", {}))
        saved = upgrade_rows(operation, existing.get("params", {}))
        raw = {p.name: default_value(p, saved) for p in spec.params}
        output_mode = existing["output"]["mode"]
        output_name = existing["output"]["name"]
    else:
        first = preferred_table if _find(tables, preferred_table) else (names[0] if names else "")
        inputs = {}
        for index, role in enumerate(spec.inputs):
            if role.multi:
                inputs[role.name] = names[:2]
            else:  # e.g. Join: left = the table on screen, right = the next one
                others = [name for name in names if name != first]
                inputs[role.name] = first if index == 0 else (others[0] if others else first)
        raw = {p.name: default_value(p) for p in spec.params}
        output_mode, output_name = spec.default_output, ""

    needs_kinds = any(p.kind in ROW_KINDS or p.column_kinds for p in spec.params)
    columns_by_role: dict[str, list[str]] = {}
    kinds_by_role: dict[str, dict[str, str]] = {}
    for role in spec.inputs:
        chosen = inputs.get(role.name)
        chosen_list = chosen if isinstance(chosen, list) else [chosen]
        merged: list[str] = []
        kinds: dict[str, str] = {}
        for name in chosen_list:
            held = _find(tables, str(name or ""))
            if held is not None:
                merged += [str(c) for c in held.frame.columns if str(c) not in merged]
                if needs_kinds:
                    kinds = {**column_kinds(held.frame), **kinds}
        columns_by_role[role.name] = merged
        kinds_by_role[role.name] = kinds

    refreshers = {p.depends_on for p in spec.params if p.depends_on}
    fields = []
    for param in visible_params(spec.params, raw):
        kinds = kinds_by_role.get(param.from_role, {})
        options = option_columns(param, columns_by_role) or list(param.choices)
        if param.column_kinds:
            options = [column for column in options if kinds.get(column) in param.column_kinds]
        fields.append(
            FieldView(
                spec=param,
                value=raw.get(param.name),
                options=options,
                refresh=param.name in refreshers,
                kinds=kinds if param.kind in ROW_KINDS else {},
                row_options=ROW_OPTIONS.get(param.kind, {}),
                pair_options=list(columns_by_role.get(param.pair_role) or [])
                if param.pair_role
                else [],
            )
        )
    roles = [
        RoleView(
            role.name,
            role.label,
            role.help,
            role.multi,
            [str(v) for v in inputs.get(role.name)]
            if role.multi
            else [str(inputs.get(role.name) or "")],
        )
        for role in spec.inputs
    ]
    if output_mode == "new" and not output_name:
        output_name = suggested_output_name(spec, inputs, tables)
    first_role = spec.inputs[0].name if spec.inputs else "source"
    formula_kinds: dict[str, str] = {}
    if any(p.kind == ParamKind.EXPRESSION for p in spec.params):
        first = inputs.get(first_role)
        for name in first if isinstance(first, list) else [first]:
            held = _find(tables, str(name or ""))
            if held is not None:  # the first table that has a column decides its kind
                formula_kinds = {**ops_derive.formula_column_kinds(held.frame), **formula_kinds}
    return StepForm(
        spec=spec,
        roles=roles,
        fields=fields,
        table_names=names,
        output_mode=output_mode,
        output_name=output_name,
        columns=columns_by_role.get(first_role, []),
        editing=existing is not None,
        formula_kinds=formula_kinds,
    )


def read_step(operation: str, data, tables: dict[str, NamedFrame]) -> TransformStep:
    """The step the posted form describes. Raises the engine's TransformError subclasses
    (InvalidStepParamsError …) with a message for the user."""
    spec = get_operation(operation)
    inputs, raw = read_raw(spec, data)
    params = collect_params(spec.params, raw)
    output_mode = data.get("output_mode") or spec.default_output
    if output_mode == "new":
        output_name = data.get("output_name", "").strip()
    else:  # in place: the answer replaces the first input table
        first = inputs.get(spec.primary_role)
        output_name = (first[0] if isinstance(first, list) and first else first) or ""
    return make_step(operation, inputs, params, output_mode, str(output_name))
