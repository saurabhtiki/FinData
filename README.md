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
