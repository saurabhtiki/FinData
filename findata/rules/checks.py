"""Ready-made checks: a small form writes a rule's SQL, so nobody has to type SQL.

`build(kind, form, dataset)` turns a filled-in form into SQL (numbers go in as $settings, column
names are always quoted), a plain explanation, a suggested name and a suggested type (Error or
Flag). The form is kept with the rule (Rule.check_form) so the rule opens as its form again.

Every SQL reads the dataset through a `base` block that applies the "Only rows where" filter:

    WITH base AS (SELECT * FROM "Sales" WHERE <filter>)
    SELECT _row_key AS row_key, … FROM base …

Columns come from the dataset itself plus the linked datasets' columns ("customer_id.credit_limit").
"""

import csv
import logging
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

import pandas as pd

from ..models import Dataset, DatasetColumn, Rule
from . import frames, sources
from .sqlguard import parameters, quote

logger = logging.getLogger(__name__)

MAX_FILTERS = 10  # "Only rows where" lines
MAX_PICKED = 8  # columns one check may pick
MIN_OUTLIER_ROWS = 5  # a smaller group has no reliable "normal range"
SENSITIVITY = {"low": 4, "medium": 3, "high": 2.5}  # typical spreads away from the median
MAD_TO_SPREAD = 1.4826  # makes the median absolute deviation comparable to a standard deviation
NUMBER, TEXT, DATE_KIND, OTHER = "number", "text", "date", "other"
KIND_OF = {
    DatasetColumn.INTEGER: NUMBER,
    DatasetColumn.DECIMAL: NUMBER,
    DatasetColumn.DATE: DATE_KIND,
    DatasetColumn.DATETIME: DATE_KIND,
    DatasetColumn.TEXT: TEXT,
    DatasetColumn.BOOLEAN: OTHER,
}
BLANK_TESTS = (("blank", "is blank"), ("not_blank", "is not blank"))
# The tests a filter line offers, by the kind of its column (as in My Insights).
FILTER_TESTS = {
    NUMBER: (
        ("eq", "is"),
        ("ne", "is not"),
        ("gt", "is more than"),
        ("ge", "is at least"),
        ("lt", "is less than"),
        ("le", "is at most"),
        ("between", "is between"),
        *BLANK_TESTS,
    ),
    TEXT: (
        ("eq", "is"),
        ("ne", "is not"),
        ("in", "is one of"),
        ("not_in", "is not one of"),
        ("contains", "contains"),
        ("not_contains", "does not contain"),
        ("starts", "starts with"),
        ("ends", "ends with"),
        *BLANK_TESTS,
    ),
    DATE_KIND: (
        ("eq", "is on"),
        ("ne", "is not on"),
        ("lt", "is before"),
        ("gt", "is after"),
        ("le", "is on or before"),
        ("ge", "is on or after"),
        ("between", "is between"),
        *BLANK_TESTS,
    ),
    OTHER: (("yes", "is yes"), ("no", "is no"), *BLANK_TESTS),
}
# Saved before the tests depended on the column: still read, so such a rule can be changed.
OLD_FILTER_TESTS = (
    ("eq", "is"),
    ("ne", "is not"),
    ("gt", "is more than"),
    ("ge", "is at least"),
    ("lt", "is less than"),
    ("le", "is at most"),
    ("contains", "contains"),
    *BLANK_TESTS,
)
NO_VALUE_TESTS = ("blank", "not_blank", "yes", "no")
MAX_ONE_OF = 50  # values in one "is one of" line
COMPARE_SQL = {"eq": "=", "ne": "<>", "gt": ">", "ge": ">=", "lt": "<", "le": "<="}


class CheckProblem(Exception):
    """The form can't make a check yet. The message is shown to the user as it is."""


@dataclass
class FormField:
    """One box of a check's form."""

    name: str
    label: str
    # column | columns | number | text | choice | tick | formula | other_dataset (another
    # dataset, or another table on Transform) | pairs (this column = that column of the other)
    kind: str
    help: str = ""
    columns: str = "any"  # which columns a picker offers: number | date | text | any
    required: bool = False
    default: object = ""
    choices: tuple = ()  # ((value, label), …) for a choice
    placeholder: str = ""
    show_if: tuple = ()  # (other field, (values…)): shown only when that field has one of them
    source: str = "main"  # main | other: whose columns a picker offers
    # (column field, (kinds…)): shown only when the column picked there is of one of these
    # kinds, e.g. "Allowed difference" only for a number column
    show_kind: tuple = ()


@dataclass
class Check:
    kind: str
    title: str
    summary: str
    examples: str
    fields: list[FormField]
    suggests: str = Rule.FLAG  # the type this check usually is: Error or Flag
    has_amount: bool = True  # offers "Amount at stake" (not when the amount is a group total)
    filter_label: str = "Only rows where"  # Custom filter: its lines are the test itself


