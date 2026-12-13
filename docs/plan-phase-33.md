# Phase 33 plan: Tasks for periodic reports

**Status: done** (FinData: `tests/test_tasks.py`; CoinErp: `apps/findata_link/tests/test_tasks.py` on
PostgreSQL). Phase 32 plan: `docs/plan-phase-32.md`.

Build notes: the Tasks box sits on the report's **Dates** page, next to *Expected* (where the date plan
lives). One function, `tasks.sync`, compares the host's tasks with the data, date plan and settings, and
runs after every data change, settings / plan change and from the daily job. CoinErp needed **no core
change**: the link makes tasks the same way repeating tasks do (no "New task" message). Task owners must
open both FinData and Tasks in the company. Deleting a dataset cancels its open tasks. A missed daily run catches up on dates due up
to 7 days ago, no older (so removing an old date's data doesn't make a long-overdue task). Changing a
report to another kind cancels its open tasks.

## The idea
A periodic report already has a date plan (e.g. *monthly, month end*), and FinData already marks
missing dates. Phase 33 turns each expected date into a CoinErp task, and the upload closes it.

Example: *Trial balance*, monthly, month end. Tasks on, owner Ravi, show 3 days before, due 0 days after.
- 28 Dec: the task *"Upload Trial balance · 31 Dec 2026"* appears in Ravi's My tasks, due 31 Dec.
- 31 Dec: Ravi uploads the 31 Dec file. FinData closes the task: *"Done by FinData: Ravi uploaded 1,240 rows"*.
- If the upload is undone later, the task opens again.

Without CoinErp (the `demo/` project), no tasks are made. Instead, a daily late notice goes to the admins.

