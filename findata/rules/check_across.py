"""Ready-made checks, part 2: across rows, across datasets, and over time.

Similar names, Shared value, Opposite entry, Sequence gap, Missing match in other data, Trend,
Ageing, New value, Quiet then active, and Top N / share. Each adds itself to checks.CHECKS and
checks.BUILDERS. Some find something that is not one row (a missing number, a pair of names, a
month): their row_key names it, e.g. "INV-0112" or "Acme · Mar 2026".
"""

import itertools
import logging
import re
from dataclasses import replace

from ..models import Rule
from .check_rows import BY_AMOUNT, DIRECTIONS, PCT, PERIOD_WORDS, PERIODS, field_of, thresholds
from .checks import (
    BUILDERS,
    DATE_KIND,
    NO_AMOUNT,
    NUMBER,
    Check,
    CheckProblem,
    FormField,
    _add,
    _amount,
    _at_least_zero,
    _blank_of,
    _choice,
    _column,
    _columns,
    _day,
    _day_of,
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
)
from .sqlguard import quote

logger = logging.getLogger(__name__)

SAME_AS_SHOWN = 5  # other rows named in a message
SHARED_SHOWN = 5  # owners named in a shared value's message
MAX_LISTED_GAP = 50  # a gap of up to this many numbers: one finding per number; bigger, one
MAX_FUZZY_NAMES = 5000  # more different names: too many pairs, so ask for a filter
MIN_FUZZY_LETTERS = 4  # shorter cleaned names match too easily
MAX_FUZZY_LETTERS = 60  # longer names are cut to this before comparing
MAX_RUNS = 12  # "falling N periods in a row": up to this many
MAX_TREND_MONTHS = 240  # a Trend's dates may span up to 20 years
MAX_IGNORED_WORDS = 30
NOT_FOR_RUNS = ("previous", "last_year", "budget")
MEASURES = (
    ("sum", "total of a column"),
    ("count", "number of rows"),
    ("avg", "average of a column"),
    ("ratio", "A ÷ B (totals)"),
    ("margin", "margin % = (A − B) ÷ A"),
)
MEASURE_SQL = {
    "sum": "sum({a})",
    "count": "count(*)",
    "avg": "avg({a})",
    "ratio": "sum({a}) / NULLIF(sum({b}), 0)",
    "margin": "(sum({a}) - sum({b})) / NULLIF(sum({a}), 0) * 100",
}
TREND_PERIODS = {
    # (period start from a date, one step, label of the period _p)
    "month": (
        "CAST(date_trunc('month', {0}) AS DATE)",
        "INTERVAL 1 MONTH",
        "strftime(_p, '%b %Y')",
    ),
    "quarter": (
        "CAST(date_trunc('quarter', {0}) AS DATE)",
        "INTERVAL 3 MONTH",
        "strftime(_p, '%b') || '–' || strftime(_p + INTERVAL 2 MONTH, '%b %Y')",
    ),
    "fy": (
        "make_date(year({0}) - CASE WHEN month({0}) < 4 THEN 1 ELSE 0 END, 4, 1)",
        "INTERVAL 1 YEAR",
        "'FY ' || CAST(year(_p) AS VARCHAR) || '-' || right(CAST(year(_p) + 1 AS VARCHAR), 2)",
    ),
    "year": ("make_date(year({0}), 1, 1)", "INTERVAL 1 YEAR", "strftime(_p, '%Y')"),
}
AT_LEAST = FormField(
    "at_least",
    "Amount at least",
    "number",
    "Optional: only rows whose Amount at stake (below) is at least this, e.g. 1,00,000.",
    placeholder="e.g. 100000",
)
LOOSE = FormField(
    "loose", "Ignore case and spaces", "tick", "Ignore case and spaces (“ABC 1” = “abc1”)",
    default=True,
)  # fmt: skip


def _amount_text(amount: str) -> str:
    """ ", 3,10,000" after a message when there is an amount ('' otherwise)."""
    if amount == NO_AMOUNT:
        return "''"
    return f"CASE WHEN {amount} IS NULL THEN '' ELSE ', ' || {_fmt(amount)} END"


def _at_least(form: dict, settings: dict, amount: str) -> tuple[str, str]:
    """(the condition, its words) for the optional "Amount at least" box."""
    at_least = _at_least_zero(form, "at_least", "Amount at least")
    if at_least is None:
        return "TRUE", ""
    if amount == NO_AMOUNT:
        raise CheckProblem("“Amount at least”: also pick the column under “Amount at stake”.")
    settings["at_least"] = at_least
    return f"{amount} >= $at_least", f" of at least {_shown(at_least)}"


# ---------- 👯 repeats and look-alikes ----------

_add(
    Check(
        "similar",
        "Similar names",
        "Finds pairs of names that are nearly the same, here or in other data.",
        "“Sharma Traders” and “Sharma Tradres”; a vendor whose name is close to an employee's.",
        [
            FormField("name", "Name", "column", "e.g. Vendor name.", required=True),
            FormField(
                "other",
                "Compare with",
                "other_dataset",
                "Optional, e.g. Employees. Empty: the names are compared with each other.",
            ),
            FormField(
                "other_name",
                "Its name column",
                "column",
                "e.g. Employee name.",
                source="other",
                required=True,
            ),
            FormField(
                "similarity",
                "At least … % alike",
                "number",
                "The share of letters that are the same, e.g. 85.",
                required=True,
                default=85,
            ),
            FormField(
                "ignore",
                "Words to ignore",
                "text",
                "Optional, separated by commas, e.g. ltd, pvt, limited.",
                placeholder="ltd, pvt, limited",
            ),
        ],
        has_amount=False,
    )
)


