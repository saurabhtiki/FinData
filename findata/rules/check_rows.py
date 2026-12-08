"""Ready-made checks, part 1: one row at a time, and amounts that stand out.

Custom filter, Wrong calculation, Wrong format, Keyword, Date check, Same value in two columns,
Round amount, Compare with the usual value and Ratio. Each adds itself to checks.CHECKS and
checks.BUILDERS. Like every check, the SQL reads the dataset through the `base` block (the
"Only rows where" lines already applied); numbers and typed texts go in as $settings.
"""

import logging
import re
from datetime import time

from ..core.formula import Fields, FormulaError, compile_formula
from ..models import Rule
from .checks import (
    BUILDERS,
    CHECKS,
    DATE_KIND,
    NUMBER,
    OTHER,
    TEXT,
    Check,
    CheckProblem,
    FormField,
    Picker,
    _add,
    _amount,
    _at_least_zero,
    _blank_of,
    _choice,
    _column,
    _columns,
    _day,
    _day_of,
    _filter_sql,
    _fmt,
    _loose,
    _match_key,
    _maybe_column,
    _number,
    _other,
    _pairs,
    _shown,
    _text,
    _text_of,
    _whole,
    _words,
    read_filters,
)
from .sqlguard import quote

logger = logging.getLogger(__name__)