@dataclass
class CheckGroup:
    """A tab of the check picker, e.g. 💰 Amounts that stand out."""

    key: str
    icon: str
    title: str
    hint: str
    kinds: tuple


@dataclass
class Built:
    """What a filled-in form makes: SQL plus the words around it."""

    sql: str
    settings: dict
    explanation: str
    name: str
    suggests: str = Rule.FLAG


@dataclass
class Picker:
    """A column a form box may offer: own or from a linked dataset."""

    name: str
    label: str
    kind: str  # number | text | date | other
    linked: bool = False
    has_time: bool = False  # a date column that also holds times (e.g. 2026-03-02 21:30)


CHECKS: dict[str, Check] = {}


def _add(check: Check) -> None:
    CHECKS[check.kind] = check


_add(
    Check(
        "limit",
        "Limit",
        "Finds rows where a number is below, above or outside a limit.",
        "Cash balance below 0; discount above 20%; credit used above the customer's credit limit "
        "(pick Customer › Credit limit as the limit column).",
        [
            FormField("column", "Number to test", "column", "e.g. Cash balance.", NUMBER, True),
            FormField(
                "test",
                "Broken when it is",
                "choice",
                "",
                choices=(("below", "below"), ("above", "above"), ("outside", "outside a range")),
                default="below",
            ),
            FormField(
                "limit",
                "Limit",
                "number",
                "e.g. 0. For a range, the lowest allowed value.",
                required=True,
                default=0,
            ),
            FormField(
                "limit_high",
                "Highest allowed",
                "number",
                "The highest value that is fine, e.g. 100.",
                show_if=("test", ("outside",)),
            ),
        ],
        suggests=Rule.ERROR,
    )
)
_add(
    Check(
        "blank",
        "Missing value",
        "Finds rows where any of the columns you pick is blank.",
        "Sale without a GSTIN; payment without a bank reference.",
        [
            FormField(
                "columns",
                "These must not be blank",
                "columns",
                "Pick one or more columns.",
                required=True,
            )
        ],
        suggests=Rule.ERROR,
    )
)
_add(
    Check(
        "duplicate",
        "Duplicate",
        "Finds rows that repeat on the columns you pick. Blank values never count as a match.",
        "Same bill number entered twice; same customer + bill no. + date.",
        [
            FormField(
                "columns",
                "Rows are the same when these match",
                "columns",
                "e.g. Customer + Bill no.",
                required=True,
            )
        ],
        suggests=Rule.ERROR,
    )
)
_add(
    Check(
        "outlier",
        "Outlier",
        "Works out the normal range of a number from the data itself and finds values far "
        "outside it. Groups with fewer than 5 rows are skipped.",
        "A rate far above the item's usual rate; an unusually big expense.",
        [
            FormField("column", "Number", "column", "e.g. Rate.", NUMBER, True),
            FormField(
                "per",
                "Per",
                "columns",
                "Optional, e.g. Item: each item gets its own normal range.",
            ),
            FormField(
                "sensitivity",
                "Sensitivity",
                "choice",
                "High finds more rows (smaller differences).",
                choices=(("low", "Low (fewest)"), ("medium", "Medium"), ("high", "High")),
                default="medium",
            ),
            FormField(
                "direction",
                "Look for values",
                "choice",
                "",
                choices=(("either", "below or above"), ("above", "above"), ("below", "below")),
                default="either",
            ),
        ],
    )
)
_add(
    Check(
        "top_rows",
        "Top N rows",
        "Lists the N rows with the highest or lowest value of a column.",
        "The 5 sales with the lowest margin; the 10 biggest payments. Add “Only rows where” to "
        "narrow it, e.g. Status is Open.",
        [
            FormField("column", "Number", "column", "e.g. Margin %.", NUMBER, True),
            FormField(
                "way",
                "Take the",
                "choice",
                "",
                choices=(("lowest", "lowest"), ("highest", "highest")),
                default="lowest",
            ),
            FormField("n", "How many (N)", "number", "e.g. 5.", required=True, default=5),
        ],
    )
)
_add(
    Check(
        "top_groups",
        "Top N groups",
        "Adds up a number (or counts rows) per group and lists the N biggest groups.",
        "The 5 customers with the most overdue amount; the 10 vendors we pay most.",
        [
            FormField(
                "by",
                "Group by",
                "column",
                "e.g. Customer. Each value is one finding.",
                required=True,
            ),
            FormField(
                "measure",
                "Measure",
                "choice",
                "",
                choices=(("sum", "total of a column"), ("count", "number of rows")),
                default="sum",
            ),
            FormField(
                "column",
                "Of",
                "column",
                "e.g. Overdue amount.",
                NUMBER,
                True,
                show_if=("measure", ("sum",)),
            ),
            FormField("n", "How many (N)", "number", "e.g. 5.", required=True, default=5),
        ],
        has_amount=False,
    )
)