def _similar(form, available, base, settings, dataset=None):
    name = _column(form, "name", "Name", "any", available)
    similarity = _number(form, "similarity", "At least … % alike")
    if not 50 <= similarity <= 100:
        raise CheckProblem("“At least … % alike” must be from 50 to 100.")
    settings["similarity"] = similarity
    ignored = list(
        dict.fromkeys(
            word
            for typed in str(form.get("ignore") or "").split(",")
            for word in re.sub(r"[\W_]+", " ", typed.lower()).split()
        )
    )[:MAX_IGNORED_WORDS]

    def clean(expression: str) -> str:
        words = (
            f"string_split(trim(regexp_replace(lower(CAST({expression} AS VARCHAR)), "
            f"'[^\\pL\\pN]+', ' ', 'g')), ' ')"
        )
        if ignored:
            skip = "[" + ", ".join(_text(word) for word in ignored) + "]"
            words = f"list_filter({words}, lambda _word: NOT list_contains({skip}, _word))"
        # long texts are cut: comparing letter by letter costs length × length per pair
        return f"left(array_to_string({words}, ' '), {MAX_FUZZY_LETTERS})"

    def names_of(column: str, source: str) -> str:
        return (
            f"SELECT DISTINCT trim(CAST({column} AS VARCHAR)) AS _raw, {clean(column)} AS _c "
            f"FROM {source} WHERE NOT {_blank_of(column)}"
        )

    other = _other(form, dataset, "Compare with", False)
    blocks = [f", _a AS ({names_of(quote(name.name), 'base')})"]
    if other is None:
        right, pair, count_b = "_a", "a._raw < b._raw", "0"
        where_words, short = f"different {name.label} values", f"Similar {name.label} values"
    else:
        other_name, theirs = other
        their_name = _column(form, "other_name", "Its name column", "any", theirs)
        blocks.append(f", _b AS ({names_of(quote(their_name.name), quote(other_name))})")
        right, pair, count_b = "_b", "TRUE", "(SELECT count(*) FROM _b)"
        where_words = f"{name.label} values and {their_name.label} values in {other_name}"
        short = f"{name.label} like {other_name}"
    too_many = _text(
        f"More than {MAX_FUZZY_NAMES:,} different names to compare. Add a test under “Only "
        "rows where” to check fewer."
    )
    blocks += [
        (
            f", _count AS (SELECT CASE WHEN (SELECT count(*) FROM _a) + {count_b} > "
            f"{MAX_FUZZY_NAMES} THEN error({too_many}) ELSE 1 END AS _ok)"
        ),
        (
            f", _l AS (SELECT _raw, _c FROM _a, _count WHERE _ok = 1 AND length(_c) >= "
            f"{MIN_FUZZY_LETTERS})"
        ),
        f", _r AS (SELECT * FROM {right} WHERE length(_c) >= {MIN_FUZZY_LETTERS})",
        # a quick test first: names of very different lengths can't be alike enough
        (
            ", _pairs AS (SELECT a._raw AS _one, b._raw AS _two, "
            "1 - levenshtein(a._c, b._c) / greatest(length(a._c), length(b._c)) AS _alike "
            f"FROM _l a JOIN _r b ON {pair} AND abs(length(a._c) - length(b._c)) <= "
            "greatest(length(a._c), length(b._c)) * (1 - $similarity / 100))"
        ),
    ]
    sql = (
        f"{base}\n" + "\n".join(blocks) + "\n"
        "SELECT _one || ' ↔ ' || _two AS row_key, TRUE AS is_group,\n"
        "  _one || ' ↔ ' || _two || ': ' || CAST(round(_alike * 100) AS INTEGER) || '% alike' "
        f"AS message,\n  {NO_AMOUNT} AS amount\nFROM _pairs\nWHERE _alike >= $similarity / 100\n"
        "ORDER BY _alike DESC, row_key"
    )
    skipped = f"; {', '.join(ignored)} ignored" if ignored else ""
    return (
        sql,
        (
            f"Pairs of {where_words} at least {_shown(similarity)}% alike (case, punctuation and "
            f"spaces ignored; names under {MIN_FUZZY_LETTERS} letters skipped{skipped})"
        ),
        short,
    )


_add(
    Check(
        "shared",
        "Shared value",
        "Finds a value used by two or more different owners, here or in other data.",
        "One phone number for two customers; the same bank account for two vendors, or for a "
        "vendor and an employee.",
        [
            FormField(
                "shared",
                "Value",
                "column",
                "What should not be shared, e.g. Bank account.",
                required=True,
            ),
            FormField("owner", "Owner", "column", "Who it belongs to, e.g. Vendor.", required=True),
            FormField(
                "other",
                "Also look in",
                "other_dataset",
                "Optional, e.g. Employees. Then only values found in both are found.",
            ),
            FormField(
                "other_shared",
                "Its value column",
                "column",
                "e.g. Bank account.",
                source="other",
                required=True,
            ),
            FormField(
                "other_owner",
                "Its owner column",
                "column",
                "e.g. Employee name.",
                source="other",
                required=True,
            ),
        ],
        suggests=Rule.ERROR,
        has_amount=False,
    )
)


def _owners(column: str) -> str:
    """The first few different owners of a value, joined: "Acme, Beta …"."""
    return (
        f"array_to_string(list_slice(list(DISTINCT {column} ORDER BY {column}) "
        f"FILTER (WHERE {column} IS NOT NULL), 1, {SHARED_SHOWN}), ', ') || "
        f"CASE WHEN count(DISTINCT {column}) > {SHARED_SHOWN} THEN ' …' ELSE '' END"
    )


def _owner_rows(shared: str, owner: str, side: int, source: str) -> str:
    """The rows of one dataset as (shared value, owner, which side)."""
    return (
        f"SELECT {_loose(shared)} AS _k, trim(CAST({shared} AS VARCHAR)) AS _shown, "
        f"trim(CAST({owner} AS VARCHAR)) AS _o, {_loose(owner)} AS _ok, {side} AS _src "
        f"FROM {source} WHERE NOT {_blank_of(shared)} AND NOT {_blank_of(owner)}"
    )


