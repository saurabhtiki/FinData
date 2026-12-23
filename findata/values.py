"""One file cell -> the value a dataset column stores, or a plain-words problem.

findata.core reads the file with keep_text=True, so a cell arrives as the text in the file
(Excel dates as 2026-04-01); the dataset column's type alone decides how it is read, so a
Text code 1.10 stays "1.10". Other Python values are accepted too. Examples for each type:
    Decimal       "1,50,000.50" -> 150000.50    1500.5 -> 1500.50
                  "(1,500.00)" -> -1500.00      "₹1,500" / "Rs.1,500" -> 1500.00
    Whole number  "12" -> 12                    "12.5" -> problem
    Date          "01-04-2026" -> 1 Apr 2026    "2026-04-01" -> 1 Apr 2026
                  45383 (Excel's day number) -> 1 Apr 2024
    Yes / No      Yes, Y, True, 1 -> True       No, N, False, 0 -> False
    Text          "  Cash " -> "Cash"           1001 -> "1001"
    Pick-list     "paid" -> "Paid"              "Late" -> problem
"""

import re
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.utils import timezone

from findata.core.loading import COMMA_NUMBER, DATE_FORMATS, TIME_PARTS

from .models import DatasetColumn

TRUE_WORDS = {"yes", "y", "true", "1"}
FALSE_WORDS = {"no", "n", "false", "0"}
NUMBER = re.compile(r"[+-]?(\d+(\.\d+)?|\.\d+)")
GROUPED_NUMBER = re.compile(COMMA_NUMBER)  # 1,50,000.50 or 150,000.50 (not 1,5)
MAX_DIGITS = 18  # numeric(18, places)
CURRENCY_SIGNS = "₹$€£¥"  # a sign before an amount is dropped: ₹1,500 -> 1500
CURRENCY_WORDS = re.compile(r"^(?:rs\.?|inr)", re.IGNORECASE)
# Excel keeps dates as day numbers from 30-12-1899; a date cell formatted as Number shows
# e.g. 45383 (= 01-04-2024). Only 5-digit numbers (1927..2173) are read as dates.
EXCEL_DAY_ZERO = date(1899, 12, 30)
EXCEL_DAY_NUMBER = re.compile(r"[1-9]\d{4}(\.0+)?")
# findata.core's date formats, day first only: 03-04-2026 is 3 April (month-first ones dropped).
DAY_FIRST_FORMATS = tuple(fmt for fmt, _label in DATE_FORMATS if not fmt.startswith("%m"))
# 11:47:05.104442 → 11:47:05: database exports carry fractions of a second; we keep whole seconds.
SECOND_FRACTION = re.compile(r"(\d:\d{2})[.,]\d{1,9}$")


class BadValue(ValueError):
    """The cell can't become the column's type. The message is shown to the user."""


def is_blank(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def convert(value, column):
    """`column` is a DatasetColumn or ColumnSpec. Blank -> None (the caller checks Required)."""
    if is_blank(value):
        return None
    if isinstance(value, str):
        value = value.strip()
    found = CONVERTERS[column.data_type](value, column)
    choices = getattr(column, "choices", None)
    if not choices:
        return found
    for choice in choices:  # kept in the list's own spelling
        if choice.casefold() == str(found).casefold():
            return choice
    raise BadValue(f"isn't in the list (pick one of: {', '.join(choices)})")


def _text(value, column) -> str:
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else repr(value)
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _number(value) -> Decimal:
    if isinstance(value, bool):
        raise BadValue("is Yes / No, not a number")
    if isinstance(value, int | Decimal):
        return Decimal(value)
    if isinstance(value, float):
        return Decimal(repr(value))
    text = str(value).replace(" ", "").replace(" ", "")
    negative = len(text) > 2 and text[0] == "(" and text[-1] == ")"  # (1,500.00) = -1500
    if negative:
        text = text[1:-1]
    sign = text[0] if text[:1] in ("-", "+") else ""
    unsigned = CURRENCY_WORDS.sub("", text[len(sign) :].lstrip(CURRENCY_SIGNS))
    text = sign + unsigned  # ₹1,500 / -₹1,500 / Rs.1,500
    if negative and sign:
        raise BadValue("isn't a number (use e.g. 1500.50 or 1,500.50)")
    if negative:
        text = "-" + text
    if not (NUMBER.fullmatch(text) or GROUPED_NUMBER.fullmatch(text)):
        raise BadValue("isn't a number (use e.g. 1500.50 or 1,500.50)")
    try:
        return Decimal(text.replace(",", ""))
    except InvalidOperation as error:
        raise BadValue("isn't a number") from error


def _integer(value, column) -> int:
    number = _number(value)
    if number != number.to_integral_value():
        raise BadValue("has decimals, but the column is a whole number")
    if abs(number) >= 2**63:
        raise BadValue("is too large")
    return int(number)


def _decimal(value, column) -> Decimal:
    places = int(column.decimal_places)
    number = _number(value)
    if abs(number) >= Decimal(10) ** (MAX_DIGITS - places):
        raise BadValue("is too large")
    return number.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


def _parse_date_text(text: str, with_time: bool) -> datetime:
    parts = TIME_PARTS if with_time else ("",)
    if with_time:
        text = SECOND_FRACTION.sub(r"\1", text.strip())
    for date_format in DAY_FIRST_FORMATS:
        for time_part in parts:
            try:
                return datetime.strptime(text, date_format + time_part)
            except ValueError:
                continue
    if with_time:
        raise BadValue("isn't a date and time (use e.g. 01-04-2026 14:30)")
    raise BadValue("isn't a date (use e.g. 01-04-2026 or 2026-04-01)")


def _date(value, column) -> date:
    if isinstance(value, datetime):
        if value.time() != time(0, 0):
            raise BadValue("has a time, but the column is a date")
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, int | float) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str):
        raise BadValue("isn't a date (use e.g. 01-04-2026 or 2026-04-01)")
    if EXCEL_DAY_NUMBER.fullmatch(value):
        return EXCEL_DAY_ZERO + timedelta(days=int(float(value)))
    return _parse_date_text(value, with_time=False).date()


def _datetime(value, column) -> datetime:
    if isinstance(value, datetime):
        moment = value.replace(microsecond=0)
    elif isinstance(value, date):
        moment = datetime.combine(value, time(0, 0))
    elif isinstance(value, str):
        moment = _parse_date_text(value, with_time=True)
    else:
        raise BadValue("isn't a date and time (use e.g. 01-04-2026 14:30)")
    return timezone.make_aware(moment) if timezone.is_naive(moment) else moment


def _boolean(value, column) -> bool:
    if isinstance(value, bool):
        return value
    word = str(_text(value, column)).strip().lower()
    if word in TRUE_WORDS:
        return True
    if word in FALSE_WORDS:
        return False
    raise BadValue("isn't Yes / No (use Yes, No, Y, N, True, False, 1 or 0)")


CONVERTERS = {
    DatasetColumn.TEXT: _text,
    DatasetColumn.INTEGER: _integer,
    DatasetColumn.DECIMAL: _decimal,
    DatasetColumn.DATE: _date,
    DatasetColumn.DATETIME: _datetime,
    DatasetColumn.BOOLEAN: _boolean,
}