AMOUNT = FormField(
    "amount",
    "Amount at stake",
    "column",
    "Optional. The money each found row puts at risk, e.g. Bill amount. Shown with every "
    "finding as its Amount.",
    NUMBER,
)

# The picker's tabs. A kind not built yet is left out of its tab.
CHECK_GROUPS = (
    CheckGroup(
        "row",
        "🔍",
        "Wrong or missing data in a row",
        "e.g. a bad GSTIN, an empty field, a weekend date, maker = approver",
        ("custom", "calculation", "format", "blank", "keyword", "date", "two_columns"),
    ),
    CheckGroup(
        "amounts",
        "💰",
        "Amounts that stand out",
        "e.g. below a limit, round amounts, far above the usual",
        ("limit", "round", "outlier", "compare", "ratio"),
    ),
    CheckGroup(
        "repeats",
        "👯",
        "Repeats and look-alikes",
        "e.g. the same bill twice, one bank account for two vendors",
        ("duplicate", "similar", "shared", "opposite"),
    ),
    CheckGroup(
        "missing",
        "🔗",
        "Something missing",
        "e.g. a skipped bill number, an order with no invoice",
        ("gap", "missing_match"),
    ),
    CheckGroup(
        "time",
        "📈",
        "Over time and big players",
        "e.g. a sudden rise, old unpaid bills, the biggest customers",
        ("trend", "ageing", "new_value", "quiet", "top", "top_rows", "top_groups"),
    ),
)


def grouped_checks() -> list[tuple[CheckGroup, list[Check]]]:
    """Each group with its checks (empty groups left out); a check in no group goes last."""
    placed = {kind for group in CHECK_GROUPS for kind in group.kinds}
    groups = [
        (group, [CHECKS[kind] for kind in group.kinds if kind in CHECKS]) for group in CHECK_GROUPS
    ]
    rest = [check for kind, check in CHECKS.items() if kind not in placed]
    if rest:
        groups.append((CheckGroup("other", "🧩", "Other checks", "", ()), rest))
    return [(group, found) for group, found in groups if found]


def form_fields(check: Check) -> list[FormField]:
    """The check's own boxes, then Amount at stake (unless the check has its own amount)."""
    return check.fields + ([AMOUNT] if check.has_amount else [])


# ---------- columns ----------


def pickers(dataset: Dataset) -> dict[str, Picker]:
    """The columns a form may use, by name: the dataset's own, then the linked datasets'.
    For a Transform table (FrameTarget): its own columns, typed by what they hold."""
    if isinstance(dataset, frames.FrameTarget):
        return _frame_pickers(dataset.frame)
    found = _column_pickers(dataset)
    for item in sources.link_columns(dataset):
        found[item["name"]] = Picker(
            item["name"],
            item["label"],
            KIND_OF[item["data_type"]],
            linked=True,
            has_time=item["data_type"] == DatasetColumn.DATETIME,
        )
    return found


def _column_pickers(dataset: Dataset) -> dict[str, Picker]:
    return {
        column.name: Picker(
            column.name,
            column.label,
            KIND_OF[column.data_type],
            has_time=column.data_type == DatasetColumn.DATETIME,
        )
        for column in dataset.columns.all()
    }


def _frame_pickers(frame) -> dict[str, Picker]:
    return {
        str(name): Picker(
            str(name),
            str(name),
            frames.kind_of(frame[name]),
            has_time=bool(
                pd.api.types.is_datetime64_any_dtype(frame[name])
                and (frame[name].dropna().dt.normalize() != frame[name].dropna()).any()
            ),
        )
        for name in frame.columns
    }


def others(dataset: Dataset) -> list[str]:
    """What "Other data" may pick: the company's other datasets, or the page's other tables."""
    if isinstance(dataset, frames.FrameTarget):
        return [name for name in dataset.tables if name != dataset.name]
    return list(
        Dataset.objects.filter(company_key=dataset.company_key)
        .exclude(pk=dataset.pk)
        .order_by("name")
        .values_list("name", flat=True)
    )


def other_pickers(dataset: Dataset, name: str) -> dict[str, Picker]:
    """The columns of the other dataset (or table) called `name`; {} when there is none."""
    if not name or name not in others(dataset):
        return {}
    if isinstance(dataset, frames.FrameTarget):
        return _frame_pickers(dataset.tables[name])
    return _column_pickers(Dataset.objects.get(company_key=dataset.company_key, name=name))


def _column(form: dict, name: str, label: str, wanted: str, available: dict) -> Picker:
    picked = available.get(str(form.get(name) or "").strip())
    if picked is None:
        raise CheckProblem(f"Pick a column for “{label}”.")
    if wanted != "any" and picked.kind != wanted:
        raise CheckProblem(f"“{label}” needs a {wanted} column, but {picked.label} is not one.")
    return picked