def _shared(form, available, base, settings, dataset=None):
    shared = _column(form, "shared", "Value", "any", available)
    owner = _column(form, "owner", "Owner", "any", available)
    if shared.name == owner.name:
        raise CheckProblem("Pick a different column for “Owner”.")
    other = _other(form, dataset, "Also look in", False)
    mine = _owner_rows(quote(shared.name), quote(owner.name), 1, "base")
    if other is None:
        rows = mine
        message = (
            f"min(_shown) || ' is used by ' || CAST(count(DISTINCT _ok) AS VARCHAR) || "
            f"{_text(' ' + owner.label + ' values: ')} || {_owners('_o')}"
        )
        having = "count(DISTINCT _ok) > 1"
        explanation = f"A {shared.label} used by two or more different {owner.label} values"
        short = f"{shared.label} shared by {owner.label}"
    else:
        other_name, theirs = other
        their_shared = _column(form, "other_shared", "Its value column", "any", theirs)
        their_owner = _column(form, "other_owner", "Its owner column", "any", theirs)
        rows = (
            f"{mine} UNION ALL "
            f"{_owner_rows(quote(their_shared.name), quote(their_owner.name), 2, quote(other_name))}"
        )
        main_name = getattr(dataset, "name", "")
        message = (
            f"min(_shown) || ': ' || {_owners('CASE WHEN _src = 1 THEN _o END')} || "
            f"{_text(' (' + main_name + ') ↔ ')} || {_owners('CASE WHEN _src = 2 THEN _o END')} "
            f"|| {_text(' (' + other_name + ')')}"
        )
        having = "count(DISTINCT _src) = 2"
        explanation = f"A {shared.label} found both here and in {other_name}"
        short = f"{shared.label} also in {other_name}"
    # one shown name per owner, so "Acme" and "ACME" are counted and listed once
    sql = (
        f"{base}\n, _rows AS ({rows})\n"
        ", _all AS (SELECT _k, _ok, _src, min(_o) AS _o, min(_shown) AS _shown "
        "FROM _rows GROUP BY _k, _ok, _src)\n"
        f"SELECT min(_shown) AS row_key, TRUE AS is_group, {message} AS message,\n"
        f"  {NO_AMOUNT} AS amount\n"
        f"FROM _all\nGROUP BY _k\nHAVING {having}\nORDER BY row_key"
    )
    return sql, f"{explanation} (case and spaces ignored)", short


_add(
    Check(
        "opposite",
        "Opposite entry",
        "Finds pairs of rows that cancel each other out, within a few days.",
        "A sale and its return; money in and out on the same day; an entry and its reversal "
        "or credit note.",
        [
            FormField(
                "match",
                "Same in both rows",
                "columns",
                "e.g. Party. Blank values never count as the same.",
                required=True,
            ),
            FormField("value", "Amount", "column", "e.g. Amount.", NUMBER, True),
            FormField(
                "how",
                "Opposite means",
                "choice",
                "Cancel out: 5,000 and −5,000. Type column: the same amount, a different type "
                "(e.g. Dr and Cr).",
                choices=(("sign", "the amounts cancel out"), ("type", "a type column differs")),
                default="sign",
            ),
            FormField(
                "type",
                "Type column",
                "column",
                "e.g. Dr/Cr. The two rows must have different values in it.",
                show_if=("how", ("type",)),
            ),
            FormField(
                "within_amount",
                "Amounts within (±)",
                "number",
                "e.g. 10: 5,000 and −4,995 still count. 0: exactly.",
                default=0,
            ),
            FormField(
                "date",
                "Date",
                "column",
                "Optional, e.g. Voucher date. Empty: any dates.",
                DATE_KIND,
            ),
            FormField("days", "Within … days", "number", "e.g. 7. 0: the same day.", default=7),
        ],
        has_amount=False,
    )
)


def _opposite(form, available, base, settings, dataset=None):
    match = _columns(form, "match", "Same in both rows", available, True)
    value = _column(form, "value", "Amount", NUMBER, available)
    how = _choice(form, field_of("opposite", "how"))
    settings["within"] = _at_least_zero(form, "within_amount", "Amounts within (±)") or 0
    names = " + ".join(item.label for item in match)
    joined = [f"a.{quote(item.name)} = b.{quote(item.name)}" for item in match]
    joined.append("a._row_key <> b._row_key")
    if how == "sign":
        joined.append("a._v * b._v < 0 AND abs(a._v + b._v) <= $within")
        how_words = f"{value.label} cancels out (e.g. 5,000 and −5,000)"
    else:
        kind = _column(form, "type", "Type column", "any", available)
        a_type, b_type = f"a.{quote(kind.name)}", f"b.{quote(kind.name)}"
        joined.append(
            f"NOT {_blank_of(a_type)} AND NOT {_blank_of(b_type)} AND "
            f"{_loose(a_type)} <> {_loose(b_type)} AND abs(a._v - b._v) <= $within"
        )
        how_words = f"{value.label} is the same and {kind.label} differs"
    if settings["within"]:
        how_words += f" (within ±{_shown(settings['within'])})"
    when = _maybe_column(form, "date", "Date", DATE_KIND, available)
    if when is not None:
        settings["days"] = _whole(form, "days", "Within … days", 0)
        a_day, b_day = f"CAST(a.{quote(when.name)} AS DATE)", f"CAST(b.{quote(when.name)} AS DATE)"
        gap = f"date_diff('day', {a_day}, {b_day})"
        joined.append(f"abs({gap}) <= $days")
        later = (
            f"CASE WHEN {gap} = 0 THEN 'same day' WHEN {gap} > 0 THEN CAST({gap} AS VARCHAR) || "
            f"' days later' ELSE CAST(-{gap} AS VARCHAR) || ' days earlier' END"
        )
        other = f"b._row_key || ' (' || {later} || ')'"
        day_words = f" within {settings['days']} days"
    else:
        other, day_words = "b._row_key", ""
    present = " AND ".join(f"NOT {_blank_of(quote(item.name))}" for item in match)
    column = quote(value.name)
    shown = " || ' | ' || ".join(
        f"{_text(item.label + ': ')} || {_text_of(quote(item.name))}" for item in match
    )
    sql = (
        f"{base}\n, _kept AS (SELECT *, CAST({column} AS DOUBLE) AS _v FROM base "
        f"WHERE {present} AND {column} IS NOT NULL AND {column} <> 0)\n"
        f", _pairs AS (SELECT a._row_key AS _id, b._row_key AS _other_key, {other} AS _other "
        f"FROM _kept a JOIN _kept b ON {' AND '.join(joined)})\n"
        ", _found AS (SELECT _id, count(*) AS _n, list(_other ORDER BY "
        "TRY_CAST(_other_key AS BIGINT), _other_key) AS _rows FROM _pairs GROUP BY _id)\n"
        ", _keyed AS (SELECT k.*, f._n, f._rows FROM _kept k JOIN _found f ON k._row_key = f._id)\n"
        "SELECT _row_key AS row_key,\n"
        f"  'Opposite of row ' || array_to_string(list_slice(_rows, 1, {SAME_AS_SHOWN}), ', ') "
        f"|| CASE WHEN _n > {SAME_AS_SHOWN} THEN ' …' ELSE '' END AS message,\n"
        f"  {shown} AS details,\n  abs(_v) AS amount\nFROM _keyed\nORDER BY _row_key"
    )
    return (
        sql,
        f"Pairs of rows with the same {names} where {how_words}{day_words}; both rows are found",
        f"Opposite entries per {names}",
    )


