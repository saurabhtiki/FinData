"""Which As-of dates a periodic report expects, and which of them are missing.

A report's schedule (Dataset.schedule) is a small dict; {} means "Any date" (nothing expected):
    {"type": "daily",   "every": 1, "start": "2026-01-01"}                       every day
    {"type": "weekly",  "every": 2, "weekdays": [0, 3], "start": "2026-01-05"}   Mon + Thu, every other week
    {"type": "monthly", "every": 3, "day": "end", "start": "2026-03-31"}         quarter-ends
    {"type": "monthly", "every": 1, "day": 31, "start": "2026-01-31"}            31st (28/29 in Feb)
"start" only sets the rhythm when "every" is more than 1 (which weeks / months count).

Example (Month-end, loaded 31-01-2026 and 31-03-2026, today 20-04-2026):
    missing_dates(...)   -> [28-02-2026]          (counted from the first loaded date)
    suggested_date(...)  -> (31-03-2026, False)   (30-04 is still ahead: the latest expected
                                                   date, e.g. for a corrected file)
    Loaded only 31-01-2026: suggested_date(...) -> (28-02-2026, True)  (the next one after it)
Month-end and quarter-end are calendar days (31-03, 30-06), even on a Sunday.
"""

import calendar
from datetime import date, timedelta

ANY, DAILY, WEEKLY, MONTHLY = "any", "daily", "weekly", "monthly"
TYPES = {ANY: "Any date", DAILY: "Daily", WEEKLY: "Weekly", MONTHLY: "Monthly"}
MONTH_END = "end"
MAX_EVERY = 99
WEEKDAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
UNITS = {DAILY: "day", WEEKLY: "week", MONTHLY: "month"}


def _month_end(day: date) -> date:
    return day.replace(day=calendar.monthrange(day.year, day.month)[1])


def _start(schedule: dict) -> date:
    try:
        return date.fromisoformat(schedule.get("start") or "")
    except (TypeError, ValueError):
        return date(2000, 1, 3)  # a Monday; only matters when "every" > 1


def _monthly_date(schedule: dict, year: int, month: int) -> date:
    last = calendar.monthrange(year, month)[1]
    wanted = schedule.get("day", MONTH_END)
    return date(year, month, last if wanted == MONTH_END else min(int(wanted), last))


def expected_dates(schedule: dict, start: date, end: date) -> list[date]:
    """Expected dates from start to end (both included); [] for "Any date"."""
    kind = (schedule or {}).get("type", ANY)
    every = int(schedule.get("every", 1)) if kind != ANY else 1
    if kind not in UNITS or start > end:
        return []
    anchor = _start(schedule)
    found = []
    if kind == MONTHLY:
        anchor_month = anchor.year * 12 + anchor.month - 1
        index = start.year * 12 + start.month - 1
        while True:
            year, month = divmod(index, 12)
            day = _monthly_date(schedule, year, month + 1)
            if day > end:
                return found
            if day >= start and (index - anchor_month) % every == 0:
                found.append(day)
            index += 1
    weekdays = set(schedule.get("weekdays") or [])
    anchor_monday = anchor - timedelta(days=anchor.weekday())
    day = start
    while day <= end:
        if kind == DAILY:
            wanted = (day - anchor).days % every == 0
        else:
            week = (day - timedelta(days=day.weekday()) - anchor_monday).days // 7
            wanted = day.weekday() in weekdays and week % every == 0
        if wanted:
            found.append(day)
        day += timedelta(days=1)
    return found


def missing_dates(schedule: dict, loaded, today: date) -> list[date]:
    """Expected dates with no data, from the first loaded date up to today."""
    if not loaded:
        return []
    have = set(loaded)
    return [day for day in expected_dates(schedule, min(have), today) if day not in have]


def suggested_date(schedule: dict, loaded, today: date) -> tuple[date, bool]:
    """(date to suggest on the upload page, is it missing?).
    The first expected date after the latest loaded one; when none has passed yet, the latest
    expected date (already loaded, e.g. for a corrected file). "Any date": today."""
    kind = (schedule or {}).get("type", ANY)
    if kind not in UNITS:
        return today, False
    have = set(loaded)
    if have:
        after = expected_dates(schedule, max(have) + timedelta(days=1), today)
        if after:
            return after[0], True
    # Nothing loaded yet, or up to date: the latest expected date up to today.
    cycle_days = {DAILY: 1, WEEKLY: 7, MONTHLY: 31}[kind] * int(schedule.get("every", 1))
    looked_back = expected_dates(schedule, today - timedelta(days=max(100, 2 * cycle_days)), today)
    if not looked_back:
        return today, False
    latest = looked_back[-1]
    return latest, latest not in have