def _columns(form: dict, name: str, label: str, available: dict, required: bool) -> list[Picker]:
    raw = form.get(name) or []
    names = [raw] if isinstance(raw, str) else list(raw)
    names = [item for item in dict.fromkeys(str(item).strip() for item in names) if item]
    if required and not names:
        raise CheckProblem(f"Pick at least one column for “{label}”.")
    unknown = [item for item in names if item not in available]
    if unknown:
        raise CheckProblem(f"“{unknown[0]}” is not a column of this dataset.")
    if len(names) > MAX_PICKED:
        raise CheckProblem(f"Pick at most {MAX_PICKED} columns for “{label}”.")
    return [available[item] for item in names]


def _number(form: dict, name: str, label: str, required: bool = True) -> float | None:
    text = str(form.get(name) if form.get(name) is not None else "").strip().replace(",", "")
    if not text:
        if required:
            raise CheckProblem(f"Type a number for “{label}”.")
        return None
    try:
        value = Decimal(text)
    except InvalidOperation as error:
        raise CheckProblem(f"“{label}” must be a number, e.g. 100. You typed “{text}”.") from error
    if not value.is_finite():
        raise CheckProblem(f"“{label}” must be a number, e.g. 100.")
    return float(value)


def _choice(form: dict, field_: FormField) -> str:
    value = str(form.get(field_.name) or field_.default)
    if value not in {key for key, _ in field_.choices}:
        raise CheckProblem(f"Pick one of the choices for “{field_.label}”.")
    return value


def _blank(picker: Picker) -> str:
    column = quote(picker.name)
    if picker.kind == TEXT:
        return f"({column} IS NULL OR trim({column}) = '')"
    return f"{column} IS NULL"


def _shown(number: float) -> str:
    return f"{number:,.10g}"


def _amount(form: dict, available: dict, default: str = "CAST(NULL AS DOUBLE)") -> str:
    """The SQL of a found row's amount: the "Amount at stake" column when one is picked, else
    the check's own number (or none)."""
    if not str(form.get("amount") or "").strip():
        return default
    picked = _column(form, "amount", "Amount at stake", NUMBER, available)
    return f"CAST({quote(picked.name)} AS DOUBLE)"


NO_AMOUNT = "CAST(NULL AS DOUBLE)"
MAX_PAIRS = 3  # "Match rows on" lines


def _maybe_column(form: dict, name: str, label: str, wanted: str, available: dict):
    """The picked column, or None when the box was left empty."""
    if not str(form.get(name) or "").strip():
        return None
    return _column(form, name, label, wanted, available)


def _words(form: dict, name: str) -> str:
    """A text box, with runs of spaces made one."""
    return " ".join(str(form.get(name) or "").split())


def _whole(form: dict, name: str, label: str, low: int = 1, high: int | None = None) -> int:
    """A whole number box, e.g. "How many days" (low to high)."""
    value = _number(form, name, label)
    if value != int(value) or value < low or (high is not None and value > high):
        top = f" to {high}" if high is not None else " or more"
        raise CheckProblem(f"“{label}” must be a whole number from {low}{top}.")
    return int(value)


def _at_least_zero(form: dict, name: str, label: str, required: bool = False) -> float | None:
    value = _number(form, name, label, required)
    if value is not None and value < 0:
        raise CheckProblem(f"“{label}” must not be below 0.")
    return value


def _day(form: dict, name: str, label: str, required: bool = True) -> date | None:
    text = _words(form, name)
    if not text:
        if required:
            raise CheckProblem(f"Type a date for “{label}”, e.g. 2026-04-01.")
        return None
    try:
        return date.fromisoformat(text)
    except ValueError as error:
        raise CheckProblem(
            f"“{label}” needs a date like 2026-04-01. You typed “{text}”."
        ) from error


def _fmt(expression: str) -> str:
    """A number as readable text: 19,800 or 1,234.56 ('?' when empty)."""
    value = f"CAST({expression} AS DOUBLE)"
    return (
        f"coalesce(CASE WHEN {value} = trunc({value}) AND abs({value}) < 1e15 "
        f"THEN format('{{:,}}', CAST({value} AS BIGINT)) ELSE format('{{:,.2f}}', {value}) END, '?')"
    )


def _text_of(expression: str) -> str:
    return f"coalesce(CAST({expression} AS VARCHAR), '(blank)')"


def _blank_of(expression: str) -> str:
    """Blank for any kind of value: empty, or text of only spaces."""
    return f"({expression} IS NULL OR trim(CAST({expression} AS VARCHAR)) = '')"


def _loose(expression: str) -> str:
    """A value as text with case and spaces ignored: "ABC 1" → "abc1"."""
    return f"lower(regexp_replace(CAST({expression} AS VARCHAR), '\\s+', '', 'g'))"