# ---------- 🔗 something missing ----------

_add(
    Check(
        "gap",
        "Sequence gap",
        "Finds numbers missing from a series. Each missing number is one finding (a very big "
        "gap is one finding).",
        "Invoices INV-110 to INV-115 missing; skipped cheque or voucher numbers.",
        [
            FormField(
                "number",
                "Number column",
                "column",
                "e.g. Invoice no. Text like INV-0112 works: the number at its end is used.",
                required=True,
            ),
            FormField(
                "prefix",
                "Only numbers starting with",
                "text",
                "Optional, e.g. INV-. Each different prefix is its own series anyway.",
                placeholder="INV-",
            ),
            FormField(
                "per",
                "Per",
                "column",
                "Optional, e.g. Branch: each branch has its own series.",
            ),
        ],
        suggests=Rule.ERROR,
        has_amount=False,
    )
)


def _gap(form, available, base, settings, dataset=None):
    number = _column(form, "number", "Number column", "any", available)
    per = _maybe_column(form, "per", "Per", "any", available)
    prefix = _words(form, "prefix")
    text = f"trim(CAST({quote(number.name)} AS VARCHAR))"
    starting = ""
    if prefix:
        settings["prefix"] = prefix
        starting = f" WHERE starts_with({text}, $prefix)"
    group = f"coalesce(CAST({quote(per.name)} AS VARCHAR), '')" if per else "''"
    digits = f"regexp_extract({text}, '([0-9]+)$', 1)"

    def label(expression: str) -> str:
        shown = f"CAST({expression} AS VARCHAR)"
        return f"(_pre || CASE WHEN length({shown}) >= _w THEN {shown} ELSE lpad({shown}, _w, '0') END)"

    in_group = "CASE WHEN _g = '' THEN '' ELSE _g || ': ' END || "
    sql = (
        f"{base}\n"
        f", _nums AS (SELECT DISTINCT {group} AS _g, regexp_extract({text}, '^(.*?)[0-9]+$', 1) "
        f"AS _pre, TRY_CAST({digits} AS BIGINT) AS _n, CAST(length({digits}) AS INTEGER) AS _w "
        f"FROM base{starting})\n"
        ", _steps AS (SELECT *, lead(_n) OVER (PARTITION BY _g, _pre ORDER BY _n) AS _next "
        "FROM _nums WHERE _n IS NOT NULL)\n"
        ", _gaps AS (SELECT * FROM _steps WHERE _next - _n > 1)\n"
        ", _listed AS (SELECT *, unnest(range(_n + 1, _next)) AS _m FROM _gaps "
        f"WHERE _next - _n - 1 <= {MAX_LISTED_GAP})\n"
        f"SELECT {in_group}{label('_m')} AS row_key, TRUE AS is_group,\n"
        f"  'Missing between ' || {label('_n')} || ' and ' || {label('_next')} AS message,\n"
        f"  {NO_AMOUNT} AS amount\nFROM _listed\nUNION ALL\n"
        f"SELECT {in_group}{label('_n + 1')} || ' … ' || {label('_next - 1')}, TRUE,\n"
        f"  CAST(_next - _n - 1 AS VARCHAR) || ' numbers missing between ' || {label('_n')} || "
        f"' and ' || {label('_next')},\n  {NO_AMOUNT}\nFROM _gaps\n"
        f"WHERE _next - _n - 1 > {MAX_LISTED_GAP}"
    )
    from_prefix = f" starting with “{prefix}”" if prefix else ""
    within = f", within each {per.label}" if per else ""
    return (
        sql,
        (
            f"Numbers missing from the series in {number.label}{from_prefix}{within} (the number "
            "at the end of each value; each prefix is its own series)"
        ),
        f"Gaps in {number.label}",
    )


_add(
    Check(
        "missing_match",
        "Missing match in other data",
        "Finds rows with no matching row in other data (or in either direction).",
        "Sale with no dispatch entry; payment to a party not in the vendor list; goods "
        "received with no bill.",
        [
            FormField(
                "other",
                "Other data",
                "other_dataset",
                "The data to look in, e.g. Dispatches.",
                required=True,
            ),
            FormField(
                "match",
                "Match rows on",
                "pairs",
                "This column = that column, e.g. Invoice no = Invoice no.",
                required=True,
            ),
            FormField(
                "both_ways",
                "Both ways",
                "tick",
                "Both ways: also find rows of the other data with no match here",
                default=False,
            ),
            LOOSE,
        ],
        suggests=Rule.ERROR,
    )
)


