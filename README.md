# FinData

Reusable Django add-on: define a per-company financial database (masters, transactions, periodic reports) and keep it in PostgreSQL. Scope: `docs/project.md`.

## Add it to a project
```python
INSTALLED_APPS += ["django.contrib.messages", "django_datatable", "findata"]
FINDATA = {
    "BASE_TEMPLATE": "base.html",                  # htmx 2, Alpine 3, DaisyUI 5, django-datatable
    "GET_COMPANY": "myapp.hooks.current_company",  # request -> ("acme", "ACME Ltd") or None
    "LIST_COMPANIES": "myapp.hooks.my_companies",  # optional, for "Copy from another company"
    "CAN_EDIT_DEFINITIONS": None,                  # optional; default = staff users
    "CAN_UPLOAD": None,                            # optional; default = everyone on the company
    "SET_COMPANY": None,                           # optional: request, "acme" -> bool (message links switch company)
    "NOTIFY": None,                                # optional: event dict -> None (new errors, upload saved / undone)
    "APPROVAL_ROUTE": None,                        # optional: request -> {"flow": [...]} or {"people": [...]}
    "REQUEST_APPROVAL": None,                      # optional: request, dict -> link (approvals on errors / flags)
    "TASK_PEOPLE": None,                           # optional: request -> [("12", "Ravi"), ...] (task owners)
    "MAKE_TASK": None,                             # optional: dict -> task id (a task per expected date)
    "UPDATE_TASK": None,                           # optional: id, action, **data -> None / "by_hand"
    "UPLOAD_DIR": None,                            # optional; files wait here until confirm (default: temp folder)
    # Database servers as a source (SQLite files always work). Off by default.
    "ALLOW_DB_CONNECT": False,                     # True = staff may save PostgreSQL / MySQL servers
    "DB_ALLOWED_HOSTS": [],                        # e.g. ["192.168.1.20"]; [] = any server
    "SQL_MAX_ROWS": 500_000, "SQL_QUERY_SECONDS": 60, "SQL_CONNECT_SECONDS": 10,
    "ALLOW_API_FETCH": True,                       # the API tab: fetch JSON rows (GET / POST)
    "API_BLOCK_INTERNAL": False,                   # True = refuse localhost / 10.x / 192.168.x …
    "API_ALLOWED_HOSTS": [],                       # e.g. ["erp.local"]: allowed even when blocked
    "API_TIMEOUT_SECONDS": 30,                     # reply size limit = DATA_CORE MAX_FILE_MB
}
# urls.py
path("findata/", include("findata.urls")),
```
Reading from MySQL needs `uv add "findata[mysql]"`. Passwords for database servers are never saved: they are typed for each read.

**Recipes (clean uploads with Transform).** A dataset can have a recipe: its inputs
(files, a saved database, an API), cleaned by Transform's steps into one table that is
loaded. Transform is part of FinData (`findata.transform`, nothing extra to install). Set it up with:
```python
TRANSFORM_DATA = {
    "BASE_TEMPLATE": "base.html",
    "SOURCES": ("file",),                          # inputs are set up on FinData's Recipe inputs page
    "RETURN_HOOK": "findata.recipe_views.take_output",
}
path("transform/", include("findata.transform.urls")),
```
File limits (size, rows, memory) are set with a `DATA_CORE = {...}` block (`findata/core/conf.py`).
Your Tailwind build must scan the `findata` folder (templates and `.py` files, `findata/transform` included).
While the Transform page is open it keeps the tables in the server's memory, so the server
must run as **one process** (threads are fine). Monthly runs of a built recipe don't need it.

The database must be PostgreSQL (16+). Each company's tables live in schema `co_<company key>`.