def _match_key(expression: str, this: Picker, that: Picker, loose: bool = True) -> str:
    """How a "Match rows on" value is compared: two number columns as numbers (100 = 100.00),
    otherwise as text, with case and spaces ignored when `loose`."""
    if this.kind == that.kind == NUMBER:
        return f"CAST({expression} AS DOUBLE)"
    return _loose(expression) if loose else f"CAST({expression} AS VARCHAR)"


def _day_of(picker: Picker) -> str:
    """A date column as a DATE (a date with times is cut to its day)."""
    return f"CAST({quote(picker.name)} AS DATE)"


def _other(form: dict, dataset, label: str, required: bool) -> tuple[str, dict] | None:
    """(name, its columns) of the other dataset picked in the "other" box, or None."""
    name = str(form.get("other") or "").strip()
    if not name:
        if required:
            raise CheckProblem(f"Pick the data for “{label}”.")
        return None
    if name not in others(dataset):
        logger.info("Check refused: other data %r not found", name[:100])
        raise CheckProblem(f"“{name}” is not one of the other data you can pick.")
    return name, other_pickers(dataset, name)


def _pairs(form: dict, label: str, available: dict, theirs: dict) -> list[tuple[Picker, Picker]]:
    """The "Match rows on" lines: [(this column, that column of the other data)]."""
    raw = form.get("match") or []
    if not isinstance(raw, list | tuple):
        raise CheckProblem(f"The “{label}” lines were lost. Fill them in again.")
    pairs = []
    for line in list(raw)[:MAX_PAIRS]:
        if not isinstance(line, list | tuple) or len(line) != 2:
            raise CheckProblem(f"The “{label}” lines were lost. Fill them in again.")
        mine, other = (str(item or "").strip() for item in line)
        if not mine and not other:
            continue
        if not mine or not other:
            raise CheckProblem(f"“{label}”: pick a column on both sides of each line.")
        if mine not in available or other not in theirs:
            logger.info("Check refused: match pair %r = %r not found", mine[:50], other[:50])
            raise CheckProblem(f"“{label}”: a picked column is not there any more.")
        pairs.append((available[mine], theirs[other]))
    if not pairs:
        raise CheckProblem(f"“{label}”: pick at least one pair of columns, e.g. Bill no = Bill no.")
    return pairs


# ---------- the "Only rows where" filter ----------


def _typed(text: str, picker: Picker, label: str):
    """The filter's value as the column's own kind, so DuckDB compares numbers with numbers."""
    text = text.strip()
    if picker.kind == NUMBER:
        return _number({"v": text}, "v", label)
    if picker.kind == DATE_KIND:  # kept as text: a rule's settings are saved as JSON
        try:
            return date.fromisoformat(text).isoformat()
        except ValueError as error:
            raise CheckProblem(
                f"“{label}” needs a date like 2026-04-01. You typed “{text}”."
            ) from error
    return text


def filter_tests(kind: str) -> dict:
    """{test: words} a line on a column of this kind may use, old saved tests included."""
    return {**dict(OLD_FILTER_TESTS), **dict(FILTER_TESTS.get(kind, ()))}


def one_of_values(text: str) -> list[str]:
    """The values of an "is one of" line: separated by commas; a value with a comma goes in
    double quotes, e.g. Pune, "Mumbai, West"."""
    try:
        parts = next(csv.reader([text], skipinitialspace=True), [])
    except csv.Error:
        parts = text.split(",")
    return [part.strip() for part in parts if part.strip()][:MAX_ONE_OF]


def read_filters(form: dict, available: dict) -> list[dict]:
    """The filled-in "Only rows where" lines, as [{column, op, value, value2, any}]: value2 is
    the "to" of between; any = the line is in "Any one of these". Empty lines are dropped."""
    raw = form.get("filters") or []
    if not isinstance(raw, list | tuple) or not all(isinstance(line, dict) for line in raw):
        logger.info("Check refused: filters are not a list of lines")
        raise CheckProblem("The “Only rows where” lines were lost. Fill them in again.")
    every_test = {key for tests in FILTER_TESTS.values() for key, _ in tests}
    lines = []
    for line in raw[:MAX_FILTERS]:
        name = str(line.get("column") or "").strip()
        operator = str(line.get("op") or "").strip()
        if operator and operator not in every_test:  # checked on blank lines too
            logger.info("Check refused: unknown filter test %r", operator[:50])
            raise CheckProblem("Pick what the “Only rows where” test should do.")
        if not name:
            continue
        if name not in available:
            logger.info("Check refused: filter column %r not found", name[:100])
            raise CheckProblem(f"“{name}” is not a column of this dataset.")
        picker = available[name]
        if operator not in filter_tests(picker.kind):
            logger.info("Check refused: test %r on a %s column", operator[:50], picker.kind)
            raise CheckProblem(f"Pick a test for “{picker.label}” in the “Only rows where” lines.")
        value = str(line.get("value") or "").strip()
        value2 = str(line.get("value2") or "").strip() if operator == "between" else ""
        phrase = f"{picker.label} {filter_tests(picker.kind)[operator]}"
        if operator == "between":
            if not value and not value2:
                logger.info("Check refused: between with no from or to on %s", name[:100])
                raise CheckProblem(f"Type a “from” or a “to” for “{phrase}”.")
        elif operator in ("in", "not_in"):
            if not one_of_values(value):
                logger.info("Check refused: no values for %s on %s", operator, name[:100])
                raise CheckProblem(f"Type the values for “{phrase}”, separated by commas.")
        elif operator not in NO_VALUE_TESTS and not value:
            logger.info("Check refused: no value for %s on %s", operator, name[:100])
            raise CheckProblem(f"Type a value for “{phrase}”.")
        lines.append(
            {
                "column": name,
                "op": operator,
                "value": "" if operator in NO_VALUE_TESTS else value,
                "value2": value2,
                "any": bool(line.get("any")),
            }
        )
    return lines