def _missing_match(form, available, base, settings, dataset=None):
    other_name, theirs = _other(form, dataset, "Other data", True)
    pairs = _pairs(form, "Match rows on", available, theirs)
    loose = bool(form.get("loose", True))

    match = " AND ".join(
        f"{_match_key('o.' + quote(that.name), this, that, loose)} = "
        f"{_match_key('b.' + quote(this.name), this, that, loose)}"
        for this, that in pairs
    )
    mine_ok = " AND ".join(f"NOT {_blank_of('b.' + quote(this.name))}" for this, _ in pairs)
    shown = " || ', ' || ".join(
        f"{_text(this.label + ' ')} || {_text_of('b.' + quote(this.name))}" for this, _ in pairs
    )
    sql = (
        f"{base}\n, _other AS (SELECT * FROM {quote(other_name)})\n"
        f"SELECT b._row_key AS row_key, FALSE AS is_group,\n"
        f"  {_text('No match in ' + other_name + ' for ')} || {shown} AS message,\n  {_amount(form, available)} AS amount\n"
        f"FROM base b\nWHERE {mine_ok} AND NOT EXISTS (SELECT 1 FROM _other o WHERE {match})"
    )
    main_name = getattr(dataset, "name", "")
    both = ""
    if form.get("both_ways"):
        theirs_ok = " AND ".join(f"NOT {_blank_of('o.' + quote(that.name))}" for _, that in pairs)
        shown_back = " || ', ' || ".join(
            f"{_text(that.label + ' ')} || {_text_of('o.' + quote(that.name))}" for _, that in pairs
        )
        sql += (
            f"\nUNION ALL\nSELECT {_text(other_name + ': ')} || o._row_key, TRUE, "
            f"{_text('No match in ' + main_name + ' for ')} || {shown_back}, {NO_AMOUNT}\n"
            f"FROM _other o\nWHERE {theirs_ok} AND NOT EXISTS (SELECT 1 FROM base b WHERE {match})"
        )
        both = f"; also rows of {other_name} with no match here"
    names = ", ".join(f"{this.label} = {that.label}" for this, that in pairs)
    case = " (case and spaces ignored)" if loose else ""
    return (
        sql,
        f"Rows with no row in {other_name} where {names}{case}{both}",
        f"No match in {other_name}",
    )


# ---------- 📈 over time and big players ----------

_add(
    Check(
        "trend",
        "Trend",
        "Adds up a measure per group and period (month, quarter, year) and compares each period "
        "with the one before, the same period last year, or a budget.",
        "Sales down more than 20% vs last month; expense 15% over budget; margin falling "
        "3 months in a row.",
        [
            FormField("by", "Group by", "column", "Optional, e.g. Item. Empty: all rows together."),
            FormField("date", "Date", "column", "e.g. Invoice date.", DATE_KIND, True),
            FormField("period", "Period", "choice", "", choices=PERIODS, default="month"),
            FormField(
                "measure",
                "Measure",
                "choice",
                "A period with no rows counts as 0 for a total or a count.",
                choices=MEASURES,
                default="sum",
            ),
            FormField(
                "measure_a",
                "Column A",
                "column",
                "e.g. Sales amount.",
                NUMBER,
                show_if=("measure", ("sum", "avg", "ratio", "margin")),
            ),
            FormField(
                "measure_b",
                "Column B",
                "column",
                "e.g. Cost.",
                NUMBER,
                show_if=("measure", ("ratio", "margin")),
            ),
            FormField(
                "compare",
                "Compare with",
                "choice",
                "",
                choices=(
                    ("previous", "the period before"),
                    ("last_year", "the same period last year"),
                    ("budget", "a budget in other data"),
                    ("runs", "itself: falling or rising N periods in a row"),
                ),
                default="previous",
            ),
            FormField(
                "other",
                "Budget data",
                "other_dataset",
                "Budget data: a group column, a date in the period and an amount.",
                show_if=("compare", ("budget",)),
            ),
            FormField(
                "budget_group",
                "Its group column",
                "column",
                "e.g. Item. Needed when Group by is picked.",
                source="other",
                show_if=("compare", ("budget",)),
            ),
            FormField(
                "budget_date",
                "Its date column",
                "column",
                "Any date in the period, e.g. 2026-08-01 for August.",
                DATE_KIND,
                source="other",
                required=True,
                show_if=("compare", ("budget",)),
            ),
            FormField(
                "budget_value",
                "Its amount column",
                "column",
                "e.g. Budget.",
                NUMBER,
                source="other",
                required=True,
                show_if=("compare", ("budget",)),
            ),
            FormField(
                "runs",
                "Periods in a row",
                "number",
                f"e.g. 3 (2 to {MAX_RUNS}).",
                default=3,
                show_if=("compare", ("runs",)),
            ),
            FormField(
                "way",
                "Find it when it is",
                "choice",
                "",
                choices=(("falling", "falling"), ("rising", "rising")),
                default="falling",
                show_if=("compare", ("runs",)),
            ),
            FormField(
                "direction",
                "Find it when it is",
                "choice",
                "",
                choices=DIRECTIONS,
                default="below",
                show_if=("compare", NOT_FOR_RUNS),
            ),
            replace(PCT, show_if=("compare", NOT_FOR_RUNS)),
            replace(BY_AMOUNT, show_if=("compare", NOT_FOR_RUNS)),
        ],
        has_amount=False,
    )
)


def _measure(form: dict, kind: str, available: dict) -> tuple[str, str, str]:
    """(the measure as an aggregate SQL, its words, its value) for the Measure boxes."""
    measure = _choice(form, field_of(kind, "measure"))
    column_a = column_b = None
    if measure != "count":
        column_a = _column(form, "measure_a", field_of(kind, "measure_a").label, NUMBER, available)
    if measure in ("ratio", "margin"):
        column_b = _column(form, "measure_b", "Column B", NUMBER, available)
    sql = MEASURE_SQL[measure].format(
        a=f"CAST({quote(column_a.name)} AS DOUBLE)" if column_a else "",
        b=f"CAST({quote(column_b.name)} AS DOUBLE)" if column_b else "",
    )
    words = {
        "sum": f"the total of {column_a.label if column_a else ''}",
        "count": "the number of rows",
        "avg": f"the average of {column_a.label if column_a else ''}",
        "ratio": f"{column_a.label if column_a else ''} ÷ {column_b.label if column_b else ''}",
        "margin": f"the margin % of {column_a.label if column_a else ''} over {column_b.label if column_b else ''}",
    }[measure]
    return sql, words, measure


