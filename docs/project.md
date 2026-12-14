# FinData — scope & requirements

## What it is
A reusable Django add-on that **builds and keeps a financial database per company**, for financial
controlling and analysis. Later, queries and dashboards (My Insights) read from it.

Unlike My Insights and plain Transform (data in memory; under a company, Transform work can be kept as a saved workspace), **FinData keeps data at rest** in PostgreSQL.

```
define datasets → upload files (CSV/Excel get a "Check rows" step: click the row that has the headers, how many bottom rows to skip; Transform Data's row picker, starting on last upload's pick) (or a SQL database, or another app's JSON API) → map columns (odd cells like N/A or - in a number or date column: pick blank, 0 or refuse) → check → preview changes → confirm → saved
```

## Three kinds of dataset
| Kind | Examples | How a row is matched | Upload rule |
|---|---|---|---|
| **Master** | Chart of accounts, debtors, creditors, stock items | Its **key**, e.g. `account_code` | Add / change / delete, after preview + confirm |
| **Transaction** | Sales, purchase, cash / bank | Its key, e.g. `voucher_no + line_no` | Same as master |
| **Periodic report** | Receivables, payables, daily trial balance, stock summary | **As-of date** + key | Same as-of date uploaded again = that date is replaced. Trends: day / week / month |

## Decisions
| Topic | Decision |
|---|---|
| Database | **PostgreSQL** stores the data (separate databases for development, test, production). **DuckDB** reads it for fast reports (later phase). |
| Companies & users | The **host app owns them**. FinData asks the host "which company is this user working on?" through a settings hook. |
| Company isolation | **One Postgres schema per company**: `co_acme.chart_of_accounts`, `co_acme.sales`. |
| Definitions | **Each company defines its own datasets** (columns can differ between companies). |
| Matching rows | Every dataset has a **key** (one or more columns, e.g. `voucher_no + line_no`). |
| Row ID | Optional **"Add Row ID"**: a `row_id` column that numbers itself (1, 2, 3…), for other apps to point at a row. **No key**: Row ID is the key, so uploads only add rows (rows are fixed on screen), and the preview warns of rows that look like saved ones. **1 key column**: not allowed (that column already names the row). **2+ key columns**: an extra fixed number; matching stays on the key, and an updated row keeps its number. Full refresh / Replace dates on a no-key table give the re-added rows new numbers (warned in the preview). Undo puts a row back with its old number. |
| Rows missing from a file | **User picks per upload**: *Full refresh* (missing = delete) or *Add / update only* (missing = keep). Always previewed and confirmed. |
| Key spelling | Keys, links and Unique columns match **without case** (`ab` = `AB`); the first spelling is kept. |
| Links (foreign keys) | Real database links. An upload is **blocked** with a clear message if a link is broken: "Sales row 45: account 4010 is not in Chart of Accounts. Upload Chart of Accounts first." |
| History | **Change log** (old → new value per upload) and **undo the last upload**. |
| Changing a definition that has data | **Safe changes only.** Add a column, rename, relax a rule: allowed. Change a type, the key, or make a column required: only if the existing data passes a check first, otherwise the screen names the rows that fail. |
| Volume | Under 1 million rows per company per year. |
| Money | Exact decimals (`numeric`), never floating point. |

## Defining a dataset (simple UI)
- **From a sample file** (main path): drop a CSV / XLSX. The app reads the headers, guesses each type
  (`Amount` → Decimal, `Date` → Date, `Qty` → Whole number) and suggests a key (a column with no blanks
  and no repeats). The sample's rows are not saved.
- **From a database**: a saved PostgreSQL / MySQL connection or a SQLite file. Tick one or more
  tables; each becomes a dataset with the table's own primary key, and links between ticked tables
  are kept as real links (e.g. Sales › Party id → Parties). Types are guessed from up to 1,000 rows.
  Only the structure is created; each dataset remembers its table, so the rows come with a normal upload.
- **Copy from another company**, or start blank.
- One grid, one row per column: `Column name | Type | Key | Required | Unique | Links to | Help text`.
  Below the grid's header: an **Add Row ID** tick box (greyed out while exactly one column is Key).
  The user types a label ("Ledger Name"), and the app makes the database name `ledger_name`.
- Who can define: host hook (default: Django staff users). Everyone else can only upload.
- Download a blank Excel template for any dataset.

## Uploading (phase 2+)
- Sources: CSV / XLSX / JSON. Also read-only SQL: a SQLite `.db` file, or a live PostgreSQL / MySQL server.
- **Column mapping**: file column → dataset column, e.g. `ledg_name` → `Ledger name`. Guessed by name,
  fixed by the user, **remembered** per dataset + source, so next month's file maps itself.