def _line_sql(line: dict, picker: Picker, key: str, settings: dict) -> tuple[str, str]:
    """(SQL test, words) for one filter line. Its values go in as $<key>, $<key>_2 …"""
    column, operator = quote(picker.name), line["op"]
    phrase = f"{picker.label} {filter_tests(picker.kind)[operator]}"
    text = f"lower(CAST({column} AS VARCHAR))"  # text tests ignore capitals: "pune" finds "Pune"
    if operator in ("blank", "not_blank"):
        return (_blank(picker) if operator == "blank" else f"NOT {_blank(picker)}"), phrase
    if operator in ("yes", "no"):
        truth = "TRUE" if operator == "yes" else "FALSE"
        return f"TRY_CAST({column} AS BOOLEAN) IS {truth}", phrase
    if operator in ("in", "not_in"):
        values = one_of_values(line["value"])
        marks = []
        for position, value in enumerate(values, start=1):
            settings[f"{key}_{position}"] = value
            marks.append(f"lower(${key}_{position})")
        listed = f"{text} IN ({', '.join(marks)})"
        sql = listed if operator == "in" else f"({column} IS NULL OR NOT {listed})"
        return sql, f"{phrase} {', '.join(values)}"
    if operator in ("contains", "not_contains", "starts", "ends"):
        settings[key] = line["value"]
        function = {"starts": "starts_with", "ends": "ends_with"}.get(operator, "contains")
        found = f"{function}({text}, lower(${key}))"
        sql = f"({column} IS NULL OR NOT {found})" if operator == "not_contains" else found
        return sql, f"{phrase} {line['value']}"
    if picker.kind == TEXT and operator in ("eq", "ne"):
        settings[key] = line["value"]
        if operator == "eq":
            return f"{text} = lower(${key})", f"{phrase} {line['value']}"
        return f"({column} IS NULL OR {text} <> lower(${key}))", f"{phrase} {line['value']}"
    is_date = picker.kind == DATE_KIND
    left = f"CAST({column} AS DATE)" if is_date else column

    def bound(name: str, value: str) -> str:
        settings[name] = _typed(value, picker, phrase)
        return f"CAST(${name} AS DATE)" if is_date else f"${name}"

    if operator == "between":
        parts, shown = [], []
        if line["value"]:
            parts.append(f"{left} >= {bound(key, line['value'])}")
            shown.append(f"from {line['value']}")
        if line["value2"]:
            parts.append(f"{left} <= {bound(f'{key}_2', line['value2'])}")
            shown.append(f"to {line['value2']}")
        return "(" + " AND ".join(parts) + ")", f"{picker.label} is {' '.join(shown)}"
    return (
        f"{left} {COMPARE_SQL[operator]} {bound(key, line['value'])}",
        f"{phrase} {line['value']}",
    )


def _filter_sql(lines: list[dict], available: dict, settings: dict) -> tuple[str, str]:
    """(WHERE text, words for the explanation). Every line of "All of these must match" must
    pass, and one line of "Any one of these" (a lone line there must pass too)."""
    every, anyone = [], []
    for number, line in enumerate(lines, start=1):
        made = _line_sql(line, available[line["column"]], f"f{number}", settings)
        (anyone if line.get("any") else every).append(made)
    if len(anyone) == 1:
        every, anyone = every + anyone, []
    tests = [sql for sql, _ in every]
    words = " and ".join(phrase for _, phrase in every)
    if anyone:
        tests.append("(" + " OR ".join(sql for sql, _ in anyone) + ")")
        either = " or ".join(phrase for _, phrase in anyone)
        words = f"{words}, and either {either}" if words else either
    return " AND ".join(tests), words