def _trend(form, available, base, settings, dataset=None):
    by = _maybe_column(form, "by", "Group by", "any", available)
    when = _day_of(_column(form, "date", "Date", DATE_KIND, available))
    period = _choice(form, field_of("trend", "period"))
    start, step, label = TREND_PERIODS[period]
    words_of_period = PERIOD_WORDS[period]
    measure, measure_words, measure_kind = _measure(form, "trend", available)
    zero_fill = measure_kind in ("sum", "count")
    group = f"coalesce(CAST({quote(by.name)} AS VARCHAR), '(blank)')" if by else "''"
    too_long = _text(
        f"The dates span more than {MAX_TREND_MONTHS // 12} years, maybe because of a wrong "
        "date such as 1900-01-01. Add a test under “Only rows where”, e.g. the date is at "
        "least 2020-01-01."
    )
    blocks = [
        (
            f", _agg AS (SELECT {group} AS _g, {start.format(when)} AS _p, {measure} AS _m "
            f"FROM base WHERE {when} IS NOT NULL GROUP BY 1, 2)"
        ),
        # one wrong date (e.g. 1900) would make a huge grid of empty periods: stop with a message
        (
            f", _span AS (SELECT min(_p) AS _first, CASE WHEN date_diff('month', min(_p), max(_p)) > "
            f"{MAX_TREND_MONTHS} THEN error({too_long}) ELSE max(_p) END AS _last FROM _agg)"
        ),
        (
            ", _periods AS (SELECT CAST(unnest(generate_series(CAST(_first AS TIMESTAMP), "
            f"CAST(_last AS TIMESTAMP), {step})) AS DATE) AS _p FROM _span)"
        ),
        ", _groups AS (SELECT DISTINCT _g FROM _agg)",
        (
            f", _grid AS (SELECT g._g, p._p, {'coalesce(a._m, 0)' if zero_fill else 'a._m'} AS _m "
            "FROM _groups g CROSS JOIN _periods p LEFT JOIN _agg a ON a._g = g._g AND a._p = p._p)"
        ),
    ]
    compare = _choice(form, field_of("trend", "compare"))
    row_key = f"CASE WHEN _g = '' THEN '' ELSE _g || ' · ' END || {label}"
    amount = "_m" if measure_kind == "sum" else NO_AMOUNT
    lead = f"CASE WHEN _g = '' THEN '' ELSE _g || ', ' END || {label} || ': '"
    per = f" per {by.label}" if by else ""
    if compare == "runs":
        runs = _whole(form, "runs", "Periods in a row", 2, MAX_RUNS)
        way = _choice(form, field_of("trend", "way"))
        lags = ", ".join(
            f"lag(_m, {n}) OVER (PARTITION BY _g ORDER BY _p) AS _l{n}" for n in range(1, runs + 1)
        )
        blocks.append(f", _runs AS (SELECT *, {lags} FROM _grid)")
        sign = "<" if way == "falling" else ">"
        chain = ["_m"] + [f"_l{n}" for n in range(1, runs + 1)]
        condition = " AND ".join(f"{new} {sign} {old}" for new, old in itertools.pairwise(chain))
        steps = " || ' → ' || ".join(_fmt(f"round({name}, 2)") for name in reversed(chain))
        message = f"{lead} || {_text(f'{way} {runs} {words_of_period}s in a row: ')} || {steps}"
        source, details = "_runs", "''"
        explanation = (
            f"{measure_words.capitalize()}{per} per {words_of_period}, found when it has been "
            f"{way} {runs} {words_of_period}s in a row"
        )
        short = f"{measure_words.capitalize()} {way} {runs} {words_of_period}s in a row"
    else:
        if compare == "previous":
            blocks.append(
                ", _cmp AS (SELECT c.*, p._m AS _expected FROM _grid c LEFT JOIN _grid p "
                f"ON p._g = c._g AND p._p = CAST(c._p - {step} AS DATE))"
            )
            against, short_against = f"the {words_of_period} before", "before"
        elif compare == "last_year":
            blocks.append(
                ", _cmp AS (SELECT c.*, p._m AS _expected FROM _grid c LEFT JOIN _grid p "
                "ON p._g = c._g AND p._p = CAST(c._p - INTERVAL 1 YEAR AS DATE))"
            )
            against, short_against = f"the same {words_of_period} last year", "last year"
        else:
            other_name, theirs = _other(form, dataset, "Budget data", True)
            budget_group = _maybe_column(form, "budget_group", "Its group column", "any", theirs)
            if bool(budget_group) != bool(by):
                raise CheckProblem(
                    "Pick both “Group by” and the budget's group column, or leave both empty."
                )
            budget_date = _day_of(
                _column(form, "budget_date", "Its date column", DATE_KIND, theirs)
            )
            budget_value = _column(form, "budget_value", "Its amount column", NUMBER, theirs)
            budget_key = (
                f"coalesce(CAST({quote(budget_group.name)} AS VARCHAR), '(blank)')"
                if budget_group
                else "''"
            )
            blocks.append(
                f", _budget AS (SELECT {budget_key} AS _g, {start.format(budget_date)} AS _p, "
                f"sum(CAST({quote(budget_value.name)} AS DOUBLE)) AS _b FROM {quote(other_name)} "
                f"WHERE {budget_date} IS NOT NULL GROUP BY 1, 2)"
            )
            blocks.append(
                ", _cmp AS (SELECT c.*, b._b AS _expected FROM _grid c JOIN _budget b "
                "ON lower(trim(c._g)) = lower(trim(b._g)) AND c._p = b._p)"
            )
            against, short_against = f"the budget in {other_name}", "budget"
        blocks.append(
            ", _diffs AS (SELECT *, _m - _expected AS _diff, CASE WHEN _expected <> 0 "
            "THEN (_m - _expected) / abs(_expected) * 100 END AS _pct FROM _cmp)"
        )
        condition, rule_words = thresholds(form, settings, "_diff", "_pct")
        condition = f"_m IS NOT NULL AND _expected IS NOT NULL AND {condition}"
        message = (
            f"{lead} || {_fmt('round(_m, 2)')} || {_text(' vs ' + short_against + ' ')} || "
            f"{_fmt('round(_expected, 2)')} || CASE WHEN _pct IS NULL THEN '' ELSE ' (' || "
            f"{_fmt('round(_pct, 1)')} || '%)' END"
        )
        source, details = "_diffs", "''"
        explanation = (
            f"{measure_words.capitalize()}{per} per {words_of_period}, found when it is "
            f"{rule_words} {against}"
        )
        if zero_fill:
            explanation += f" (a {words_of_period} with no rows counts as 0)"
        short = f"{measure_words.capitalize()} {rule_words} {against}"
    sql = (
        f"{base}\n" + "\n".join(blocks) + "\n"
        f"SELECT {row_key} AS row_key, TRUE AS is_group, {message} AS message,\n"
        f"  {details} AS details,\n"
        f"  {amount} AS amount\nFROM {source}\nWHERE {condition}\nORDER BY _g, _p"
    )
    return sql, explanation, short


