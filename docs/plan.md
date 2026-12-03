# Phase 13: Edit rows on screen (add, change, delete)

**Status: built and tested** (319 normal + 13 e2e).
After `/code-review`:
- Editing one cell no longer rewrites a date-time column (the form has no seconds, so 10:30:45 was saved as 10:30).
- "Set a column" on every matching row leaves rows marked to delete as "to delete".
- Problems found at Review name rows by their key ("is in rows C1, C2"), with "Remove from draft".
- Edits that no longer fit a changed column type give a clear problem, not an error page.
- Two clicks at once can't start two drafts (the dataset row is locked while the draft is made).
- A periodic Add with a bad As-of date is refused. A key retyped only in other capitals (c001 → C001) gets a message instead of nothing.
- Not changed: drafts are never cleaned up by age (decision 2). Deleting a dataset drops its drafts' tables.
Phase 12 plan: `docs/plan-phase-12.md`. "One recipe → several datasets" stays **on hold**.

## Context
Today the only way to change a row is to upload a file. To fix one wrong city you build a file
with that row and upload it. This phase lets you add, change and delete rows on the Data screen.
Every edit still goes through the Phase 12 preview, Confirm, the change log and Undo, the same as
an upload.

Example: on Customers, tick 3 rows → "Set a column" → City = Mumbai → the bar says
"3 changes not saved" → **Review & save** → the preview shows 3 yellow cells ~~Delhi~~ → Mumbai →
**Confirm**. History lists "Screen edits · 3 changed", and Undo puts Delhi back.

## What the user sees
1. **Data screen, "Edit rows" switch** (only for people who can upload). When it's on:
   - a tick-box column on the left, with "tick all on this page" in its header
   - **Edit** and **Delete** buttons on each row, and an **Add row** button above the table
2. **Add / Edit form** in a pop-up window:
   - one input per column, typed: date picker, number, Yes / No switch, text
   - a linked master column (e.g. Account code) gets a search-as-you-type pick list
   - each column's help text as the hover text, and a * for required columns
   - errors appear next to the input ("Amount: “12a” is not a number")
3. **When rows are ticked**, a bar appears: "3 ticked · **Delete ticked** · **Set a column…**".
   "Set a column" asks for one column and one value, then applies it to every ticked row.
4. **A "not saved" bar** at the top: "5 changes not saved · **Review & save** · Discard".
   Rows you've edited but not saved are marked in the table (a small "edited" badge).
5. **Review & save** opens the Phase 12 preview. It shows only the rows you touched
   (New / Changed / Deleted), then **Confirm**, with the same checks as an upload.
6. **History** shows a "Screen edits" batch. Undo works as for any upload.
7. **Warning** on datasets that are usually filled by Full refresh or a recipe:
   "The next Full refresh may undo edits made here."

## How it works (simple)
- Edits are kept in a **draft**: an Upload of a new kind, "Screen edits", with a small table of
  edits. Each edit holds the row's key, the action (add / change / delete) and **only the cells you
  changed**. Example: {key: C001, action: change, cells: {city: "Mumbai"}}.
  Keeping only the changed cells means someone else's upload of other columns isn't overwritten.
- **Review & save** builds the stage table from the saved rows plus your edits, then runs the same
  checks, counts and preview as an upload. A new mode, "Screen edits", deletes only the rows you
  deleted. Nothing else is touched (no Full refresh).
- **Confirm** writes the change log and the rows in one transaction, as an upload does.
  So Undo needs no new code.
- The tick boxes use django-datatable's existing `lead_column` support. There is no change to the
  package.

## Files (expected)
- `findata/models.py`: source kind "screen", mode "edits", draft status; migration.
- `findata/edits.py` (new): the draft (add, change, delete, set a column, discard) and building the
  stage table from it.
- `findata/upload.py`: the "edits" mode in `_check`, `_count`, `_build_preview` and `confirm`.
- `findata/edit_views.py` (new) and `urls.py`: the form, bulk actions, the bar, Review & save.
- Templates: `data_table` / `data_row` (tick boxes, buttons), `partials/row_form.html`,
  `partials/edits_bar.html`.
- Tests: `tests/test_edits.py`, plus an e2e journey.

## Decisions (grill-me, confirmed)
1. **Draft per person per dataset.** Two people can edit at once. Whoever saves second gets a
   fresh preview against the new data.
2. **The draft stays until it is saved or discarded**, even after logout. There is no auto-delete.
3. **A pop-up form per row.** Excel-style cell editing may come later.
4. **Key change** (A100 → A101): saved as "delete A100 + add A101", and needs an extra tick
   "Yes, change the key". It is blocked if other data uses A100.
5. **Deleting a master row others use** is blocked at the click: "C001 can't be deleted: 14 rows in
   Sales use it." It is checked again at Confirm.
6. **Bulk actions** work on the ticked rows. After you tick a whole page, a link offers
   "Tick all 240 rows that match your filter" (up to 10,000).
7. **Set a column:** any non-key column. Blank is allowed unless the column is required.
8. **Periodic reports:** edits stay inside the As-of date picked on the Data screen. Add row fixes
   that date.
9. **Who:** the same people who can upload. There is no new permission.
10. **Overwrite warning** when the last saved upload was a Full refresh or used a recipe.
11. **Edited, not saved:** the table shows the saved value with an "edited" badge. The hover text
    says "will be Mumbai", or "will be deleted" for a deleted row. New rows show only in the bar's count.
12. **Back from the preview:** "Back to editing" and Cancel keep the draft. Only Discard throws it away.
13. **Add a row whose key exists:** refused, with "C001 already exists: use Edit instead".
14. **An edited row deleted meanwhile** (e.g. by a Full refresh): listed at Review as
    "C005 no longer exists: your change was not used", with a "Remove from draft" button.
    The other edits still go through.
15. **A column removed meanwhile:** its edits are dropped at Review, with the note
    "Region no longer exists: 2 edits dropped".
16. **Pick list for linked masters:** shows the code and the master's first text column, e.g.
    "A100 · Cash in hand", and searches both.

## Test plan
- Add a row → preview shows it green → Confirm → it's in the table and the change log.
- Edit one cell → only that cell is yellow; another user's upload in between doesn't lose their
  other columns.
- Delete ticked (3 rows) → 3 red rows → Confirm → gone; Undo brings them back.
- Set a column on 3 ticked rows → 3 changed cells.
- Bad value in the form → a specific error, nothing saved to the draft.
- Deleting a master row other data links to → blocked, with the datasets that use it named.
- Key change → shows as delete + add.
- Periodic report: edits stay inside the picked As-of date.
- Discard → the draft and its table are gone.
- e2e: Edit rows on → change a cell → Review & save → yellow cell → Confirm → History has the batch.