# ---------- each check's SQL ----------


def _limit(form, available, base, settings, dataset=None):
    picked = _column(form, "column", "Number to test", NUMBER, available)
    test = _choice(form, CHECKS["limit"].fields[1])
    column = quote(picked.name)
    low = _number(form, "limit", "Limit")
    settings["limit"] = low
    if test == "outside":
        high = _number(form, "limit_high", "Highest allowed")
        if high < low:
            raise CheckProblem("“Highest allowed” must not be less than the limit.")
        settings["limit_high"] = high
        where = f"{column} < $limit OR {column} > $limit_high"
        rule = f"outside {_shown(low)} to {_shown(high)}"
        message = (
            f"{_text(picked.label + ' is ')} || CAST({column} AS VARCHAR) || "
            f"{_text(f' (allowed {_shown(low)} to {_shown(high)})')}"
        )
    else:
        sign = "<" if test == "below" else ">"
        where = f"{column} {sign} $limit"
        rule = f"{test} {_shown(low)}"
        message = (
            f"{_text(picked.label + ' is ')} || CAST({column} AS VARCHAR) || "
            f"{_text(f' ({test} {_shown(low)})')}"
        )
    sql = (
        f"{base}\nSELECT _row_key AS row_key, {message} AS message, "
        f"{_amount(form, available, f'CAST({column} AS DOUBLE)')} AS amount\n"
        f"FROM base\nWHERE {where}\nORDER BY _row_key"
    )
    return sql, f"{picked.label} is {rule}", f"{picked.label} {rule}"


def _blank_check(form, available, base, settings, dataset=None):
    picked = _columns(form, "columns", "These must not be blank", available, True)
    parts = ", ".join(f"CASE WHEN {_blank(item)} THEN {_text(item.label)} END" for item in picked)
    where = " OR ".join(_blank(item) for item in picked)
    sql = (
        f"{base}\nSELECT _row_key AS row_key, 'Blank: ' || concat_ws(', ', {parts}) AS message,\n"
        f"  {_amount(form, available)} AS amount\nFROM base\nWHERE {where}\nORDER BY _row_key"
    )
    names = ", ".join(item.label for item in picked)
    return sql, f"Any of {names} is blank", f"{names} missing"


def _duplicate(form, available, base, settings, dataset=None):
    picked = _columns(form, "columns", "Rows are the same when these match", available, True)
    names = ", ".join(item.label for item in picked)
    partition = ", ".join(quote(item.name) for item in picked)
    present = " AND ".join(f"NOT {_blank(item)}" for item in picked)
    shown = ", ".join(f"CAST({quote(item.name)} AS VARCHAR)" for item in picked)
    sql = (
        f"{base}\nSELECT _row_key AS row_key,\n"
        f"  {_text(f'Same {names} as ')} || (_same - 1) || ' other row(s)' AS message,\n"
        f"  concat_ws(' | ', {shown}) AS details,\n  {_amount(form, available)} AS amount\n"
        f"FROM (\n  SELECT *, count(*) OVER (PARTITION BY {partition}) AS _same\n"
        f"  FROM base WHERE {present}\n) AS counted\nWHERE _same > 1\nORDER BY details, _row_key"
    )
    return sql, f"Two or more rows have the same {names}", f"Duplicate {names}"


def _outlier(form, available, base, settings, dataset=None):
    picked = _column(form, "column", "Number", NUMBER, available)
    per = _columns(form, "per", "Per", available, False)
    fields = CHECKS["outlier"].fields
    level = _choice(form, fields[2])
    direction = _choice(form, fields[3])
    settings["times"] = SENSITIVITY[level]
    settings["min_rows"] = MIN_OUTLIER_ROWS
    value = f"CAST({quote(picked.name)} AS DOUBLE)"
    partition = f"PARTITION BY {', '.join(quote(item.name) for item in per)}" if per else ""
    away = {"either": "abs(_gap)", "above": "_gap", "below": "-_gap"}[direction]
    sql = (
        f"{base}\n, middle AS (\n  SELECT *, {value} AS _value,\n"
        f"    median({value}) OVER ({partition}) AS _usual,\n"
        f"    count({value}) OVER ({partition}) AS _rows\n"
        f"  FROM base WHERE {value} IS NOT NULL\n)\n"
        f", spread AS (\n  SELECT *, _value - _usual AS _gap,\n"
        f"    median(abs(_value - _usual)) OVER ({partition}) AS _spread\n  FROM middle\n)\n"
        f"SELECT _row_key AS row_key,\n"
        f"  {_text(picked.label + ' is ')} || CAST(_value AS VARCHAR) || ' but usually about ' "
        f"|| CAST(round(_usual, 2) AS VARCHAR) AS message,\n"
        f"  {_amount(form, available, '_value')} AS amount\n"
        f"FROM spread\nWHERE _rows >= $min_rows AND _spread > 0\n"
        f"  AND {away} > $times * {MAD_TO_SPREAD} * _spread\nORDER BY _row_key"
    )
    where = f" per {', '.join(item.label for item in per)}" if per else ""
    side = {"either": "far from", "above": "far above", "below": "far below"}[direction]
    return sql, f"{picked.label} is {side} its usual value{where}", f"{picked.label} outlier"