## Reading FinData from another app
Another app in the host project reads datasets and saved workspaces through `findata.reading`,
the only part of FinData it should import. It is **read-only**: adding or changing rows from
another app is not supported yet.
```python
from datetime import date
from findata.reading import (
    FinDataReadError, dataset_frame, dataset_rows, list_datasets,
    list_workspaces, workspace_table, workspace_tables,
)

dataset_rows(request, "sales").filter(customer="Ravi")        # Django queryset (runs in PostgreSQL)
dataset_frame(request, "stock", as_of=date(2026, 3, 31))      # pandas table, one date
dataset_frame(request, "sales", labels=True)                  # headings "Invoice No." not "invoice_no"
dataset_frame(None, "sales", company_key="acme")              # a background job (no user)
list_datasets(request)                                        # ["customers", "sales", "stock"]

workspace_table(request, "Bank recon", "Recon result")        # one table after the steps ran
workspace_tables(request, "Bank recon", version="March")      # {"Bank": ..., "Recon result": ...}
list_workspaces(request)                                      # ["Bank recon", ...]
```
- **Company:** taken from the request (`GET_COMPANY`). With no request, pass `company_key`; your own code must make sure that call is allowed.
- **Rows and columns:** every row and every column, system ones too (`_batch_id`, `_updated_at`, follow-up owner). Follow-up rows are not filtered per person.
- **Dated datasets:** the latest date unless `as_of` gives a date, or `"all"`.
- **Workspaces:** the current version unless `version` names one; only saved work. The tables are built from the saved inputs and steps once, kept in memory until the version is saved again, and handed out as copies.
- **Field names in `dataset_rows`:** the column names, except a name Django can't use as a field (e.g. `id`, or one with `__` or ending in `_`): that column is `col<column id>` there. `dataset_frame` always uses the real names; with `labels=True`, two columns with the same label get their name added, e.g. "Amount (amount_inr)".
- **Memory:** `dataset_frame` and workspace tables load rows into the server's memory; when FinData's memory budget is full they raise "The server is busy…". Use `dataset_rows` with filters for big tables.
- **Errors:** every problem with the request or the data raises `FinDataReadError` with a message you can show as it is, e.g. "Dataset 'sales' not found for company ACME Ltd" or "Workspace 'Bank recon' has no saved version yet".

## Row actions: send ticked rows to another app

On **Browse**, **Follow-ups** and a rule's **Findings**, people tick rows and pick **Actions ▾**, e.g. "Create task". FinData saves the rows (a *pick*) and opens your app's page **in the same tab** with `?pick=<code>`. Your page shows its own form, tells FinData what it made, and should send people back to `pick.source_url`; the rows then show a badge such as **📌 Task #45**.