FORMATS = {
    "gstin": ("GSTIN", r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$"),
    "pan": ("PAN", r"^[A-Z]{5}[0-9]{4}[A-Z]$"),
    "ifsc": ("IFSC", r"^[A-Z]{4}0[A-Z0-9]{6}$"),
    "email": ("Email", r"^[^@\s]+@[^@\s]+\.[^@\s]+$"),
    "mobile": ("Mobile number", r"^(\+91[\-\s]?|0)?[6-9][0-9]{9}$"),
}
MAX_PATTERN = 300
MAX_KEYWORDS = 50
MAX_HISTORY_MONTHS = 120
DIRECTIONS = (("below", "below"), ("above", "above"), ("either", "below or above"))
PERIOD_END = {
    "month": "last_day({0})",
    "quarter": "last_day(CAST(date_trunc('quarter', {0}) AS DATE) + INTERVAL 2 MONTH)",
    "fy": "make_date(year({0}) + CASE WHEN month({0}) >= 4 THEN 1 ELSE 0 END, 3, 31)",
    "year": "make_date(year({0}), 12, 31)",
}
PERIODS = (
    ("month", "month"),
    ("quarter", "quarter"),
    ("fy", "financial year (April to March)"),
    ("year", "calendar year"),
)
PERIOD_WORDS = {"month": "month", "quarter": "quarter", "fy": "financial year", "year": "year"}
STAT_SQL = {"avg": "avg", "median": "median", "min": "min", "max": "max", "mode": "mode"}
STAT_WORDS = {
    "avg": "average",
    "median": "median",
    "min": "lowest",
    "max": "highest",
    "mode": "most common value",
    "last": "last value",
}
FORMULA_KIND = {NUMBER: "number", TEXT: "text", DATE_KIND: "date", OTHER: "boolean"}
KIND_WORDS = {NUMBER: "a number", TEXT: "text", DATE_KIND: "a date", OTHER: "yes/no"}
FORMULA_WORDS = {"number": NUMBER, "text": TEXT, "date": DATE_KIND, "yes/no": OTHER}
ISBLANK_REF = re.compile(r"ISBLANK\s*\(\s*\[((?:[^\]]|\]\])+)\]\s*\)", re.IGNORECASE)

PCT = FormField(
    "pct",
    "By more than %",
    "number",
    "Optional. If both this and the amount are filled in, both must be crossed.",
    placeholder="e.g. 15",
)
BY_AMOUNT = FormField(
    "by_amount",
    "By more than (amount)",
    "number",
    "Optional. Stops tiny differences from being found.",
    placeholder="e.g. 1,000",
)


def field_of(kind: str, name: str) -> FormField:
    return next(item for item in CHECKS[kind].fields if item.name == name)


def thresholds(form: dict, settings: dict, diff: str, pct: str) -> tuple[str, str]:
    """(SQL, words) for "Flag when it is below / above" with the optional % and amount (both
    must be crossed when both are filled in). `diff` and `pct` are SQL of the difference."""
    direction = str(form.get("direction") or "below")
    if direction not in dict(DIRECTIONS):
        raise CheckProblem("Pick one of the choices for “Flag when it is”.")
    pct_value = _at_least_zero(form, "pct", "By more than %")
    by_amount = _at_least_zero(form, "by_amount", "By more than (amount)")

    def side(expression: str) -> str:
        return {"below": f"-{expression}", "above": expression, "either": f"abs({expression})"}[
            direction
        ]

    parts = [{"below": f"{diff} < 0", "above": f"{diff} > 0", "either": f"{diff} <> 0"}[direction]]
    extra = []
    if pct_value:
        settings["pct"] = pct_value
        parts.append(f"{side(pct)} > $pct")
        extra.append(f"{_shown(pct_value)}%")
    if by_amount:
        settings["by_amount"] = by_amount
        parts.append(f"{side(diff)} > $by_amount")
        extra.append(_shown(by_amount))
    words = dict(DIRECTIONS)[direction]
    if extra:
        words = f"more than {' and more than '.join(extra)} {words}"
    return " AND ".join(parts), words


# ---------- 🔍 one row at a time ----------

_add(
    Check(
        "custom",
        "Custom filter",
        "Finds each row that passes your tests: you write the test with the lines below.",
        "Stock below zero (Stock is less than 0); amount above 20,000 paid in cash "
        "(Amount is more than 20000 and Mode is Cash).",
        [],
        filter_label="Find rows where",
    )
)


def _custom(form, available, base, settings, dataset=None):
    lines = read_filters(form, available)
    if not lines:
        raise CheckProblem("Add a test under “Find rows where”, e.g. Amount is more than 20000.")
    _, words = _filter_sql(lines, available, {})
    sql = (
        f"{base}\nSELECT _row_key AS row_key, {_text('Matches: ' + words)} AS message,\n"
        f"  {_amount(form, available)} AS amount\nFROM base\nORDER BY _row_key"
    )
    return sql, f"Rows where {words}", words


_add(
    Check(
        "calculation",
        "Wrong calculation",
        "Works out what a column should be from a formula and finds rows where it is not. "
        "Amount at stake is the difference, unless you pick a column.",
        "Total ≠ Amount + Tax; Gross ≠ Basic + DA; GST ≠ Amount × 18%; due date ≠ bill date "
        "+ 30 days.",
        [
            FormField(
                "check_column",
                "Column to check",
                "column",
                "The value that may be wrong, e.g. Total. A number, text or date column.",
                required=True,
            ),
            FormField(
                "expected",
                "Should equal",
                "formula",
                'Columns go in [brackets], text in "quotes", e.g. [Amount] + [Tax]. Worked out '
                "on each row.",
                required=True,
                placeholder="[Amount] + [Tax]",
            ),
            FormField(
                "allowed",
                "Allowed difference",
                "number",
                "Rows off by this much or less are fine, e.g. 1 for rounding. Empty: must match.",
                default=1,
                placeholder="e.g. 1",
                show_kind=("check_column", (NUMBER,)),
            ),
            FormField(
                "allowed_pct",
                "or %",
                "number",
                "Of the expected value, e.g. 2: up to 20 off on 1,000. If both are filled in, a "
                "row must be off by more than both.",
                placeholder="e.g. 2",
                show_kind=("check_column", (NUMBER,)),
            ),
            FormField(
                "allowed_days",
                "Allowed difference (days)",
                "number",
                "Dates off by this many days or less are fine. 0: must be the same day.",
                default=0,
                show_kind=("check_column", (DATE_KIND,)),
            ),
            FormField(
                "blanks",
                "Treat blanks as 0 (or empty text)",
                "tick",
                "Ticked: an empty Total counts as 0 and is found. Not ticked: rows with a blank "
                "are skipped.",
                default=True,
                show_kind=("check_column", (NUMBER, TEXT)),
            ),
        ],
        suggests=Rule.ERROR,
    )
)


def formula_fields(available: dict) -> Fields:
    """The names a check's formula may use: column names, and their labels as people see
    them ([Bill amount] for bill_amount). The SQL always reads the real column."""
    kinds = {
        picker.name: (
            ("datetime" if picker.has_time else "date")
            if picker.kind == DATE_KIND
            else FORMULA_KIND[picker.kind]
        )
        for picker in available.values()
    }
    fields = Fields(kinds, {})
    for picker in available.values():
        fields.lookup.setdefault(picker.label.casefold(), picker.name)
    return fields


def check_formula(text: str, available: dict, picked: Picker | None = None):
    """(compiled, fields) for a "Should equal" formula of one row that gives the kind of the
    column to check (when one is picked). Raises CheckProblem. Also the formula box's live check."""
    if picked is not None and picked.kind == OTHER:
        logger.info("Wrong calculation: yes/no column %s picked", picked.label)
        raise CheckProblem(f"“{picked.label}” is yes/no. Pick a number, text or date column.")
    fields = formula_fields(available)
    try:
        compiled = compile_formula(text, fields)
    except FormulaError as error:
        logger.info("Wrong calculation: formula refused: %s", error)
        raise CheckProblem(str(error)) from error
    if compiled.is_total:
        logger.info("Wrong calculation: formula uses a total")
        raise CheckProblem("Use a formula of one row, without SUM, AVG or COUNT.")
    gives = FORMULA_WORDS.get(compiled.kind)
    if picked is not None and gives != picked.kind:
        logger.info("Wrong calculation: formula gives %s, column is %s", compiled.kind, picked.kind)
        raise CheckProblem(
            f"“{picked.label}” is {KIND_WORDS[picked.kind]}, but this formula gives "
            f"{KIND_WORDS.get(gives, compiled.kind)}. Change the formula or the column."
        )
    return compiled, fields


def _shown_text(expression: str) -> str:
    return (
        f"CASE WHEN {_blank_of(expression)} THEN '(blank)' "
        f"ELSE '“' || trim(CAST({expression} AS VARCHAR)) || '”' END"
    )


def _shown_day(expression: str) -> str:
    return f"coalesce(strftime({expression}, '%d %b %Y'), '(blank)')"


def _calculation(form, available, base, settings, dataset=None):
    picked = _column(form, "check_column", "Column to check", "any", available)
    text = str(form.get("expected") or "").strip()
    try:
        compiled, fields = check_formula(text, available, picked)
    except CheckProblem as error:
        raise CheckProblem(f"Should equal: {error}") from error
    shown = " ".join(text.split())
    shown = shown if len(shown) <= 60 else shown[:59] + "…"
    actual = f"src.{quote(picked.name)}"
    blanks = bool(form.get("blanks", True)) and picked.kind in (NUMBER, TEXT)
    swapped = []
    if blanks:  # columns tested with ISBLANK([…]) stay blank, so the test still works
        tested = {fields.lookup.get(name.replace("]]", "]").casefold()) for name in
                  ISBLANK_REF.findall(text)}  # fmt: skip
        empty = "0" if picked.kind == NUMBER else "''"
        swapped = [
            f"coalesce({quote(name)}, {empty}) AS {quote(name)}"
            for name in sorted(compiled.columns)
            if name in available and available[name].kind == picked.kind and name not in tested
        ]
    read = f"SELECT * REPLACE ({', '.join(swapped)}) FROM base" if swapped else "SELECT * FROM base"
    said, but = f"{picked.label} is ", f" but {shown} = "
    if picked.kind == NUMBER:
        allowed = _at_least_zero(form, "allowed", "Allowed difference")
        pct = _at_least_zero(form, "allowed_pct", "or %")
        mine = f"CAST({actual} AS DOUBLE)"
        calc = (
            f"SELECT src.*, {f'coalesce({mine}, 0)' if blanks else mine} AS _actual, "
            f"CAST(({compiled.sql}) AS DOUBLE) AS _expected FROM _in AS src"
        )
        diff = "round(abs(_actual - _expected), 2)"  # as the message shows it: never "off by 0"
        tests = []
        if allowed is not None:
            settings["allowed"] = allowed
            tests.append(f"{diff} > $allowed")
        if pct is not None:
            settings["allowed_pct"] = pct
            tests.append(f"{diff} > abs(_expected) * $allowed_pct / 100")
        condition = " AND ".join(
            ["_actual IS NOT NULL", "_expected IS NOT NULL"] + (tests or [f"{diff} > 0"])
        )
        message = (
            f"{_text(said)} || {_fmt('_actual')} || {_text(but)} || {_fmt('_expected')} || "
            f"' (off by ' || {_fmt(diff)} || ')'"
        )
        details = f"'Expected ' || {_fmt('_expected')} || ', difference ' || {_fmt(diff)}"
        amount = _amount(form, available, diff)
        limits = [_shown(value) for value in (allowed,) if value is not None]
        limits += [f"{_shown(pct)}%" for _ in (1,) if pct is not None]
        fine = f"off by more than {' and more than '.join(limits)}" if limits else "different"
    elif picked.kind == TEXT:
        calc = (
            f"SELECT src.*, CAST({actual} AS VARCHAR) AS _actual, "
            f"CAST(({compiled.sql}) AS VARCHAR) AS _expected FROM _in AS src"
        )
        mine, theirs = "lower(trim(_actual))", "lower(trim(_expected))"
        if blanks:
            condition = f"coalesce({mine}, '') <> coalesce({theirs}, '')"
        else:
            condition = f"NOT {_blank_of('_actual')} AND NOT {_blank_of('_expected')} AND {mine} <> {theirs}"
        message = (
            f"{_text(said)} || {_shown_text('_actual')} || {_text(but)} || "
            f"{_shown_text('_expected')}"
        )
        details = f"'Expected ' || {_shown_text('_expected')}"
        amount = _amount(form, available)
        fine = "different (capitals and spaces at the ends are ignored)"
    else:
        days = _at_least_zero(form, "allowed_days", "Allowed difference (days)") or 0
        settings["allowed_days"] = days
        calc = (
            f"SELECT src.*, TRY_CAST({actual} AS DATE) AS _actual, "
            f"CAST(({compiled.sql}) AS DATE) AS _expected FROM _in AS src"
        )
        gap = "abs(date_diff('day', _expected, _actual))"
        condition = f"_expected IS NOT NULL AND (_actual IS NULL OR {gap} > $allowed_days)"
        off = f"' (off by ' || CAST({gap} AS VARCHAR) || ' day(s))'"
        message = (
            f"{_text(said)} || {_shown_day('_actual')} || {_text(but)} || "
            f"{_shown_day('_expected')} || CASE WHEN _actual IS NULL THEN '' ELSE {off} END"
        )
        details = f"'Expected ' || {_shown_day('_expected')}"
        amount = _amount(form, available)
        fine = f"more than {_shown(days)} day(s) off" if days else "a different day"
    sql = (
        f"{base}\n, _in AS ({read})\n, _calc AS ({calc})\n"
        f"SELECT _row_key AS row_key, {message} AS message,\n  {details} AS details,\n"
        f"  {amount} AS amount\nFROM _calc\nWHERE {condition}\nORDER BY _row_key"
    )
    blank_words = (
        "; blanks count as 0" if blanks and picked.kind == NUMBER else
        "; blanks count as empty" if blanks else ""
    )  # fmt: skip
    return (
        sql,
        f"{picked.label} is {fine} from {shown}{blank_words}",
        f"{picked.label} ≠ {shown}",
    )


_add(
    Check(
        "format",
        "Wrong format",
        "Finds each row whose value is not in the right format.",
        "GSTIN or PAN not valid; an email or mobile number that looks wrong; a code that does "
        "not match your own pattern.",
        [
            FormField(
                "format_column",
                "Check the format of",
                "column",
                "A column whose values must look right, e.g. GSTIN.",
                required=True,
            ),
            FormField(
                "format",
                "Format",
                "choice",
                "Rows whose value does not match this format are found.",
                choices=tuple((key, label) for key, (label, _) in FORMATS.items())
                + (("custom", "My own pattern"),),
                default="gstin",
            ),
            FormField(
                "pattern",
                "Pattern",
                "text",
                "A regular expression the whole value must match, e.g. ^[A-Z]{3}[0-9]{4}$",
                placeholder="^[A-Z]{3}[0-9]{4}$",
                show_if=("format", ("custom",)),
            ),
            FormField(
                "blank_ok",
                "Blank values are fine",
                "tick",
                "Blank values are fine (untick to find them too)",
                default=True,
            ),
        ],
        suggests=Rule.ERROR,
    )
)


def _format(form, available, base, settings, dataset=None):
    picked = _column(form, "format_column", "Check the format of", "any", available)
    key = _choice(form, field_of("format", "format"))
    column = quote(picked.name)
    value = f"trim(CAST({column} AS VARCHAR))"
    if key == "custom":
        pattern = str(form.get("pattern") or "").strip()
        if not pattern:
            raise CheckProblem("Type the pattern for “Pattern”, e.g. ^[A-Z]{3}[0-9]{4}$")
        if len(pattern) > MAX_PATTERN:
            raise CheckProblem(f"Keep the pattern under {MAX_PATTERN} characters.")
        try:
            re.compile(pattern)
        except re.error as error:
            logger.info("Wrong format: pattern refused: %s", error)
            raise CheckProblem(f"“Pattern” is not a valid pattern ({error}).") from error
        what = f"does not match the pattern {pattern}"
    else:
        label, pattern = FORMATS[key]
        if key != "email":
            value = f"upper({value})"
        what = f"is not a valid {label}"
    settings["pattern"] = pattern
    bad = f"NOT regexp_full_match({value}, $pattern)"
    if form.get("blank_ok", True):
        where = f"NOT {_blank_of(column)} AND {bad}"
    else:
        where = f"({_blank_of(column)} OR {bad})"
        what += " or is blank"
    sql = (
        f"{base}\nSELECT _row_key AS row_key,\n"
        f"  {_text(picked.label + ' ' + what + ': ')} || {_text_of(column)} AS message,\n"
        f"  {_amount(form, available)} AS amount\nFROM base\nWHERE {where}\nORDER BY _row_key"
    )
    return sql, f"{picked.label} {what}", f"{picked.label} {what}"


_add(
    Check(
        "keyword",
        "Keyword",
        "Finds rows whose text contains any of your words (capitals don't matter).",
        "Narration with “write off”, “adjustment” or “suspense”; item names with “sample”.",
        [
            FormField(
                "columns",
                "Look in",
                "columns",
                "One or more text columns, e.g. Narration.",
                TEXT,
                required=True,
            ),
            FormField(
                "words",
                "Words",
                "text",
                "Separated by commas, e.g. write off, adjustment, suspense.",
                required=True,
                placeholder="write off, adjustment",
            ),
            FormField(
                "part",
                "Part of a word counts too",
                "tick",
                "Part of a word counts too (not ticked: “cash” does not find “cashew”)",
                default=False,
            ),
        ],
    )
)


def _clean(text: str) -> str:
    """Lower case, letters and digits only, one space between words: "Write-Off" → "write off"."""
    return " ".join(re.sub(r"[\W_]+", " ", text.lower()).split())


def _keyword(form, available, base, settings, dataset=None):
    picked = _columns(form, "columns", "Look in", available, True)
    not_text = [item.label for item in picked if item.kind != TEXT]
    if not_text:
        raise CheckProblem(f"“Look in” needs text columns, but {not_text[0]} is not one.")
    typed = list(
        dict.fromkeys(
            word.strip()[:100] for word in re.split(r"[,\n]", str(form.get("words") or ""))
        )
    )
    typed = [word for word in typed if word]
    if not typed:
        raise CheckProblem("Type at least one word for “Words”, e.g. write off.")
    if len(typed) > MAX_KEYWORDS:
        raise CheckProblem(f"Type at most {MAX_KEYWORDS} words.")
    part = bool(form.get("part"))
    sought = [(word.lower() if part else _clean(word), word) for word in typed]
    sought = [(key, word) for key, word in sought if key]
    if not sought:
        raise CheckProblem("“Words”: type words with letters or digits, e.g. write off.")
    rows = ", ".join(f"({_text(key)}, {_text(word)})" for key, word in sought)
    if part:
        tests = [
            f"contains(lower(CAST(b.{quote(item.name)} AS VARCHAR)), w.word)" for item in picked
        ]
    else:
        tests = [
            f"contains(' ' || trim(regexp_replace(lower(CAST(b.{quote(item.name)} AS VARCHAR)), "
            f"'[^\\pL\\pN]+', ' ', 'g')) || ' ', ' ' || w.word || ' ')"
            for item in picked
        ]
    names = ", ".join(item.label for item in picked)
    sql = (
        f"{base}\n, _words AS (SELECT * FROM (VALUES {rows}) AS v(word, shown))\n"
        f", _found AS (SELECT b.*, (SELECT array_to_string(list_sort(list_distinct(list(w.shown)))"
        f", ', ') FROM _words w WHERE {' OR '.join(tests)}) AS _hit FROM base b)\n"
        f"SELECT _row_key AS row_key, 'Found: ' || _hit || {_text(' in ' + names)} AS message,\n"
        f"  {_amount(form, available)} AS amount\nFROM _found\nWHERE _hit IS NOT NULL\n"
        "ORDER BY _row_key"
    )
    how = "anywhere (even inside a word)" if part else "as a whole word"
    words = ", ".join(word for _, word in sought)
    return sql, f"{names} contains {words}, {how}", f"Keywords in {names}"


_add(
    Check(
        "date",
        "Date check",
        "Finds odd dates: weekends, the last days of a period, one date before another, "
        "outside a period, or outside working hours.",
        "Entries on Sundays; bills in the last 2 days of the month (cut-off); payment before "
        "the invoice date; entries made at night.",
        [
            FormField("date", "Date", "column", "e.g. Voucher date.", DATE_KIND, True),
            FormField(
                "test",
                "Find it when it is",
                "choice",
                "",
                choices=(
                    ("weekend", "on a weekend"),
                    ("period_end", "in the last days of a period"),
                    ("before", "before another date"),
                    ("outside", "outside a period"),
                    ("time", "outside working hours"),
                ),
                default="weekend",
            ),
            FormField(
                "weekend",
                "Weekend",
                "choice",
                "",
                choices=(("sun", "Sunday"), ("sat_sun", "Saturday and Sunday")),
                default="sat_sun",
                show_if=("test", ("weekend",)),
            ),
            FormField(
                "period",
                "Period",
                "choice",
                "",
                choices=PERIODS,
                default="month",
                show_if=("test", ("period_end",)),
            ),
            FormField(
                "days",
                "Last … days",
                "number",
                "e.g. 2: the last 2 days of each period.",
                default=2,
                show_if=("test", ("period_end",)),
            ),
            FormField(
                "other_date",
                "Other date",
                "column",
                "Found when Date is before this one, e.g. Invoice date.",
                DATE_KIND,
                show_if=("test", ("before",)),
            ),
            FormField(
                "start",
                "From",
                "text",
                "The first allowed date, e.g. 2026-04-01.",
                placeholder="2026-04-01",
                show_if=("test", ("outside",)),
            ),
            FormField(
                "end",
                "To",
                "text",
                "The last allowed date, e.g. 2027-03-31.",
                placeholder="2027-03-31",
                show_if=("test", ("outside",)),
            ),
            FormField(
                "time_from",
                "Hours from",
                "text",
                "The first allowed time, e.g. 09:00. The Date column must hold times too.",
                placeholder="09:00",
                show_if=("test", ("time",)),
            ),
            FormField(
                "time_to",
                "Hours to",
                "text",
                "The last allowed time, e.g. 21:00. 21:00 to 06:00 (a night shift) works too.",
                placeholder="21:00",
                show_if=("test", ("time",)),
            ),
        ],
    )
)


def _clock(form: dict, name: str, label: str) -> time:
    """9, 9:30, 09.30 or 21:00 → a time."""
    text = _words(form, name)
    found = re.fullmatch(r"(\d{1,2})(?:[:.](\d{2}))?", text)
    try:
        if found is None:
            raise ValueError(text)
        return time(int(found[1]), int(found[2] or 0))
    except ValueError as error:
        raise CheckProblem(f"“{label}” needs a time like 9:00 or 21:30.") from error


def _date(form, available, base, settings, dataset=None):
    picked = _column(form, "date", "Date", DATE_KIND, available)
    name, when = picked.label, _day_of(picked)
    test = _choice(form, field_of("date", "test"))
    day = f"strftime({when}, '%a %d %b %Y')"
    if test == "weekend":
        sunday_only = _choice(form, field_of("date", "weekend")) == "sun"
        condition = f"dayofweek({when}) IN {'(0)' if sunday_only else '(0, 6)'}"
        message = f"{_text(name + ' is a ')} || strftime({when}, '%A') || ', ' || {day}"
        what = "on a Sunday" if sunday_only else "on a Saturday or Sunday"
        short = f"{name} on a weekend"
    elif test == "period_end":
        period = _choice(form, field_of("date", "period"))
        settings["days"] = _whole(form, "days", "Last … days", 1, 366)
        condition = f"date_diff('day', {when}, {PERIOD_END[period].format(when)}) < $days"
        shown = f"the last {settings['days']} days of the {PERIOD_WORDS[period]}"
        message = f"{_text(name + ' ')} || {day} || {_text(' is in ' + shown)}"
        what, short = f"in {shown}", f"{name} near the {PERIOD_WORDS[period]} end"
    elif test == "before":
        other = _column(form, "other_date", "Other date", DATE_KIND, available)
        if other.name == picked.name:
            raise CheckProblem("Pick a different column for “Other date”.")
        condition = f"{when} < {_day_of(other)}"
        message = (
            f"{_text(name + ' ')} || {day} || {_text(' is before ' + other.label + ' ')} || "
            f"strftime({_day_of(other)}, '%d %b %Y')"
        )
        what, short = f"before {other.label}", f"{name} before {other.label}"
    elif test == "outside":
        start, end = _day(form, "start", "From"), _day(form, "end", "To")
        if end < start:
            raise CheckProblem("“To” must not be before “From”.")
        settings["start"], settings["end"] = start.isoformat(), end.isoformat()
        condition = f"({when} < CAST($start AS DATE) OR {when} > CAST($end AS DATE))"
        what = f"outside {start:%d %b %Y} to {end:%d %b %Y}"
        message = f"{_text(name + ' ')} || {day} || {_text(' is ' + what)}"
        short = f"{name} outside the period"
    else:
        if not picked.has_time:
            raise CheckProblem(
                f"“{name}” holds dates only, with no time. Pick a column with times, e.g. "
                "2026-03-02 21:30."
            )
        start, end = _clock(form, "time_from", "Hours from"), _clock(form, "time_to", "Hours to")
        if start == end:
            raise CheckProblem("“Hours to” must be a different time from “Hours from”.")
        settings["time_from"], settings["time_to"] = start.isoformat(), end.isoformat()
        clock = f"CAST(CAST({quote(picked.name)} AS TIMESTAMP) AS TIME)"
        joiner = "AND" if start < end else "OR"  # 21:00 to 06:00 crosses midnight
        condition = (
            f"NOT ({clock} >= CAST($time_from AS TIME) {joiner} {clock} <= CAST($time_to AS TIME))"
        )
        hours = f"{start:%H:%M} to {end:%H:%M}"
        message = (
            f"{_text(name + ' ')} || strftime(CAST({quote(picked.name)} AS TIMESTAMP), "
            f"'%d %b %Y %H:%M') || {_text(' is outside ' + hours)}"
        )
        what, short = f"at a time outside {hours}", f"{name} outside {hours}"
    sql = (
        f"{base}\nSELECT _row_key AS row_key, {message} AS message,\n"
        f"  {_amount(form, available)} AS amount\nFROM base\n"
        f"WHERE {when} IS NOT NULL AND {condition}\nORDER BY _row_key"
    )
    return sql, f"{name} is {what}", short


_add(
    Check(
        "two_columns",
        "Same value in two columns",
        "Finds rows where two columns hold the same value (or different values).",
        "Maker = approver; billing state ≠ shipping state; payee = the employee who entered it.",
        [
            FormField("column_a", "Column", "column", "e.g. Entered by.", required=True),
            FormField("column_b", "And column", "column", "e.g. Approved by.", required=True),
            FormField(
                "test",
                "Find them when they are",
                "choice",
                "Rows where either column is blank are skipped.",
                choices=(("same", "the same"), ("different", "different")),
                default="same",
            ),
            FormField(
                "loose",
                "Ignore case and spaces",
                "tick",
                "Ignore case and spaces (“ABC 1” = “abc1”)",
                default=True,
            ),
        ],
        suggests=Rule.ERROR,
    )
)


def _two_columns(form, available, base, settings, dataset=None):
    first = _column(form, "column_a", "Column", "any", available)
    second = _column(form, "column_b", "And column", "any", available)
    if first.name == second.name:
        raise CheckProblem("Pick a different column for “And column”.")
    loose = bool(form.get("loose", True))

    def key(picker) -> str:
        column = quote(picker.name)
        if first.kind == second.kind == NUMBER:  # 100 and 100.0 are the same number
            return f"CAST({column} AS DOUBLE)"
        return _loose(column) if loose else f"CAST({column} AS VARCHAR)"

    first_sql, second_sql = quote(first.name), quote(second.name)
    test = _choice(form, field_of("two_columns", "test"))
    both = f"NOT {_blank_of(first_sql)} AND NOT {_blank_of(second_sql)}"
    if test == "same":
        condition = f"{both} AND {key(first)} = {key(second)}"
        message = (
            f"{_text(first.label + ' and ' + second.label + ' are both ')} || {_text_of(first_sql)}"
        )
        what, short = "the same", f"{first.label} = {second.label}"
    else:
        condition = f"{both} AND {key(first)} <> {key(second)}"
        message = (
            f"{_text(first.label + ' ')} || {_text_of(first_sql)} || "
            f"{_text(' ≠ ' + second.label + ' ')} || {_text_of(second_sql)}"
        )
        what, short = "different", f"{first.label} ≠ {second.label}"
    sql = (
        f"{base}\nSELECT _row_key AS row_key, {message} AS message,\n"
        f"  {_amount(form, available)} AS amount\nFROM base\nWHERE {condition}\nORDER BY _row_key"
    )
    case = " (case and spaces ignored)" if loose and not first.kind == second.kind == NUMBER else ""
    return sql, f"{first.label} and {second.label} are {what}{case}", short


# ---------- 💰 amounts that stand out ----------

_add(
    Check(
        "round",
        "Round amount",
        "Finds amounts that are an exact multiple of a round figure, e.g. 10,000.",
        "Payments of exactly 50,000 or 1,00,000; round-figure journal entries.",
        [
            FormField(
                "value",
                "Amount",
                "column",
                "The amount to test, e.g. Payment amount.",
                NUMBER,
                True,
            ),
            FormField(
                "multiple",
                "A multiple of",
                "number",
                "e.g. 1,000 or 10,000.",
                required=True,
                default=1000,
            ),
            FormField(
                "at_least",
                "Only amounts of at least",
                "number",
                "Optional, e.g. 10,000: small round amounts are left out.",
                placeholder="e.g. 10,000",
            ),
        ],
    )
)


def _round(form, available, base, settings, dataset=None):
    picked = _column(form, "value", "Amount", NUMBER, available)
    multiple = _number(form, "multiple", "A multiple of")
    if multiple <= 0:
        raise CheckProblem("“A multiple of” must be more than 0, e.g. 1000.")
    at_least = _at_least_zero(form, "at_least", "Only amounts of at least")
    settings["multiple"] = multiple
    # a tolerance, as 0.3 / 0.1 is not exactly 3 in floating point
    condition = "_v <> 0 AND abs(_v / $multiple - round(_v / $multiple)) < 1e-9"
    small = ""
    if at_least:
        settings["at_least"] = at_least
        condition += " AND abs(_v) >= $at_least"
        small = f" of at least {_shown(at_least)}"
    shown = _shown(multiple)
    sql = (
        f"{base}\n, _u AS (SELECT *, CAST({quote(picked.name)} AS DOUBLE) AS _v FROM base "
        f"WHERE {quote(picked.name)} IS NOT NULL)\n"
        f"SELECT _row_key AS row_key,\n"
        f"  {_text(picked.label + ' ')} || {_fmt('_v')} || {_text(' is a multiple of ' + shown)}"
        f" AS message,\n  {_amount(form, available, '_v')} AS amount\nFROM _u\n"
        f"WHERE {condition}\nORDER BY _row_key"
    )
    return (
        sql,
        f"{picked.label}{small} is an exact multiple of {shown}",
        f"{picked.label} a multiple of {shown}",
    )


_add(
    Check(
        "compare",
        "Compare with the usual value",
        "Compares each row's value with what it usually is: its own history (per group), or a "
        "value in other data.",
        "Price more than 15% below the item's 3-month average; rate above the last rate; "
        "price different from the price list.",
        [
            FormField("value", "Value to check", "column", "e.g. Price.", NUMBER, True),
            FormField(
                "mode",
                "Compare with",
                "choice",
                "History: earlier rows of the same group. Other data: a value looked up in "
                "another dataset (e.g. a price list).",
                choices=(("history", "its own history"), ("other", "a value in other data")),
                default="history",
            ),
            FormField(
                "stat",
                "Usual value",
                "choice",
                "What the earlier rows are boiled down to.",
                choices=tuple(STAT_WORDS.items()),
                default="avg",
                show_if=("mode", ("history",)),
            ),
            FormField(
                "per",
                "Per",
                "column",
                "Optional, e.g. Item: each item is compared with its own history.",
                show_if=("mode", ("history",)),
            ),
            FormField(
                "date",
                "Date",
                "column",
                "Says which rows came earlier, e.g. Bill date.",
                DATE_KIND,
                show_if=("mode", ("history",)),
            ),
            FormField(
                "months",
                "Over the last … months",
                "number",
                "Rows from this many months before each row (not for the last value).",
                default=3,
                show_if=("mode", ("history",)),
            ),
            FormField(
                "other",
                "Other data",
                "other_dataset",
                "The data with the value to compare with, e.g. Price list.",
                show_if=("mode", ("other",)),
            ),
            FormField(
                "match",
                "Match rows on",
                "pairs",
                "This column = that column of the other data, e.g. Item = Item code.",
                show_if=("mode", ("other",)),
            ),
            FormField(
                "other_value",
                "Its value",
                "column",
                "The number to compare with, e.g. List price. Several matching rows: their "
                "average.",
                NUMBER,
                source="other",
                show_if=("mode", ("other",)),
            ),
            FormField(
                "direction",
                "Find it when it is",
                "choice",
                "",
                choices=DIRECTIONS,
                default="below",
            ),
            PCT,
            BY_AMOUNT,
        ],
    )
)


def _compare(form, available, base, settings, dataset=None):
    picked = _column(form, "value", "Value to check", NUMBER, available)
    value = f"CAST(b.{quote(picked.name)} AS DOUBLE)"
    mode = _choice(form, field_of("compare", "mode"))
    if mode == "history":
        stat = _choice(form, field_of("compare", "stat"))
        when = _column(form, "date", "Date", DATE_KIND, available)
        per = _maybe_column(form, "per", "Per", "any", available)
        partition = f"PARTITION BY b.{quote(per.name)} " if per else ""
        order = f"CAST(b.{quote(when.name)} AS DATE)"
        if stat == "last":
            expected = f"lag({value}) OVER ({partition}ORDER BY {order}, b._row_key)"
            usual = "the last value"
        else:
            months = _whole(form, "months", "Over the last … months", 1, MAX_HISTORY_MONTHS)
            expected = (
                f"{STAT_SQL[stat]}({value}) OVER ({partition}ORDER BY {order} RANGE BETWEEN "
                f"INTERVAL {months} MONTH PRECEDING AND INTERVAL 1 DAY PRECEDING)"
            )
            usual = f"the {STAT_WORDS[stat]} of the {months} months before"
        if per:
            usual += f", per {per.label}"
        compared = (
            f", _cmp AS (SELECT b.*, {value} AS _value, CAST({expected} AS DOUBLE) AS _expected "
            f"FROM base b WHERE b.{quote(when.name)} IS NOT NULL)"
        )
        short = STAT_WORDS[stat]
    else:
        other, theirs = _other(form, dataset, "Other data", True)
        pairs = _pairs(form, "Match rows on", available, theirs)
        their_value = _column(form, "other_value", "Its value", NUMBER, theirs)
        keys = ", ".join(  # case and spaces ignored, as in Missing match
            f"{_match_key('o.' + quote(that.name), this, that)} AS _k{number}"
            for number, (this, that) in enumerate(pairs)
        )
        joined = " AND ".join(
            f"{_match_key('b.' + quote(this.name), this, that)} = l._k{number}"
            for number, (this, that) in enumerate(pairs)
        )
        compared = (
            f", _lookup AS (SELECT {keys}, avg(CAST(o.{quote(their_value.name)} AS DOUBLE)) "
            f"AS _expected FROM {quote(other)} o GROUP BY ALL)\n"
            f", _cmp AS (SELECT b.*, {value} AS _value, l._expected FROM base b "
            f"LEFT JOIN _lookup l ON {joined})"
        )
        usual = f"{their_value.label} in {other}"
        short = their_value.label
    condition, rule_words = thresholds(form, settings, "_diff", "_pct")
    message = (
        f"{_text(picked.label + ' ')} || {_fmt('_value')} || {_text(' vs ' + short + ' ')} || "
        f"{_fmt('_expected')} || CASE WHEN _pct IS NULL THEN '' ELSE ' (' || "
        f"{_fmt('round(_pct, 1)')} || '%)' END"
    )
    sql = (
        f"{base}\n{compared}\n"
        ", _diffs AS (SELECT *, _value - _expected AS _diff, CASE WHEN _expected <> 0 "
        "THEN (_value - _expected) / abs(_expected) * 100 END AS _pct FROM _cmp)\n"
        f"SELECT _row_key AS row_key, {message} AS message,\n"
        f"  'Expected ' || {_fmt('_expected')} || ', actual ' || {_fmt('_value')} AS details,\n"
        f"  {_amount(form, available, 'abs(_diff)')} AS amount\nFROM _diffs\n"
        f"WHERE _value IS NOT NULL AND _expected IS NOT NULL AND {condition}\nORDER BY _row_key"
    )
    return (
        sql,
        f"{picked.label} is {rule_words} {usual}",
        f"{picked.label} {rule_words} {short}",
    )


_add(
    Check(
        "ratio",
        "Ratio",
        "Divides one column by another, on each row or on totals per group, and finds ratios "
        "outside the range you set.",
        "Discount ÷ sale above 10%; freight ÷ purchase above 5% per vendor; tax ÷ amount not "
        "near 18%.",
        [
            FormField("top", "Column A", "column", "e.g. Discount.", NUMBER, True),
            FormField(
                "bottom",
                "Divided by column B",
                "column",
                "e.g. Sale amount. Where B is 0 or blank, it is skipped.",
                NUMBER,
                True,
            ),
            FormField(
                "per",
                "Totals per",
                "column",
                "Optional, e.g. Vendor: adds up A and B per vendor first; each vendor is one "
                "finding. Empty: each row on its own.",
            ),
            FormField(
                "as_pct",
                "Show as %",
                "tick",
                "Show as % (0.12 is shown and typed as 12)",
                default=True,
            ),
            FormField(
                "test",
                "Find it when the ratio is",
                "choice",
                "",
                choices=(("above", "above"), ("below", "below"), ("outside", "outside a range")),
                default="above",
            ),
            FormField(
                "low",
                "Below",
                "number",
                "The lowest ratio that is fine, e.g. 5.",
                show_if=("test", ("below", "outside")),
            ),
            FormField(
                "high",
                "Above",
                "number",
                "The highest ratio that is fine, e.g. 10.",
                show_if=("test", ("above", "outside")),
            ),
        ],
    )
)


def _ratio(form, available, base, settings, dataset=None):
    top = _column(form, "top", "Column A", NUMBER, available)
    bottom = _column(form, "bottom", "Divided by column B", NUMBER, available)
    per = _maybe_column(form, "per", "Totals per", "any", available)
    as_pct = bool(form.get("as_pct", True))
    scale, unit = (" * 100", "%") if as_pct else ("", "")
    test = _choice(form, field_of("ratio", "test"))
    # only the boxes shown for the test are read: a hidden one may hold old text
    low = _number(form, "low", "Below") if test in ("below", "outside") else None
    high = _number(form, "high", "Above") if test in ("above", "outside") else None
    if low is not None and high is not None and low > high:
        raise CheckProblem("“Below” must not be more than “Above”.")
    parts, limits = [], []
    if low is not None:
        settings["low"] = low
        parts.append("_r < $low")
        limits.append(f"below {_shown(low)}{unit}")
    if high is not None:
        settings["high"] = high
        parts.append("_r > $high")
        limits.append(f"above {_shown(high)}{unit}")
    limit_words = " or ".join(limits)
    ratio_words = f"{top.label} ÷ {bottom.label}"
    top_sql, bottom_sql = (
        f"CAST({quote(top.name)} AS DOUBLE)",
        f"CAST({quote(bottom.name)} AS DOUBLE)",
    )
    if per:
        amount = _amount(form, available, top_sql)
        block = (
            f", _sums AS (SELECT coalesce(CAST({quote(per.name)} AS VARCHAR), '(blank)') AS _k, "
            f"sum({top_sql}) AS _a, sum({bottom_sql}) AS _b, sum({amount}) AS _amount FROM base GROUP BY 1)\n"
            f", _u AS (SELECT *, _a / _b{scale} AS _r FROM _sums WHERE _b IS NOT NULL "
            "AND _b <> 0)"
        )
        row_key, amount_sql, start = "_k", "_amount", f"_k || {_text(': ' + ratio_words + ' = ')}"
        what, short = (
            f"the totals of {ratio_words} per {per.label}",
            f"{ratio_words} per {per.label}",
        )
    else:
        block = (
            f", _u AS (SELECT *, {top_sql} / {bottom_sql}{scale} AS _r FROM base WHERE {top_sql} IS NOT NULL "
            f"AND {bottom_sql} IS NOT NULL AND {bottom_sql} <> 0)"
        )
        row_key, amount_sql = "_row_key", _amount(form, available, top_sql)
        start = _text(ratio_words + " = ")
        what = short = ratio_words
    sql = (
        f"{base}\n{block}\n"
        f"SELECT {row_key} AS row_key, {'TRUE' if per else 'FALSE'} AS is_group,\n"
        f"  {start} || {_fmt('round(_r, 2)')} || {_text(unit + ' (' + limit_words + ')')} "
        f"AS message,\n  {amount_sql} AS amount\nFROM _u\nWHERE ({' OR '.join(parts)})\n"
        f"ORDER BY {row_key}"
    )
    return (
        sql,
        f"{what} is {limit_words} (skipped where {bottom.label} is 0 or blank)",
        (f"{short} {limit_words}"),
    )


BUILDERS.update(
    custom=_custom,
    calculation=_calculation,
    format=_format,
    keyword=_keyword,
    date=_date,
    two_columns=_two_columns,
    round=_round,
    compare=_compare,
    ratio=_ratio,
)