## What we agreed (grill-me)
| # | Decision |
|---|---|
| Q32 | One task per expected as-of date. Closed when data for that date arrives. Late = overdue in CoinErp. |
| Q33 | Only periodic reports with a date plan (not *Any date*), switched on per dataset. Transactions / masters: not now. |
| Q34 | **Tasks** section in dataset setup (admins): Make tasks on/off, Owner (one person from the company's people). |
| Q42 | Two numbers: **Show before** (default 3 days) and **Due after** (default **0** = due on the as-of date). |
| Q35/Q43 | When switched on, tasks are made for as-of dates within the show-before window from today. Past dates: none. |
| Q36 | No "New task" message. The task is in My tasks, and CoinErp's normal overdue reminders apply. |
| Q37 | A saved upload / Pull again bringing data for that date closes the task (done by the uploader, no reviewer). An upload with several dates closes each. |
| Q38 | Undo or date removal leaving no data for that date reopens the task, with a note. |
| Q39 | Closing a task by hand in CoinErp is allowed. FinData ignores it and doesn't reopen it later. |
| Q40 | Date plan changed: open tasks for dates no longer expected are cancelled. Switched off: all open tasks cancelled. Owner changed: open tasks move to the new owner. |
| Q41/Q48 | Standalone: no tasks. Each morning, one late notice per dataset through the `NOTIFY` hook, listing every date past its due date with no data. |
| Q44 | A due date on a CoinErp holiday / off day moves to the next working day. The as-of date never moves. |
| Q45 | Title *"Upload Trial balance · 31 Dec 2026"*, period label *"31 Dec 2026"*, link to FinData's upload page, category *FinData* (made per company), priority Medium. |
| Q46 | Owner leaves / loses FinData: no new tasks for that dataset, and a daily message to the admins: *"Trial balance: Ravi can't receive tasks any more. Pick a new owner."* Open tasks stay with Ravi. |
| Q47 | Daily job at 7 am (CoinErp: django-q2 schedule; standalone: `manage.py findata_daily` from Task Scheduler / cron). Safe to run twice or after a missed day: no duplicates. |

## Build steps

### FinData
1. **Settings on the dataset** (the Tasks box on the Dates page): `Dataset.task_settings` (JSON):
   `{"on": true, "owner": "12", "owner_name": "Ravi", "show_before": 3, "due_after": 0}`.
   It's only shown for periodic reports with a date plan. In standalone mode, the section shows only
   **Send late notices** and **Due after** (no owner).
2. **Task record**: new model `DueTask`: company_key, dataset, as_of, due_date, task_ref (the host's id),
   state (`open` / `done` / `cancelled` / `by_hand`), closed_by_upload. Unique per dataset and as_of, so
   repeat runs never duplicate.
3. **Hooks** (all optional, in `conf.py`):
   - `TASK_PEOPLE(request)` returns `[(id, name)]` for the owner picker.
   - `MAKE_TASK(task: dict)` returns the host's task ref. The host moves the due date off holidays. It
     raises `ValidationError` if the owner can't receive tasks.
   - `UPDATE_TASK(ref, action, **data)` with action `done` (by, note), `reopen` (note), `cancel` (note) or
     `owner` (new owner). If the host says the task was closed by hand, FinData marks it `by_hand`.
4. **`findata/tasks.py`**:
   - `run_daily(today)`: for every dataset with tasks on, makes tasks for expected dates in
     `[today, today + show_before]` that have no data and no task yet. Without `MAKE_TASK`, it sends late
     notices instead (dates where `as_of + due_after < today` and no data).
   - `dates_loaded(dataset, dates, by, rows)`: closes the matching open tasks.
   - `dates_gone(dataset, dates)`: reopens the tasks FinData closed whose date now has no data.
   - `settings_changed(dataset, old, new)`: cancels or moves open tasks (Q40).
5. **Wiring**: `dates_loaded` next to the Phase 31 "upload saved" call (upload confirm and Pull again).
   `dates_gone` next to "upload undone" and date removal. All are called after the save, never fail the
   upload, and log errors.
6. **Command**: `manage.py findata_daily [--date YYYY-MM-DD]` calls `run_daily`.
7. **Screen**: a Tasks section in dataset setup with tooltips, plus a small *"Next task: 31 Dec, due 31 Dec"*
   preview using `periods.expected_dates`.

### CoinErp (`apps/findata_link`)
8. Hooks:
   - `task_people` lists active people with FinData access in the company.
   - `make_task` checks the owner's FinData access, moves the due date with `off_days_of` /
     `move_off_day(NEXT)`, gets or creates the *FinData* category, and creates the task with no
     "New task" message (the same internal path repeating tasks use: no core change).
   - `update_task` covers done (via `mark_done`-like status change with a note), reopen, cancel
     (`cancel_task`) and owner change. It returns "by hand" if the task was already completed by a person.
9. Daily job: `setup_findata_jobs` command adds a django-q2 schedule at 7 am calling `findata.tasks.run_daily`.
10. Settings: `TASK_PEOPLE`, `MAKE_TASK` and `UPDATE_TASK` in `FINDATA`.

### Database changes (asking first, per CoinErp rules)
- FinData: `Dataset.task_settings` and the new `DueTask` table.
- CoinErp: none. Tasks use existing fields.

## Tests
- FinData (`tests/test_tasks.py`):
  - The window math: show before 3, due after 0, monthly / weekly / daily plans.
  - No back-filling; no duplicates on a re-run or after a missed day.
  - Closing on upload; several dates in one upload; reopen on undo and date removal; by-hand ignored.
  - Plan change cancels; switch off cancels; owner change moves.
  - Standalone late notice lists every late date, and stops once loaded.
  - A crashing hook never breaks an upload.
- CoinErp (`apps/findata_link/tests/test_tasks.py`, PostgreSQL):
  - Task made with the right title, period, category and owner, and no "New task" message.
  - Holiday moves the due date to the next working day.
  - Upload closes it; undo reopens it.
  - Owner without access → no task, and the admins are told.
  - The 7 am schedule is created once.

## Not in this phase
- Tasks for transactions / masters (no date plan).
- A reviewer on FinData tasks.
- Back-filling tasks for past missing dates.