1. List your actions with a hook (`FINDATA["ROW_ACTIONS"] = "myapp.hooks.row_actions"`):
```python
def row_actions(request, dataset, screen):  # dataset = table name, e.g. "sales";
    # screen = "browse" / "follow_ups" / "findings": leave an action off a screen if you like
    return [{"key": "task", "label": "Create task", "url": "/tasks/new-from-findata/",
             "tip": "A follow-up task for these rows"}]   # only what this user may use
```
2. On your page:
```python
from findata.actions import RowActionError, read_pick, record_result, remove_result

pick = read_pick(request, request.GET["pick"])
# pick.dataset "sales", pick.action "task", pick.screen "browse" / "follow_ups" / "findings"
# pick.columns [["invoice_no", "Invoice no"], ...]
# pick.rows [{"key": {"invoice_no": "INV-101"}, "label": "INV-101",
#             "values": {"customer": "Ravi", "amount": "5000.00", ...},
#             "finding": None or {"id", "rule", "message", "details", "amount"}}, ...]
record_result(request, pick.token, ref="Task #45", link="/tasks/45/")   # rows get 📌 Task #45
record_result(request, pick.token, ref="Task #46", labels=["INV-117"])  # only these rows
remove_result("Task #45", action="task", company_key="acme")            # e.g. task cancelled
```
- **Who:** a pick can be read only by the person who made it, in the same company, for **one day**. Otherwise `RowActionError`: "This selection isn't yours or has expired…".
- **Rows:** the ticked rows, or every row matching the filter, at most **1,000**. `values` are a copy taken at the click (dates and exact numbers as text). On Findings the values are the rule's copy of the row, plus what is wrong.
- **Badges:** shown on all three screens. Ticking rows that already have the same action's badge asks "Send anyway?" first. `link` must be a path (`/tasks/45/`) or a web address.
- The demo has one action, **Make a note** (`demo/hooks.py`, `demo/views.py`).
- **Workspaces:** a second hook, `FINDATA["WORKSPACE_ROW_ACTIONS"]`, `(request, workspace, screen)` with a `Workspace` and `"ws_table"` (its table) or `"ws_findings"` (its Errors & flags), puts tick boxes and **Actions ▾** on a saved workspace's current version. Only the rows on screen (the first 2,000) can be sent. Its pick is a **copy only**: `pick.source` is `"workspace"`, with `workspace_id`, `workspace_name`, `version_name` and `table`; each row's `label` is its row number ("37"), and an Errors & flags row's `finding` adds `kind` and `table`. Workspace rows change on every re-run, so they get no badges (`record_result` refuses). If the workspace was saved or re-run after the page loaded, the send is refused: "The workspace changed… tick the rows again." Every pick also has `source_url`, where its rows live in FinData.
- **Whole dataset / workspace (Phase 44):** `FINDATA["ITEM_ACTIONS"]`, `(request, kind, item)` with `kind` = `"dataset"` or `"workspace"` and the model, returns buttons `[{"key", "label", "url", "tip", "count"}]` with nothing ticked. FinData draws them in the header of every dataset tab and in the open workspace's bar; each opens the host's `url` in the same tab as it is; the host page should bring people back when done. `count` (optional, a whole number) shows as a small badge, e.g. **Tasks & approvals 3**. Links are checked like row actions; a failing hook shows no buttons. Example: `[{"key": "task", "label": "Create task", "url": "/tasks/new/?dataset=12"}]`.

## Run the demo
1. Create a PostgreSQL user that can create databases, and a database (see `.env.example`).
2. Copy `.env.example` to `.env.development` and fill in the password.
3. Run:
```
uv sync
uv run python manage.py migrate
uv run python manage.py runserver 8030
```
Open http://localhost:8030/findata/ and pick a company at the top.

## Tests
```
uv run pytest
```
Django creates a throw-away `test_<DB_NAME>` database, so the DB user needs CREATEDB.

## CSS
After changing classes: `.\tools\build_css.ps1`.

**Messages (Phase 31).** With `NOTIFY` set, FinData hands the host one event after new errors, a saved upload
or an undo (fields in `findata/notify.py`), after the save commits; the host picks who hears about it.
Its `link` (`/findata/open/?company=acme&next=…`) switches company through `SET_COMPANY`.
Example host: CoinErp's `apps/findata_link` (bell, email, Telegram); the demo emails `ADMINS`.

**Approvals (Phase 32).** With `REQUEST_APPROVAL` set, a rule's Open tab gets tick boxes and **Send for
approval**: a reason, then the host's flow (or people picked from `APPROVAL_ROUTE`). The host calls
`findata.approvals.record_decision(...)` when the request ends. Approved findings leave the counts until
their row changes, the row breaks again, or the rule's check changes. See `findata/approvals.py`.

**Tasks for periodic reports (Phase 33).** On a report's Dates page an admin switches **Tasks** on (owner,
show before, due after). With `MAKE_TASK` / `UPDATE_TASK` set, the host gets one task per expected as-of
date, closed by the upload that brings that date and opened again if it is undone. Without them, Tasks
means a daily late notice through `NOTIFY`. Run `manage.py findata_daily` every morning (CoinErp
schedules it). See `findata/tasks.py`.