_add(
    Check(
        "ageing",
        "Ageing",
        "Finds rows whose date is more than N days before an as-on date.",
        "Bills unpaid for more than 90 days; advances older than 180 days; stock not moved for "
        "a year.",
        [
            FormField("date", "Date", "column", "e.g. Bill date.", DATE_KIND, True),
            FormField("days", "Older than (days)", "number", "e.g. 90.", required=True, default=90),
            FormField(
                "as_on",
                "As on",
                "text",
                "Empty: the latest date in that column. Or a date, e.g. 2027-03-31. To skip "
                "settled rows, add a test below, e.g. Paid date is blank.",
                placeholder="latest date",
            ),
        ],
    )
)


def _ageing(form, available, base, settings, dataset=None):
    picked = _column(form, "date", "Date", DATE_KIND, available)
    when = _day_of(picked)
    settings["days"] = _whole(form, "days", "Older than (days)", 0)
    as_on_day = _day(form, "as_on", "As on", required=False)
    if as_on_day:
        settings["as_on"] = as_on_day.isoformat()
        as_on, as_on_words = "CAST($as_on AS DATE)", f"{as_on_day:%d %b %Y}"
    else:  # the latest date of every row, not only the ones "Only rows where" keeps
        as_on = f"(SELECT max({when}) FROM {quote(getattr(dataset, 'name', ''))})"
        as_on_words = f"the latest {picked.label}"
    sql = (
        f"{base}\n, _u AS (SELECT *, {as_on} AS _as_on, date_diff('day', {when}, {as_on}) AS _age "
        f"FROM base WHERE {when} IS NOT NULL)\n"
        f"SELECT _row_key AS row_key,\n  {_text(picked.label + ' ')} || strftime({when}, "
        "'%d %b %Y') || ' is ' || CAST(_age AS VARCHAR) || ' days old (as on ' || "
        "strftime(_as_on, '%d %b %Y') || ')' AS message,\n"
        f"  {_amount(form, available)} AS amount\nFROM _u\nWHERE _age > $days\nORDER BY _row_key"
    )
    return (
        sql,
        f"{picked.label} is more than {settings['days']} days before {as_on_words}",
        f"{picked.label} older than {settings['days']} days",
    )


_add(
    Check(
        "new_value",
        "New value",
        "Finds rows in the first days of a value not seen before, e.g. a big amount for "
        "something new.",
        "A new item sold in bulk; a new account used at once; a new vendor paid 5 L in its "
        "first week.",
        [
            FormField(
                "value",
                "Value",
                "column",
                "What is new, e.g. Vendor, Item or Account.",
                required=True,
            ),
            FormField("date", "Date", "column", "e.g. Voucher date.", DATE_KIND, True),
            FormField(
                "days",
                "Its first … days",
                "number",
                "e.g. 30: rows in the first 30 days after the value was first seen.",
                default=30,
            ),
            FormField(
                "since",
                "Only values first seen on or after",
                "text",
                "Optional date, e.g. 2026-04-01. Empty: values seen in the data's first month "
                "don't count as new.",
                placeholder="2026-04-01",
            ),
            AT_LEAST,
        ],
    )
)


def _value_rows(value, when) -> str:
    """The rows with the value (case and spaces ignored as _k) and its date (_d)."""
    column = quote(value.name)
    return (
        f", _u AS (SELECT *, {_loose(column)} AS _k, trim(CAST({column} AS VARCHAR)) AS _name, "
        f"{_day_of(when)} AS _d FROM base WHERE NOT {_blank_of(column)} AND "
        f"{_day_of(when)} IS NOT NULL)"
    )


def _new_value(form, available, base, settings, dataset=None):
    value = _column(form, "value", "Value", "any", available)
    when = _column(form, "date", "Date", DATE_KIND, available)
    settings["days"] = _whole(form, "days", "Its first … days", 1)
    amount = _amount(form, available)
    big, big_words = _at_least(form, settings, amount)
    since_day = _day(form, "since", "Only values first seen on or after", required=False)
    if since_day:
        settings["since"] = since_day.isoformat()
        since, since_words = "CAST($since AS DATE)", f"first seen on or after {since_day:%d %b %Y}"
    else:
        since = "CAST(date_trunc('month', (SELECT min(_d) FROM _u)) + INTERVAL 1 MONTH AS DATE)"
        since_words = "first seen after the data's first month"
    sql = (
        f"{base}\n{_value_rows(value, when)}\n"
        ", _f AS (SELECT *, min(_d) OVER (PARTITION BY _k) AS _first FROM _u)\n"
        "SELECT _row_key AS row_key,\n  _name || ': new, first seen ' || strftime(_first, "
        "'%d %b %Y') || ', this row on day ' || CAST(date_diff('day', _first, _d) + 1 AS VARCHAR)"
        f" || {_amount_text(amount)} AS message,\n  {amount} AS amount\nFROM _f\n"
        f"WHERE _first >= {since} AND date_diff('day', _first, _d) < $days AND {big}\n"
        "ORDER BY _row_key"
    )
    return (
        sql,
        (
            f"Rows{big_words} in the first {settings['days']} days of each {value.label}, for "
            f"values {since_words}"
        ),
        f"New {value.label}",
    )