- Preview: "12 new · 3 changed (old → new) · 2 will be deleted", then **Confirm**.

## Settings (host `settings.py`)
```python
FINDATA = {
    "BASE_TEMPLATE": "base.html",  # htmx 2, Alpine 3, DaisyUI 5, django-datatable
    "GET_COMPANY": "myapp.hooks.current_company",  # request -> ("acme", "ACME Ltd") or None
    "LIST_COMPANIES": "myapp.hooks.my_companies",  # optional: request -> [("acme", "ACME Ltd"), ...]
    "CAN_EDIT_DEFINITIONS": None,  # optional: request -> bool (default: staff users)
    "SET_COMPANY": "myapp.hooks.set_company",  # optional: request, "acme" -> bool (links in messages)
    "NOTIFY": "myapp.hooks.notify",  # optional: event -> None, new errors / upload saved / undone (findata/notify.py)
    "APPROVAL_ROUTE": "myapp.hooks.approval_route",  # optional: request -> flow steps or people to pick
    "REQUEST_APPROVAL": "myapp.hooks.request_approval",  # optional: request, dict -> link (findata/approvals.py)
    "TASK_PEOPLE": "myapp.hooks.task_people",  # optional: request -> people who may own report tasks
    "MAKE_TASK": "myapp.hooks.make_task",  # optional: dict -> task id (findata/tasks.py)
    "UPDATE_TASK": "myapp.hooks.update_task",  # optional: id, action, **data -> None / "by_hand"
    "FOLLOW_UP_PEOPLE": "myapp.hooks.sales_people",  # optional: request -> [("12", "Ravi"), ...] (default: active users)
    "FOLLOW_UP_MANAGER": "myapp.hooks.is_sales_head",  # optional: request -> bool (default: staff)
    "WORKSPACE_DIR": BASE_DIR / "data" / "workspaces",  # saved Transform workspaces (one folder per company)
}
# Standalone only (a host with its own login leaves these out):
LOGIN_URL = "findata_auth:login"  # urls.py: path("accounts/", include("findata.auth_urls"))
MIDDLEWARE += ["django.contrib.auth.middleware.LoginRequiredMiddleware"]  # every page needs a login
TRANSFORM_DATA = {
    # ...
    "WORKSPACES": "findata.transform_workspaces",  # optional: saved workspaces with versions
}
```

## Roadmap
1. Foundation + define datasets.
2. Upload masters & transactions.
   - 2a: files, column mapping, checks, preview, confirm, change log, undo.
   - 2b: SQL sources (done).
