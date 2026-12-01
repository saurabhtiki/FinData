# Phase 9: Expected-dates schedule, set while defining a periodic report

**Status: built and tested** (256 normal + 9 e2e).
- Missing dates are still counted from the first upload. The "Starting from" date only sets the rhythm.
- The old choices were converted by migration 0009; each one expects the same dates as before (tested over 2025–2027).
- On the Dates page, the "Expected" control is a dropdown button that shows the current setting.


## Context
Today a periodic report's "Expected" setting is a fixed list (Any date, Every day, Weekdays,
Mon–Sat, Month-end, Quarter-end). It can only be set later, on the **Dates** page.
The user wants:
1. To set it in the **New dataset** editor when Kind = Periodic report (better UX).
2. A flexible schedule instead of the fixed list:
   - **Any date**: the default. No dates are expected.
   - **Daily**: every N days (1 = every day).
   - **Weekly**: tick one or more weekdays, every N weeks (1 = every week, 2 = every other week).
   - **Monthly**: one day of the month (1–31) or Month-end, every N months.

## Decisions (confirmed by the user)
1. Set it in the **editor (New and Edit)**. The Dates page keeps its quick box. Both change the same setting.
2. A **"Starting from" date** (default: today) sets the rhythm. It shows only when N > 1.
   Example: every 2 weeks on Mon, from 05-01-2026 → 05-01, 19-01, 02-02, …
3. Monthly takes **one day or Month-end**. A day the month doesn't have (31 in Feb) falls to the
   last day (28/29 Feb).
4. Old values are **converted automatically**:
   - every day → Daily, every 1 day
   - weekdays → Weekly Mon–Fri
   - Mon–Sat → Weekly Mon–Sat
   - month-end → Monthly, Month-end, every 1 month
   - quarter-end → Monthly, Month-end, every 3 months, starting 31-03 of the current year
   - any → Any date
5. **Missing dates start at the first upload**, as they do today. The start date only sets the rhythm.
6. **Copy from another company** copies the schedule too.

Choices I made (small): N is 1–99. Weekly must have at least one day ticked. Every error message
names the fix, e.g. "Tick at least one weekday, e.g. Mon."

## Changes
**Model + migration** (`findata/models.py`, new `migrations/0007_schedule.py`)
- Add `Dataset.schedule = JSONField(default=dict)`. Examples:
  `{"type": "weekly", "every": 2, "weekdays": [0, 3], "start": "2026-01-05"}`,
  `{"type": "monthly", "every": 3, "day": "end", "start": "2026-03-31"}`. An empty `{}` means Any date.
- Data migration: convert `how_often` as in Decision 4, then remove `how_often` and `HOW_OFTEN_CHOICES`.

**`findata/periods.py`** (pure Python, same style as now)
- `expected_dates(schedule, start, end)` handles any / daily / weekly / monthly with N and the start date.
  - Daily: (day − start) is a multiple of N days.
  - Weekly: the weekday is ticked, and the week counted from the start's Monday is a multiple of N.
  - Monthly: the day (clamped to the month's last day, or month-end), and the month counted from the start month is a multiple of N.
- `missing_dates(schedule, loaded, today)` and `suggested_date(schedule, loaded, today)` keep their logic.
  The look-back in `suggested_date` grows with the schedule (at least one full cycle, not a fixed 100 days),
  so "every 6 months" still finds the last date.
- New `clean_schedule(raw) -> (schedule, errors)`, shared by the editor and the Dates page.
- New `describe(schedule)` returns text like "Every 2 weeks on Mon, Thu (from 05-01-2026)",
  "Month-end, every 3 months" or "Any date". It replaces `get_how_often_display` in tooltips and messages.

**Shared controls** (new `templates/findata/partials/schedule_fields.html`, Alpine + DaisyUI)
- Type buttons (join): Any date / Daily / Weekly / Monthly.
- "Every [N] days/weeks/months". Weekday toggle chips Mon…Sun. Monthly: day box or a "Month-end" toggle.
- "Starting from" date, shown only when N > 1.
- A live sentence that says what the schedule means, e.g. "Expected every other Monday from 05-01-2026".
- Each control has a tooltip.

**Editor** (`templates/findata/editor.html`, `findata/definition.py`, `findata/views.py`)
- A new "Expected dates" card, shown only when `kind === 'snapshot'`. Its values go into the posted definition JSON.
- `blank_payload()` gets `schedule: {}`. `payload_of()` includes the schedule, so Copy carries it too.
- `check()` calls `clean_schedule` and adds its errors to the form errors. For other kinds, the schedule is saved as `{}`.
- `save()` sets `dataset.schedule`.

**Dates page** (`templates/findata/dates.html`, `upload_views.how_often`, URL unchanged)
- The "Expected" select becomes the shared partial in a small popover/collapse. The view saves it with
  `clean_schedule` and `.update()`, so the definition's "changed" time stays the same, as it does now.

**Upload page** (`upload_views.py:221`, `upload_start.html`): pass `dataset.schedule`, and use `describe()` in the "missing" tooltip.

**Docs**: update `docs/plan.md` (this phase), the user guide section on periodic reports, and "Current phase" in `FinData/CLAUDE.md`.

## Verification
- `tests/test_periodic.py`:
  - `expected_dates` for each type, with N = 1 and N > 1.
  - Weekly with several days and N = 2.
  - Monthly day 31 in Feb and in a leap year. Monthly month-end every 3 months (the same dates as old quarter-end).
  - `suggested_date` with a long interval. `describe()` text. `clean_schedule` errors.
  - Update the existing how-often view tests to use the schedule.
- Migration test: each old value converts to a schedule that gives the same `expected_dates` as before, over 2026.
- `tests/test_definition.py`:
  - Create a periodic report with a weekly schedule from the editor payload.
  - A bad schedule gives clear errors.
  - Copy keeps the schedule. A non-periodic kind saves `{}`.
- e2e (Playwright): New dataset → Periodic report → Weekly Mon + Thu, every 2 weeks → Create → the Dates page shows the right missing days.
- Run `uv run pytest` (normal + e2e), then `/code-review`.
