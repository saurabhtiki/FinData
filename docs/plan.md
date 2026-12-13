# Phase 34 plan: Follow-up columns on periodic reports

**Status: done** (`tests/test_follow_ups.py`, `tests/e2e/test_follow_ups_journey.py`). Phase 33 plan: `docs/plan-phase-33.md`.


## Context
Teams want to add their own notes to an uploaded dated report. Example: the Receivables list comes in every day. Seven sales executives each type, for their own bills: Expected date, Expected amount, Remarks.
- The file never has these columns.
- Uploads must never wipe them.
- They must carry over to the next date's list.
- Each executive sees only their own bills.
- Managers allot bills to executives using saved filter rules.

All of this lives in FinData, so it also works standalone. CoinErp plugs in through hooks and a menu link.

## Agreed decisions
| Topic | Decision |
|---|---|
| Datasets | Periodic reports only |
| Column types | Text, Date, Decimal, Pick-list (list of choices), Yes/No |
| Filled by | The follow-up screen only. Never by an upload, mapping or Excel template |
| Carry-over | Admin ticks "Match on" columns (for example Party + Bill no + Bill date). A new date's rows take the values from the nearest earlier date, or from the same date's old rows when that date is re-uploaded. A group with one row is copied. A group with several look-alike rows is copied in order (by Row ID / file order) when both days have the same count. If the counts differ, the values stay blank and the rows are marked **Please re-check** |
| Who sees | Executives see only their own bills, on the **latest date only**. Older dates are read-only |
| Rights | The owner and managers may edit every follow-up column |
| Saving | Each row is saved at once (htmx). Every change is logged: who, when, column, old → new |
| Managers | New hook `FOLLOW_UP_MANAGER(request) -> bool`. Default: staff |
| People | New hook `FOLLOW_UP_PEOPLE(request) -> [(user_id, name)]`. Default: active Django users |
| Allotting | Tick rows (or select all matching) → **Allot to**. Or save the filter as an **allot rule** (filter → person), run from top to bottom; the first match wins; no match → **Not allotted** |
| Hand changes | Allotting by hand wins over rules, and it carries over to the next dates |
| Rule changes | Re-allot the latest date at once, leaving hand-allotted rows alone |
| Undo of an upload | Warn ("15 follow-up values typed since will be lost"), then allow. The log keeps them |
| Visible elsewhere | Yes: Browse, Transform company data, rules and dashboards see them as read-only columns, plus "Allotted to" |
| Reminders | Not in this phase |

## How it is built
**Storage.** The follow-up columns are real columns of the report's table, so every other screen sees them for free. Four extra system columns are added: `_owner`, `_owner_name`, `_owner_by_hand`, `_recheck`. "Allotted to" is shown from `_owner_name`.
- Row identity is As-of + key. If the report has no key, turning on follow-ups turns on **Row ID**. That reuses Phase 14.

**Models** (`findata/models.py` + migration):
- `DatasetColumn.is_follow_up` (bool) and `DatasetColumn.choices` (JSON list, for pick-lists).
- `Dataset.follow_up` (JSON): `{"on": true, "match_on": ["party", "bill_no"]}`.
- `AllotRule`: dataset, position, filters (JSON in the Phase 30 filter shape), person_id, person_name, created_by.
- `FollowUpLog`: dataset, as_of, row_key, column, old, new, by, at. The same model logs allot changes too (column = "Allotted to").

**New `findata/follow_ups.py`.** Pure functions with no views:
- `carry_over(dataset, upload)`: runs inside the confirm transaction, using SQL `ROW_NUMBER() OVER (PARTITION BY match_on ORDER BY row order)` with group counts on both sides.
- `apply_rules(dataset, as_of)`: builds each rule's WHERE with the existing `_filter_where` in [transform_company.py:196](findata/transform_company.py#L196), skips `_owner_by_hand` rows, first match wins.
- `allot(dataset, keys_or_filter, person, user)`, `save_row(dataset, key, values, user)` (checks owner/manager, latest date only, type and choices), `history(dataset, key)`, `typed_since(upload)` (for the undo warning).
- `people(request)` / `is_manager(request)`: hooks with defaults, the same pattern as `people()` in [tasks.py:79](findata/tasks.py#L79).

**Changes to existing code:**
- [upload.py](findata/upload.py): `plan_for` / mapping / required checks leave out follow-up and `_` columns. After the inserts in `confirm` ([upload.py:1144](findata/upload.py#L1144)), call `carry_over` + `apply_rules`. Before replaced rows are deleted, keep their follow-up values in a temp table for the same-date carry-over. `undo_problems` adds the warning.
- [schema_builder.py](findata/schema_builder.py): add or drop the follow-up and system columns through the existing safe `apply_changes`.
- Definition screen ([definition.py](findata/definition.py) + its form/template): for periodic reports only, a **Follow-up columns** section (label, type, choices, help) and **Match on** ticks.
- [template_file.py](findata/template_file.py) and the Phase 13 edit screens ([edits.py](findata/edits.py)): leave out follow-up columns.
- [conf.py](findata/conf.py): add the two hooks, with docs. Document them in `docs/project.md`.

**New screens** (`findata/follow_up_views.py`, templates, urls; DaisyUI + htmx; django-datatable for the tables, with a custom row template only where ticks and inputs are needed):
1. **/findata/follow-ups/**: "My follow-ups", a list of reports where I have rows (the CoinErp menu link).
2. **Report follow-up page**: latest date; my rows (managers see all, with an "Allotted to" filter); inline inputs with a Save button per row; a **Please re-check** filter; 🕘 history per row; tooltips on every column.
3. **Allot page** (managers): the Phase 30 filter builder on top; matching rows below with ticks → **Allot ticked / Allot all N matching → [person ▼]**, or **Save as rule**. A rules list with drag order, edit, delete, and a **Not allotted (N)** count.

## Verification
- `tests/test_follow_ups.py` (pytest, test Postgres), covering:
  - Carry-over: a unique match; look-alike rows with equal counts (in order); different counts (blank + re-check); re-uploading the same date.
  - An upload, a Full refresh or the template never touches follow-up columns.
  - Rules: order, first match wins, hand-allotted rows kept, rule change re-allots the latest date only.
  - Rights: an executive can't see or save another person's row or an older date; a manager can.
  - The log records old → new; the undo warning shows the count.
  - Hooks missing or failing fall back to the defaults.
- Browser test (Phase 7 style) in `demo/`: define Receivables with 3 follow-ups → upload 12 Dec → allot by rule → executive saves a row → upload 13 Dec → values carried over.
- Run the full test suite, then `/code-review`. Update `CLAUDE.md` "Current phase", `docs/project.md` roadmap and `docs/plan.md`.