3. Periodic reports: as-of date uploads, "dates loaded" calendar (done).
4. Browse data, upload history, change log viewer (done).
5. Reporting bridge (skipped: use My Insights → From database; plan kept in `plan-phase-5.md`).
6. Pull rows from another application's JSON API (GET / POST, Fetch again) (done). The earlier "API keys to push data in" idea was dropped.
7. Browser tests (done).
8. New datasets from a database (server or SQLite file), with keys and links (done).
9. Periodic reports: expected-dates schedule (daily / weekly / monthly, every N), set while defining the dataset (done).
10. Transform Data recipes (done). 11. Row picker and odd-values screens (done).
12. Preview shows every row, with colours and filter buttons. Done (`plan-phase-12.md`).
13. On-screen editing: add, change and delete rows; bulk delete; "set a column for all". Saved through the same preview, change log and undo. Done (`plan-phase-13.md`).
14. Optional "Add Row ID" column (done, `plan-phase-14.md`).
15. data-core and transform-data merged into FinData as `findata/core` and `findata/transform`: one package, one test run (done, `plan-phase-15.md`).
16. Transform: a richer "Add a calculated column" box (sign and function chips, fill-in [blanks], IF / SWITCH builders, date + days) and tabs in the "What would you like to do?" picker (done, `plan-phase-16.md`).
17. Errors & flags: rules on a dataset (error = must hold, e.g. cash below 0; flag = may be wrong, e.g. 5 biggest discounts), made with "Pick a check" or "Ask AI", run on demand and after every data change, can use linked datasets' columns (Waive was taken out in Phase 18). Also on Transform tables, kept in the recipe, with Errors / Flags sheets in the download (done, `plan-phase-17.md`).
18. Rules, the full set: all 23 My Insights checks in 5 groups, the My Insights picker and form look, AI set up right on Ask AI (shared with Transform), Notes for AI and a "Send sample rows" tick. Checks can read other data (another dataset, or another table on Transform) and re-run when it changes (done, `plan-phase-18.md`).
19. Transform: "Reconcile two tables" step (key pairs, columns to reconcile, Total per key or Row by row, tolerance, Replace rows, special characters ignored), a summary card per pair and a "Download reconciliation" Excel file (done, `plan-phase-19.md`).
20. Company tabs: [ Datasets ] [ Transform Data ] under each company, one set of Transform tables per company, and a "🏢 Company data" source that reads the company's datasets with no login (tick them, or write one SELECT checked by the rules' SQL guard); recipes read them again by name in the company open then (done, `plan-phase-20.md`).
21. Saved Transform workspaces with versions (done, `plan-phase-21.md`): a company's Transform Data tab lists named workspaces, saved by themselves after every change (one DuckDB file per version under `WORKSPACE_DIR`, details in PostgreSQL, passwords never saved). One editor at a time (frees itself after 30 minutes, or **Done editing**); others read-only. **+ New version** ("April") keeps steps, rules and notes, company data refills itself, files / passwords / keys are asked for; older versions are frozen, **Make current** picks the editable one. **⟳ Update data** reads inputs again with a before → after summary; **↶ Undo last update** keeps one copy. One space per browser tab (also a dataset's "Run recipe"). The demo shows all four sources.
22. Transform tabs for the AI assistant to come (done, `plan-phase-22.md`): **Load & transform** · **Column descriptions** (what each column means, up to 500 characters, kept as you type; a 🏢 table fills empty boxes from the dataset's own help text) · **Relationships** (parent → child, one column each side, inside one table too, up to 50; each shows "parent values repeat" and "child rows have no parent" counts; a 🏢 column that links to another loaded dataset adds its link) · **Errors & flags**. Both are kept in the workspace version and the recipe; downloads unchanged.
23. Report dates (done, `plan-phase-23.md`): on the Dates page tick many dates and **Delete ticked** (confirm page, all or nothing, one History line, one Undo puts them all back); 🏢 Company data's **Dates to bring** for a periodic report (All · Month-ends · Month-ends + latest · Latest only; month-end = last loaded date of the month, a running month left out), kept with the table for ⟳ Update data and recipes; a clashing column name gets " 2" ("As of 2", "Amount 2").
24. Ask AI about a workspace (`plan.md`; done): a **✨ Ask AI** button on each workspace row (read-only people too) opens a chat. The AI sees table / column names, column descriptions, relationships and up to 50 rows of each answer, never the tables; it writes one SELECT (SQL guard, 30 s, one retry), and the answer is text + a table (sort, search, CSV) + "How was this calculated?", or a chart (bar, sideways bar, line, pie, scatter, bars + line; Chart.js ships with the app; up to 500 points) with the rows a click away. One AI setup shared with Transform; the last 10 messages kept in memory.
25. Ask AI suggestions and notes (`plan-phase-25.md`; done): the empty chat suggests questions made from the workspace's own columns, and **📝 Notes for the AI** (saved with the workspace, up to 2,000 characters) are added after the AI's built-in rules.
26. 📊 Dashboards of a workspace, step 1 (`plan-phase-26.md`; done): a dashboard is HTML + named SQL queries (`<script type="text/findata-sql" name="…">`). Each time it is opened (or 🔄 Refresh), the queries run on the current version (the same data and SQL guard as Ask AI, up to 50,000 rows each) and the rows go into the page as `window.FINDATA`, with Chart.js inline. It is shown in a sandboxed frame with no internet. **⬇ Download kit** gives your own AI the schema, up to 500 sample rows per table (FAKE rows for an empty table), the rules and a working example. **Upload** checks every query (nothing is saved if one fails, with "Did you mean"; 10 MB, 50 MB from Phase 27). Replace, rename, delete, and **⬇ Download HTML** (an offline snapshot). Anyone who can open the workspace can use them.
27. Dashboards follow-ups (`plan-phase-27.md`; done): upload limit 50 MB. **🎨 Dashboard style** per workspace (filter pane, theme, tables, numbers, "last updated", company name and logo, other rules) is written into the kit's README so every AI-made dashboard follows it. **Linked queries** for big tables (`mode="linked"`): the page asks `FINDATA.query(name, {year: 2025}, {offset, limit, sort})` for a page at a time, with the filters bound as `$values`. `FINDATA.downloadCsv` gives every matching row (up to 10,00,000). The frame still has no network: it asks through the open page. The kit says to use linked queries for tables of more than 50,000 rows. The offline snapshot keeps the first 100 rows.
28. Workspace fixes (`plan-phase-28.md`; done): each workspace opens with **👁 View** (read-only, takes no edit lock; the name opens it) or **✏️ Edit** (people who may upload); **✏️ Switch to edit** on the View bar, and **Done editing** stays on the page in View. **Errors & flags** are django-datatable tables: All found rows (filter by kind, rule, table; search, CSV), Rules, and one rule's found rows with the row's own columns. A **Table name** box when loading (each file sheet, database table or query, web API, company dataset), e.g. `FILE – Sheet1` → `Sales`; a missing recipe table is suggested. Names can't be changed after loading.
29. Dashboards step 3 (`plan-phase-29.md`; done): **✨ Make with AI** on the Dashboards page and **✨ Fine-tune** on every dashboard: chat on the left, live preview with real data on the right. The AI gets the kit's rules and schema (no rows unless "Send 5 sample rows per table" is ticked), works in the background (Working… / Cancel), sends only changes after the first page, and every page is checked like an upload (one retry). Draft in memory with ↶ Undo (20), 💾 Save / Save as new with a "changed meanwhile" warning, 🔧 Ask AI to fix for preview script errors, starter ideas from the columns, and an optional **Model for dashboards** in ⚙ Settings.
30. Filter company data before loading (`plan-phase-30.md`; done): **＋ Filter rows** under each ticked company dataset (is one of / is not one of / from – to / contains / empty, relative dates), run as a `WHERE` in Postgres so only matching rows are read; the row limit counts filtered rows; filters are kept in the recipe and run again on ⟳ Update data. The "is one of" list shows each value's rows, and "≈ N rows will load" counts as you type.

31. Link with CoinErp (`plan-phase-31.md`; done): FinData runs inside CoinErp with one login; CoinErp companies and roles via hooks; a `NOTIFY` hook sends new errors / upload saved / upload undone as CoinErp messages (bell, email, Telegram). Standalone stays the `demo/` project.
32. Approvals on selected errors / flags (`plan-phase-32.md`; done): tick open findings → Send for approval with a reason → the host's approval flow (hooks `APPROVAL_ROUTE`, `REQUEST_APPROVAL`; result back through `findata.approvals.record_decision`). Approved = out of the counts until the row changes, breaks again, or the rule's check changes. Tabs Open · Waiting · Approved · Cleared.
33. Tasks for periodic reports (`plan.md`; done): a report with a date plan makes one host task per expected as-of date (shown N days before, due N days after), closed by the upload that brings that date, reopened on undo; standalone sends a daily late notice instead.
34. Follow-up columns on periodic reports (`plan-phase-34.md`; done): e.g. Receivables + Remarks, Expected date, Expected amount, Status (pick-list), typed on screen and never touched by uploads. An automatic **Allotted to** column. Each new date's rows take the last date's values, matched on the **Match on** columns (look-alike rows in order; a changed count = blank + "Please re-check"). A person sees and saves (per row, at once, logged old → new) only their own rows on the latest date; managers (hook, default staff) see all and **Allot**: tick rows or all matching, or save the filter as a rule (top to bottom, first match wins; by-hand rows stay with their person). **My follow-ups** lists the reports. Undo warns of values typed since.
35. Login for a standalone site (`plan-phase-35.md`; done): optional FinData login / logout / change-my-password pages (`findata.auth_urls`). A standalone site switches them on with Django's `LoginRequiredMiddleware` + `LOGIN_URL = "findata_auth:login"`: every page needs a login, then goes back to the page asked for. Users are added in Django admin (`/admin/`; tick Staff for managers). The top bar shows the user's name with Change my password · Users (admin, staff only) · Log out. CoinErp keeps its own login and leaves these off.
36. Easier follow-ups (`plan.md`; done): the **Allot** page uses the table's own filters (column filters, the Advanced filter with AND / OR, the Find box); **Save as rule** keeps that filter (the report's own columns only), so a rule takes exactly the rows the screen showed. Old rules are converted once; one with no exact match keeps running, marked "Please re-save". The follow-up page has **Save all** (only changed rows; rows with a mistake stay red) and, like Edit rows, ticks + **Set a column…** (saved at once, logged per row, rows that aren't yours skipped). Whoever uploaded the latest date's list (not an API or server pull) can fill in every row of it, but not allot.

On hold: one recipe → several datasets. Reminders for follow-ups (expected date passed, no remark).

Every phase: plan → questions (grill-me) → user confirms → build → test.
