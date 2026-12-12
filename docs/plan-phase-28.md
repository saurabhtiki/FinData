# Phase 28 plan: Workspace fixes (View only, Errors & flags tables, name tables on load)

**Status: done.** New tests: `tests/test_workspace_view_mode.py`, `tests/transform/test_rules_tables.py`, `tests/transform/test_table_names.py` (database / API names in `test_sources.py`, company names in `test_company_data.py`), browser test `tests/e2e/test_workspace_view_names_journey.py`. Phase 27 plan: `docs/plan-phase-27.md`. Making dashboards with AI moves to Phase 29.

## 1. 👁 View or ✏️ Edit a workspace
- Each row on the Workspaces list gets **👁 View** and **✏️ Edit**. Clicking the name opens View.
- View uses the read-only mode the app already has (the "🔒 Read-only" bar). It does **not** take the edit lock.
  The bar shows "You opened it to view" and a **✏️ Switch to edit** button.
- Only people who may upload see Edit / Switch to edit. Viewers only get View.
- **Done editing** frees the lock and stays on the page in View mode (today it goes back to the list).
- Example: Priya opens "March Sales" with 👁 View while you edit it. Nobody is locked out.
- How: the tab's space is `w12r` (instead of `w12`); it shares `w12`'s tables in memory. `open_workspace` sets `read_only = "you opened it to view"` and skips `_lock`.

## 2. Errors & flags in tables (like Datasets)
- **All errors & flags** (first): one django-datatable with every found row from every rule.
  Columns: Rule, Kind (error/flag), Table, Row, What is wrong, Details. Search, sort, pages, CSV, filter by Rule / Kind / Table.
- **Rules list**: kind, rule name, table, rows found (or "Could not run"), Remove (edit mode only).
- **Click a rule** → its found rows in a django-datatable: Row, What is wrong, Details, then **that row's own columns**.
- Example: "Amount below 0" on Sales → 340 rows, search "Mumbai", download CSV.
- The Errors/Flags sheets in the Excel download stay as they are.

## 3. Name a table when loading
- "Check your rows" (files): each sheet or CSV gets a **Table name** box, filled with today's name (e.g. `FILE-Sheet1`) and changeable to `Sales`.
- Database, API and company data forms get the same box.
- A recipe is loaded and `Sales` is still missing → the box suggests `Sales`.
- Two tables can't share a name (any capitals). Message: "A table called “Sales” is already loaded. Pick another name."
- Names: 1–31 characters (Excel's limit for a sheet: the download is an Excel file), not blank, not used twice.
- A JSON file loaded on its own still loads at once (its usual name); with other files it gets a box. Database, company and API boxes are optional: blank = the usual name.
- **No box in ⟳ Update data**: there the new file replaces a table that already exists, so its name stays.
- **No rename later** (kept simple): steps, rules, notes and links refer to tables by name.

## What we agreed (grill-me)
- Q1 two buttons, name → View · Q2 viewers only View · Q3 rule found rows as a datatable with the row's columns
- Q4 an "All errors & flags" table first · Q5 a name box at load, every source · Q6 no rename later
- Q7 this is Phase 28 · Q8 no box in Update data · Q9 suggest the missing recipe name
- Q10 the "All" table without each row's own columns · Q11 Done editing → stay in View

## Tests
- View: no lock taken, changes refused, Switch to edit takes the lock, viewer never sees Edit, Done editing → View.
- Errors & flags: All table and per-rule table (rows, search, CSV), Remove hidden in View.
- Names: custom name used, duplicate refused, recipe name suggested, Update data keeps the name.
- Browser test: upload an Excel file as `Sales`, add a rule, open its table, switch View ↔ Edit.

## Review fixes (/code-review)
- Every typed name is checked before any data is read or dropped; a refused name keeps the files waiting (pick another, Load again).
- A JSON file with several lists: "Name – list" is shortened to fit 31 characters, never refused for length.
- Typed names are kept free for their own tables: an unnamed table gets `_2`, not the typed name (database, company data).
- The query's name has its own box (`query_name`), so a database table called "query" can't clash with it.
- A name taken in another tab while the fix screen is open: "Upload the files again and pick another name."
- Two JSON files with the same file name each get a box; a JSON file loaded alone gets the missing recipe name.