def _top_rows(form, available, base, settings, dataset=None):
    picked = _column(form, "column", "Number", NUMBER, available)
    way = _choice(form, CHECKS["top_rows"].fields[1])
    count = int(_number(form, "n", "How many (N)"))
    if count < 1:
        raise CheckProblem("“How many (N)” must be 1 or more.")
    settings["n"] = count
    column = quote(picked.name)
    order = "ASC" if way == "lowest" else "DESC"
    sql = (
        f"{base}\nSELECT _row_key AS row_key,\n"
        f"  'No. ' || _rank || {_text(f' {way} {picked.label}: ')} || CAST({column} AS VARCHAR)"
        " AS message,\n"
        f"  {_amount(form, available, f'CAST({column} AS DOUBLE)')} AS amount\n"
        f"FROM (\n  SELECT *, row_number() OVER (ORDER BY {column} {order}, _row_key) AS _rank\n"
        f"  FROM base WHERE {column} IS NOT NULL\n) AS ranked\nWHERE _rank <= $n\nORDER BY _rank"
    )
    return (
        sql,
        f"The {count} rows with the {way} {picked.label}",
        f"Top {count} {way} {picked.label}",
    )


def _top_groups(form, available, base, settings, dataset=None):
    by = _column(form, "by", "Group by", "any", available)
    fields = CHECKS["top_groups"].fields
    measure = _choice(form, fields[1])
    count = int(_number(form, "n", "How many (N)"))
    if count < 1:
        raise CheckProblem("“How many (N)” must be 1 or more.")
    settings["n"] = count
    group = quote(by.name)
    if measure == "sum":
        picked = _column(form, "column", "Of", NUMBER, available)
        total, what = f"sum(CAST({quote(picked.name)} AS DOUBLE))", f"total {picked.label}"
    else:
        total, what = "count(*)", "number of rows"
    sql = (
        f"{base}\nSELECT row_key, TRUE AS is_group,\n"
        f"  'No. ' || _rank || {_text(f' by {what}: ')} || CAST(_total AS VARCHAR) AS message,\n"
        f"  CAST(_total AS DOUBLE) AS amount\n"
        f"FROM (\n  SELECT CAST({group} AS VARCHAR) AS row_key, {total} AS _total,\n"
        f"    row_number() OVER (ORDER BY {total} DESC, CAST({group} AS VARCHAR)) AS _rank\n"
        f"  FROM base WHERE NOT {_blank(by)}\n  GROUP BY CAST({group} AS VARCHAR)\n"
        f") AS ranked\nWHERE _rank <= $n\nORDER BY _rank"
    )
    return sql, f"The {count} {by.label} values with the highest {what}", f"Top {count} {by.label}"


def _text(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


BUILDERS = {
    "limit": _limit,
    "blank": _blank_check,
    "duplicate": _duplicate,
    "outlier": _outlier,
    "top_rows": _top_rows,
    "top_groups": _top_groups,
}


def build(kind: str, form: dict, dataset: Dataset) -> Built:
    """Make the rule's SQL from a filled-in form. Raises CheckProblem (message for the user)."""
    check = CHECKS.get(kind)
    if check is None:
        logger.info("Check refused: unknown kind %r", kind)
        raise CheckProblem("Pick one of the checks.")
    if not isinstance(form, dict):
        logger.info("Check refused: the form is a %s, not a dict", type(form).__name__)
        raise CheckProblem("The form was lost. Fill it in again.")
    available = pickers(dataset)
    filters = read_filters(form, available)
    settings: dict = {}
    where, filter_words = _filter_sql(filters, available, settings)
    base = f"WITH base AS (SELECT * FROM {quote(dataset.name)}" + (
        f" WHERE {where})" if where else ")"
    )
    sql, explanation, name = BUILDERS[kind](form, available, base, settings, dataset)
    if filter_words and check.filter_label == "Only rows where":  # not Custom filter's own test
        explanation += f", only for rows where {filter_words}"
    if len(name) > 100:
        name = name[:97] + "…"
    # a number the SQL does not use must not be sent as a setting
    used = set(parameters(sql))
    settings = {key: value for key, value in settings.items() if key in used}
    logger.info("Check %s built for dataset %s", kind, dataset.pk)
    return Built(sql, settings, explanation, name, check.suggests)


# The other checks live in their own modules and add themselves to CHECKS and BUILDERS.
from . import check_across, check_rows  # noqa: F401