_add(
    Check(
        "quiet",
        "Quiet then active",
        "Finds the first row after a value had no rows for some months.",
        "An item sold again after a year; a dormant vendor or customer suddenly active.",
        [
            FormField(
                "value",
                "Value",
                "column",
                "Whose rows to follow, e.g. Vendor, Customer or Account.",
                required=True,
            ),
            FormField("date", "Date", "column", "e.g. Voucher date.", DATE_KIND, True),
            FormField(
                "months",
                "Quiet for … months",
                "number",
                "e.g. 6: no rows for at least 6 months before this row.",
                default=6,
            ),
            AT_LEAST,
        ],
    )
)


def _quiet(form, available, base, settings, dataset=None):
    value = _column(form, "value", "Value", "any", available)
    when = _column(form, "date", "Date", DATE_KIND, available)
    months = _whole(form, "months", "Quiet for … months", 1, 240)
    amount = _amount(form, available)
    big, big_words = _at_least(form, settings, amount)
    sql = (
        f"{base}\n{_value_rows(value, when)}\n"
        ", _p AS (SELECT *, lag(_d) OVER (PARTITION BY _k ORDER BY _d, _row_key) AS _prev FROM _u)\n"
        "SELECT _row_key AS row_key,\n  _name || ': nothing for ' || "
        "CAST(date_sub('month', _prev, _d) AS VARCHAR) || ' whole months (last on ' || "
        "strftime(_prev, '%d %b %Y') || '), then ' || strftime(_d, '%d %b %Y') || "
        f"{_amount_text(amount)} AS message,\n  {amount} AS amount\nFROM _p\n"
        f"WHERE _prev IS NOT NULL AND _d >= _prev + INTERVAL {months} MONTH AND {big}\n"
        "ORDER BY _row_key"
    )
    return (
        sql,
        f"The first row{big_words} of a {value.label} after no rows for at least {months} months",
        f"{value.label} active after {months} quiet months",
    )


_add(
    Check(
        "top",
        "Top N / share",
        "Adds up a measure per group and finds the biggest groups, or any group above a share "
        "of the total.",
        "One vendor above 50% of purchases; the top 10 customers making 80% of sales.",
        [
            FormField(
                "by",
                "Group by",
                "column",
                "e.g. Vendor. Each value is one group (and one finding).",
                required=True,
            ),
            FormField("measure", "Measure", "choice", "", choices=MEASURES[:2], default="sum"),
            FormField(
                "measure_a",
                "Of",
                "column",
                "e.g. Amount.",
                NUMBER,
                True,
                show_if=("measure", ("sum",)),
            ),
            FormField(
                "mode",
                "Find",
                "choice",
                "",
                choices=(("share", "any group above a share"), ("top", "the top N groups")),
                default="share",
            ),
            FormField(
                "share",
                "Share above %",
                "number",
                "e.g. 50.",
                required=True,
                default=50,
                show_if=("mode", ("share",)),
            ),
            FormField(
                "n",
                "N",
                "number",
                "e.g. 10.",
                required=True,
                default=10,
                show_if=("mode", ("top",)),
            ),
            FormField(
                "together",
                "Only if together above %",
                "number",
                "Optional, e.g. 80: only when the top N together pass this share.",
                show_if=("mode", ("top",)),
            ),
        ],
        has_amount=False,
    )
)


def _top(form, available, base, settings, dataset=None):
    by = _column(form, "by", "Group by", "any", available)
    measure, measure_words, measure_kind = _measure(form, "top", available)
    mode = _choice(form, field_of("top", "mode"))
    share_text = (
        f"{_fmt('round(_share, 1)')} || '% of the total (' || {_fmt('_m')} || ' of ' || "
        f"{_fmt('_total')} || ')'"
    )
    sql = (
        f"{base}\n, _g AS (SELECT coalesce(CAST({quote(by.name)} AS VARCHAR), '(blank)') AS _k, "
        f"{measure} AS _m FROM base GROUP BY 1)\n"
        ", _t AS (SELECT *, sum(_m) OVER () AS _total, _m / NULLIF(sum(_m) OVER (), 0) * 100 "
        "AS _share, row_number() OVER (ORDER BY _m DESC, _k) AS _rank FROM _g)\n"
    )
    amount = "_m" if measure_kind == "sum" else NO_AMOUNT
    if mode == "share":
        share = _at_least_zero(form, "share", "Share above %", required=True)
        settings["share"] = share
        sql += (
            f"SELECT _k AS row_key, TRUE AS is_group, _k || ': ' || {share_text} AS message,\n"
            f"  {amount} AS amount\n"
            "FROM _t\nWHERE _share > $share\nORDER BY _rank"
        )
        explanation = f"Any {by.label} whose share of {measure_words} is above {_shown(share)}%"
        short = f"{by.label} above {_shown(share)}% of the total"
    else:
        settings["n"] = _whole(form, "n", "N", 1)
        together = _at_least_zero(form, "together", "Only if together above %")
        condition = "_rank <= $n"
        explanation = f"The top {settings['n']} {by.label} values by {measure_words}"
        if together:
            settings["together"] = together
            condition += " AND _together > $together"
            explanation += f", when together they are above {_shown(together)}% of the total"
        sql += (
            ", _top AS (SELECT sum(_share) AS _together FROM _t WHERE _rank <= $n)\n"
            "SELECT _k AS row_key, TRUE AS is_group,\n"
            "  'Rank ' || CAST(_rank AS VARCHAR) || ': ' || _k || ', ' || "
            f"{share_text} || {_text('; the top ' + str(settings['n']) + ' together: ')} || "
            f"{_fmt('round(_together, 1)')} || '%' AS message, {amount} AS amount\n"
            f"FROM _t, _top\nWHERE {condition}\nORDER BY _rank"
        )
        short = f"Top {settings['n']} {by.label}"
    return sql, explanation, short


BUILDERS.update(
    similar=_similar,
    shared=_shared,
    opposite=_opposite,
    gap=_gap,
    missing_match=_missing_match,
    trend=_trend,
    ageing=_ageing,
    new_value=_new_value,
    quiet=_quiet,
    top=_top,
)