def clean_schedule(raw, today: date) -> tuple[dict, list[str]]:
    """What the user picked, checked: (schedule, problems). Bad parts fall back to safe values
    so the form can be shown again with them."""
    if raw is None:  # not sent at all: any date
        raw = {}
    if not isinstance(raw, dict):
        return {}, ["The expected dates could not be read. Reload the page and try again."]
    kind = raw.get("type") or ANY
    if not isinstance(kind, str) or kind not in TYPES:
        return {}, ["Pick how often this report comes: Any date, Daily, Weekly or Monthly."]
    if kind == ANY:
        return {}, []
    problems = []
    try:
        every = int(raw.get("every", 1))
    except (TypeError, ValueError):
        every = 0
    if not 1 <= every <= MAX_EVERY:
        problems.append(
            f"“Every” must be a whole number from 1 to {MAX_EVERY}, e.g. 2 for every other {UNITS[kind]}."
        )
        every = 1
    try:
        start = date.fromisoformat(str(raw.get("start") or today.isoformat()))
    except ValueError:
        problems.append("“Starting from” must be a date, e.g. 05-01-2026.")
        start = today
    schedule = {"type": kind, "every": every, "start": start.isoformat()}
    if kind == WEEKLY:
        days = raw.get("weekdays") if isinstance(raw.get("weekdays"), list) else []
        clean_days = sorted({int(d) for d in days if str(d).isdigit() and 0 <= int(d) <= 6})
        if not clean_days:
            problems.append("Tick at least one weekday, e.g. Mon.")
        schedule["weekdays"] = clean_days
    if kind == MONTHLY:
        day = raw.get("day", MONTH_END)
        if day != MONTH_END:
            try:
                day = int(day)
            except (TypeError, ValueError):
                day = 0
            if not 1 <= day <= 31:
                problems.append("Pick a day of the month from 1 to 31, or Month-end.")
                day = MONTH_END
        schedule["day"] = day
    return schedule, problems


def describe(schedule: dict) -> str:
    """In plain words, e.g. "Every 2 weeks on Mon, Thu (from 05-01-2026)", "Month-end"."""
    kind = (schedule or {}).get("type", ANY)
    if kind not in UNITS:
        return "Any date"
    every = int(schedule.get("every", 1))
    if kind == DAILY:
        text = "Every day" if every == 1 else f"Every {every} days"
    elif kind == WEEKLY:
        days = ", ".join(WEEKDAY_NAMES[d] for d in schedule.get("weekdays") or [])
        text = f"Every {days}" if every == 1 else f"Every {every} weeks on {days}"
    else:
        day = schedule.get("day", MONTH_END)
        text = "Month-end" if day == MONTH_END else f"Day {day} of the month"
        if every > 1:
            text += f", every {every} months"
    if every > 1:
        text += f" (from {_start(schedule):%d-%m-%Y})"
    return text


# ---------- which loaded dates to bring into Transform (company data) ----------

ALL_DATES, MONTH_ENDS, MONTH_ENDS_LATEST, LATEST = (
    "all", "month_ends", "month_ends_latest", "latest",
)  # fmt: skip
DATE_PICKS = {
    ALL_DATES: "All dates",
    MONTH_ENDS: "Month-ends",
    MONTH_ENDS_LATEST: "Month-ends + latest",
    LATEST: "Latest date only",
}


def pick_dates(loaded, mode: str) -> list[date]:
    """The loaded As-of dates to bring, oldest first. A month-end is the LAST LOADED date of
    each month (28-03 when 31-03 isn't loaded). The latest month counts only when it is
    finished: its latest date is the calendar month-end (else it is still running).
    Daily data up to 10-12-2026: month_ends = 31-01 … 30-11 (11 dates),
    month_ends_latest = those + 10-12 (12), latest = [10-12]. Raises ValueError for a mode
    that isn't one of DATE_PICKS."""
    if mode not in DATE_PICKS:
        raise ValueError(f"Unknown dates choice: {mode!r}")
    days = sorted(set(loaded))
    if mode == ALL_DATES or not days:
        return days
    newest = days[-1]
    if mode == LATEST:
        return [newest]
    last_of_month = {}
    for day in days:
        last_of_month[(day.year, day.month)] = day  # sorted: the last one wins
    picked = list(last_of_month.values())
    if picked[-1] != _month_end(picked[-1]):
        picked.pop()  # the newest month is still running
    if mode == MONTH_ENDS_LATEST and newest not in picked:
        picked.append(newest)
    return picked
