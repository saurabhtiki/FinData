# Phase 12: Preview shows every row, with colours

**Status: built and tested** (289 normal + 12 e2e).
After `/code-review`:
- Button counts come from the upload's counts (Add / update: Not in file = saved rows − changed − unchanged), so a big preview table isn't counted again on each click.
- The preview goes back to the mapping when another upload was confirmed or the definition changed (the same check as Confirm).
- A key keeps the saved spelling (file `a1`, saved `A1`: the preview shows `A1`).
- One preview model is cached per upload (the newest 20), not per dataset.
- The "Per date" summary uses django-datatable (fixed table with its own CSV).
"One recipe → several datasets" is **on hold** (it was going to be Phase 12).
On-screen editing (add, change and delete rows) comes after this phase and reuses this preview.

## Context
Today the preview shows only counts and the New / Changed / Deleted tabs, with at most 2,000 rows.
When nothing changes, you see just "Nothing to update" and no rows, so you can't check
what the file actually holds compared with what is saved.

Example, today: Customers.xlsx gives 0 new · 0 changed · 0 deleted · 6,486 unchanged, plus a blue message.
Example, after this phase: the same counts sit on filter buttons. The table below lists all 6,486 rows,
greyed out. Click **Changed 3** and you see only those 3 rows, with `~~Delhi~~ → Mumbai` in yellow.

## What the user sees
1. **One table** replaces the tabs. It has a **Status** column, and its colours are:
   - New: green row
   - Changed: only the changed cells are yellow and show ~~old~~ → **new**. The hover text says "was Delhi, now Mumbai".
   - Deleted: red row, crossed out
   - Unchanged: plain grey text
2. **Filter buttons** above the table, with counts: `All · New · Changed · Deleted · Unchanged`.
   A button with 0 rows is greyed out.
3. A **"Only changed columns"** switch hides the columns where no row changes. The key columns always stay.
4. Search, sort, pages and CSV work as on the Data screen. The CSV has the Status column too.
5. **No 2,000-row limit.** The server pages through every row.
6. When nothing changes, the table still shows, with a small note above it: "Nothing to update".
7. Every upload kind gets this screen: file, database pull, API, recipe.

## How it works (simple)
- When the preview is made, FinData also fills a temporary **preview table** next to the staging table.
  It holds one line per row: its status, its values, and the old value of each changed cell.
  It is deleted at Confirm or Cancel, the same as the staging table.
- The screen reads the preview table through `django-datatable`, as the Data screen does
  (pattern: `browse.row_model`). There is no change to the datatable package.

## Files (expected)
- `findata/upload.py`: build and drop the preview table; replace `preview_rows`.
- `findata/upload_views.py`: `preview` uses one table with filter buttons; the tabs are removed.
- `findata/browse.py`: a model for the preview table (same idea as `row_model`).
- `findata/templates/findata/upload_preview.html` and a new `partials/preview_row.html`: colours, tooltips, switch.
- Tests: `tests/test_upload.py`, `tests/test_recipe.py`, e2e upload journey.

## Decisions (grill-me, confirmed)
1. **Not in file (kept):** in Add / update mode, saved rows missing from the file get their own button,
   "Not in file (kept) 14", shown in light grey with the note "stays as saved".
2. **Starting button:** the first one with rows, in the order Changed → New → Deleted. If nothing changes, All.
3. **Changed cell:** `~~Delhi~~ → Mumbai` on yellow; the hover text says "was Delhi, now Mumbai".
4. **Columns the file doesn't fill:** saved value in grey italics; the header's hover text says "Not in this file: saved values stay".
5. **Periodic reports:** a small collapsible "Per date" summary above the table, plus an As-of date column to filter on.
6. **Size:** always build the preview table, with no row limit. Log how long it takes.
7. **Rows per page:** 50 by default, changeable.
8. **"Only changed columns":** off at the start. When on, it hides every column with no change, including unfilled ones; key columns and Status stay.
9. **CSV:** Status is the first column (New / Changed / Deleted / Unchanged / Not in file), and a changed cell reads `Delhi → Mumbai`.
10. **Search:** matches the file's (new) values and the key, not the old values.
11. **Nothing changes:** the table shows, with no Confirm button (as today).
12. Abandoned previews: the preview table is dropped with the staging table (`sweep_stale`, Cancel, Confirm).

## Test plan
- Counts on the buttons match today's counts (New / Changed / Deleted / Unchanged).
- A changed cell shows old → new; unchanged cells in a changed row are plain.
- Full refresh shows the deleted rows; Add / update shows none, and shows the "Not in file (kept)" rows instead.
- "Only changed columns" hides unchanged and unfilled columns, and keeps the key and Status.
- Search "Mumbai" finds the row changing to Mumbai; search "Delhi" (its old value) doesn't.
- 5,000+ rows: page 3 works, search finds a row, CSV has every row and a Status column.
- The preview table is gone after Confirm, after Cancel, and after Undo.
- Periodic report: rows of each As-of date are shown correctly.
- Recipe, database and API uploads reach the same screen.
- e2e: upload a file with 1 change, click "Changed", see the yellow cell, Confirm.
