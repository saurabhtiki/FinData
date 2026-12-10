# Phase 23 plan: Report dates (delete many, pick which dates, no duplicate "As of")

**Status: done.** Grill-me Q1–Q6 all "yes". All 3 improvements in ONE step (one commit).
Build notes: the Dates page sends ticked dates by POST (hundreds don't fit in a web address);
the confirm page's button adds `confirmed=yes`. "Month-ends" on a report with no finished month
yet says so ("pick Month-ends + latest or Latest date only") instead of loading an empty table.
Review: the "Amount 2" rename (Q4) and the month-end rule (Q3) kept as agreed.
The AI assistant (what Phase 22 prepared for) is a later phase. Phase 22 plan: `docs/plan-phase-22.md`.

## What the user asked for (agreed in the suggestions round)
1. Periodic report: delete the data of **many selected dates** at once.
2. Workspace → Company data → a report: bring only **every month-end**, **month-end + latest date**,
   or **latest date only** (default stays "all dates").
3. If the dataset already has a column called "As of", that column becomes **"As of 2"**
   (the date column added by the report stays "As of").

## What already exists (so we do not rebuild it)
- The **Dates** page already lists loaded dates, and each row has a **Remove** button for ONE date
  (`upload_views.remove_date` → `upload.remove_date`). It is saved as an upload ("Remove a date"),
  so **History → Undo** puts the rows back. Improvement 1 = the same thing for many dates.
- `transform_company._labels()` already keeps names unique. Improvement 3 only changes the
  fallback name (today the stored name such as `as_of`; new: "As of 2").

## Decisions
- **Improvement 1 – same rules as today's Remove**: needs upload permission; asks to confirm;
  **can be undone**: **one history line for the whole delete**, so **one Undo** brings every date back
  (Undo only works on the newest line, so one line per date would need several Undos).
  Example: tick 12 Jan, 13 Jan, 14 Jan → "Delete 3 dates (about 1,800 rows)?" → Delete →
  1 history line "Removed 3 dates (12-01-2026, 13-01-2026, 14-01-2026)" → Undo → all 3 back.
  Whole thing is **all-or-nothing**: if one date fails, none are deleted. Ticking one date = today's Remove.
- **Improvement 2 – month-end** = the **last loaded date of each month** (28 Mar if 31 Mar is not loaded).
  An unfinished current month is **left out** of option 2, but **latest date** adds it in option 3.
  **The latest month counts as finished only if its latest date is the real calendar month-end.**
  Examples: daily data up to 10 Dec → Dec left out; data up to 30 Nov → Nov in;
  weekday data up to Fri 28 Nov → Nov left out until a December date is loaded.
  Example (daily data up to 10 Dec): month-ends = Jan…Nov (11 dates); +latest = 12 dates; latest = 1 date.
- The choice is **saved with the table** (like the dataset name), so ⟳ Update data and recipe replays use it,
  and "latest" is worked out again each time (it moves forward by itself).
- **Row limit**: the "too many rows" check counts only the rows that will be read, so a big daily
  report is not refused when only month-ends are asked for.
- The dropdown shows only for periodic reports; other datasets are unchanged.
- **Improvement 3 – space separator** ("As of 2", "As of 3"), for every clash, so a second "Amount" is
  "Amount 2" (old workspaces that showed `amount_2` show "Amount 2" after the next refresh; a step
  that named `amount_2` shows the usual "column not found" message and the column is picked again once.
  Rare: only when a dataset has two columns with the same label).
  Capital letters are ignored when comparing ("as of" = "As of").

## How it is built (short)
**Improvement 1**
- `upload.py`: `remove_dates(dataset, days, user)`, one transaction, **one Upload** ("Remove dates")
  whose change log holds every removed row; `remove_date` becomes a one-date call of it. Check that
  Undo (which today reads `as_of_date`, one date) puts back the rows of every date, and that the
  History line names the dates.
- `upload_views.py` + `urls.py`: `dates/remove/` (GET = confirm page, POST = delete) for the ticked dates.
- `partials/date_row.html` / `dates_table.html`: a tick box per row, "Select all", and a
  **Delete selected** button (tooltips on both). Existing single **Remove** stays.
- Confirm page: `date_remove_many.html`, listing the dates and row totals.

**Improvement 2**
- `periods.py`: `pick_dates(loaded_dates, mode)` → the dates to keep (pure function, easy to test).
- `transform_company.py`: `read(request, name, max_rows, dates="all")`; keeps only those dates
  and counts only those rows. `company_data.py`: `source_of(name, dates)`, `read(...)`,
  `read_source(...)` pass `dates` on (only when not "all", so a host module without it still works).
- `company_tables.html` + `company_load` view: the "Dates to bring" dropdown per report; the
  table label shows it, e.g. "company: Stock (month-ends)".

**Improvement 3**
- `transform_company._labels()`: when a name is taken, use "<name> 2", "<name> 3"… (space), not the stored name.

## Tests (written and run with the build)
- 1: delete 3 of 5 dates → 3 gone, 2 stay; one history line naming the 3 dates; one Undo brings all 3 back;
  single-date Remove still works as before (old history lines still undo);
  no permission → refused; a date with no rows → nothing deleted; not a periodic report → 404;
  confirm page shows counts.
- 2: `pick_dates` for all four modes (daily data, a month with no 31st loaded, only one date,
  empty report, latest = month-end, latest = 30 Nov / weekday 28 Nov); `read` returns only those dates; row limit counts only them;
  saved choice used by ⟳ Update data and by a recipe replay; old source without "dates" = all dates.
- 3: dataset with its own "As of" → "As of 2"; two clashes → "As of 2", "As of 3"; a second "Amount" →
  "Amount 2"; SELECT over the dataset sees the same names; no clash → names unchanged.
- Whole existing suite (2,146 normal + 23 e2e) must still pass.

## End of phase
Update "Current phase" in `FinData/CLAUDE.md`, run `/code-review`.

## Not in this phase
"Keep 1 per week" quick button; filtering inside the user's own SELECT; changing the Dates calendar.
