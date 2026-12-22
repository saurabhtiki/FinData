"""FinData settings. A host overrides any of them with one block in settings.py:

FINDATA = {
    "BASE_TEMPLATE": "base.html",
    "GET_COMPANY": "myapp.hooks.current_company",    # request -> ("acme", "ACME Ltd") or None
    "LIST_COMPANIES": "myapp.hooks.my_companies",    # request -> [("acme", "ACME Ltd"), ...]
    "CAN_EDIT_DEFINITIONS": "myapp.hooks.can_edit",  # request -> bool
    "CAN_UPLOAD": "myapp.hooks.can_upload",          # request -> bool
    "CAN_CREATE_DATASETS": "myapp.hooks.can_create",  # request -> bool
    "CAN_EDIT_DATASET": "myapp.hooks.can_edit_one",  # request, Dataset -> bool
    "CAN_CREATE_CONNECTIONS": "myapp.hooks.can_add_server",  # request -> bool
    "CAN_EDIT_CONNECTION": "myapp.hooks.can_edit_server",  # request, DbConnection -> bool
    "AI_SETTINGS": "myapp.hooks.my_ai",              # request, choice="12" -> {"provider", "model", "api_key", "choice"} / None
    "AI_CHOICES": "myapp.hooks.my_models",           # request -> [{"id", "label", "provider", "default"}, ...]
    "SET_COMPANY": "myapp.hooks.set_company",        # request, "acme" -> bool (switched?)
    "NOTIFY": "myapp.hooks.notify",                  # event dict -> None (see findata/notify.py)
    "APPROVAL_ROUTE": "myapp.hooks.approval_route",  # request -> {"flow": [...]} / {"people": [...]}
    "REQUEST_APPROVAL": "myapp.hooks.request_approval",  # request, dict -> link (findata/approvals.py)
    "TASK_PEOPLE": "myapp.hooks.task_people",        # request -> [("12", "Ravi"), ...]
    "MAKE_TASK": "myapp.hooks.make_task",            # dict -> task id (findata/tasks.py)
    "UPDATE_TASK": "myapp.hooks.update_task",        # task id, action, **data -> None / "by_hand"
    "FOLLOW_UP_PEOPLE": "myapp.hooks.sales_people",  # request -> [("12", "Ravi"), ...]
    "FOLLOW_UP_MANAGER": "myapp.hooks.is_sales_head",  # request -> bool
    "ROW_ACTIONS": "myapp.hooks.row_actions",        # request, "sales", screen -> [{key, label, url}] (findata/actions.py)
    "WORKSPACE_ROW_ACTIONS": "myapp.hooks.ws_row_actions",  # request, Workspace, screen -> the same (a copy only)
    "ITEM_ACTIONS": "myapp.hooks.item_actions",      # request, "dataset", Dataset -> [{key, label, url, tip, count}]
    "ITEM_ACCESS": "myapp.hooks.item_access",        # request, "dataset" -> {12: "edit", 15: "view"} / None
    "ACCESS_URL": "myapp.hooks.access_url",          # request, "dataset", 12 -> "/who-can-see/…" / None
    "ACTION_ICONS": {"task": "📋"},                  # row action key -> badge icon (default 📌)
    "ALLOW_DB_CONNECT": True,
    "DB_ALLOWED_HOSTS": ["192.168.1.20"],
}
"""

from django.conf import settings

DEFAULTS = {
    # Template the pages extend. It must have `title`, `extra_head` and `content` blocks and
    # load htmx 2, Alpine 3, DaisyUI 5 and django-datatable's CSS / JS.
    "BASE_TEMPLATE": "findata/base.html",
    # Required: which company the user is working on. The host owns companies and users.
    "GET_COMPANY": None,
    # Optional: companies the user may copy definitions from. None hides "Copy".
    "LIST_COMPANIES": None,
    # Optional: who may create / change / delete definitions. None = Django staff users.
    "CAN_EDIT_DEFINITIONS": None,
    # Optional (Phase 43): finer rules than CAN_EDIT_DEFINITIONS. Each falls back to it when unset.
    # Who may create a dataset; who may change one dataset's setup (columns, rules, report tasks,
    # delete); who may add a database connection; who may change / delete one connection.
    "CAN_CREATE_DATASETS": None,
    "CAN_EDIT_DATASET": None,
    "CAN_CREATE_CONNECTIONS": None,
    "CAN_EDIT_CONNECTION": None,
    # Optional (Phase 43): the person's saved AI setup, used when none was set up in this browser
    # session: request -> {"provider": "claude", "model": "…", "api_key": "…"} or None.
    "AI_SETTINGS": None,
    # Optional (Phase 45): the person's saved models, names only, never keys:
    # request -> [{"id": "12", "label": "Claude · claude-opus-5-5", "provider": "claude", "default": True}].
    # With 2 or more, the AI bar shows a drop-down; the pick (kept until log out) goes back to
    # AI_SETTINGS as choice="12". None = no drop-down.
    "AI_CHOICES": None,
    # Optional: who may upload and undo. None = everyone who can work on the company.
    "CAN_UPLOAD": None,
    # Optional: switch the user to another company, e.g. from a message's link
    # (/findata/open/?company=acme&next=...). Returns False if the user may not work on it.
    # None = the link only opens FinData if that company is already the current one.
    "SET_COMPANY": None,
    # Optional: told after new errors, a saved upload or an undo, to send messages.
    # None = nothing is sent. The event is described in findata/notify.py.
    "NOTIFY": None,
    # Optional: approvals on ticked errors / flags (findata/approvals.py). Without
    # REQUEST_APPROVAL there are no tick boxes and no "Send for approval" button.
    "APPROVAL_ROUTE": None,
    "REQUEST_APPROVAL": None,
    # Optional: a host task per expected date of a periodic report (findata/tasks.py). Without
    # MAKE_TASK / UPDATE_TASK, "Tasks" on a report means a daily late notice through NOTIFY.
    "TASK_PEOPLE": None,
    "MAKE_TASK": None,
    "UPDATE_TASK": None,
    # Optional: follow-up columns on periodic reports (findata/follow_ups.py). Who rows can be
    # allotted to ([(user id, name)]; None = the active Django users) and who manages them
    # (sees every row, allots, keeps the rules; None = staff users).
    "FOLLOW_UP_PEOPLE": None,
    "FOLLOW_UP_MANAGER": None,
    # Optional: send ticked rows to the host's apps (findata/actions.py). request, table name,
    # screen ("browse" / "follow_ups" / "findings") ->
    # [{"key": "task", "label": "Create task", "url": "/tasks/new-from-findata/", "tip": "…"}].
    # None = no Actions menu.
    "ROW_ACTIONS": None,
    # Optional, the same for a workspace's current version (Phase 41): request, Workspace,
    # screen ("ws_table" / "ws_findings") -> the same list. Its picks are a copy only (no badges).
    "WORKSPACE_ROW_ACTIONS": None,
    # Optional (Phase 44): buttons for a whole dataset or workspace, nothing ticked, e.g. "Create task"
    # or "Tasks & approvals" with a count. request, "dataset" | "workspace", the item ->
    # [{"key", "label", "url", "tip", "count"}] (count optional). None = no buttons.
    "ITEM_ACTIONS": None,
    # Optional: who may see / change each dataset and workspace (findata/access.py, Phase 39).
    # request, "dataset" | "workspace" -> {id: "view" | "edit"} (a missing id = no access), or
    # None for every item, Edit. None (no hook) = everyone in the company sees every item.
    "ITEM_ACCESS": None,
    # Optional: the host's "who can see this" page: request, kind, id -> url, or None to hide the
    # 👥 People button for this person.
    "ACCESS_URL": None,
    # Optional: the icon of each row action's badges, e.g. {"task": "📋"}. Missing = 📌.
    "ACTION_ICONS": {},
    # Folder for uploaded files between "upload" and "confirm". None = the system temp folder.
    "UPLOAD_DIR": None,
    # Folder for saved Transform workspaces (one DuckDB file per version). None = workspaces off.
    "WORKSPACE_DIR": None,
    # Live database servers (PostgreSQL / MySQL) as a source. Off until the admin turns it on;
    # SQLite files can always be uploaded. MySQL needs: uv add "findata[mysql]".
    "ALLOW_DB_CONNECT": False,
    # Only these servers may be read, e.g. ["192.168.1.20", "erp.local"]. [] = any server.
    "DB_ALLOWED_HOSTS": [],
    "SQL_MAX_ROWS": 500_000,  # one pull reads at most this many rows
    "SQL_QUERY_SECONDS": 60,  # a query running longer is stopped
    "SQL_CONNECT_SECONDS": 10,  # wait this long for the server to answer
    # Fetching rows from another application's JSON API (GET / POST). The reply's size limit
    # is findata.core's MAX_FILE_MB, like a file.
    "ALLOW_API_FETCH": True,
    # True: refuse addresses inside the network or on this server (localhost, 10.x,
    # 192.168.x …) unless their host is in API_ALLOWED_HOSTS, e.g. ["erp.local"].
    "API_BLOCK_INTERNAL": False,
    "API_ALLOWED_HOSTS": [],
    "API_TIMEOUT_SECONDS": 30,
    # Errors & Flags: one rule's SQL is stopped after this long; a dataset with more rows than
    # RULE_MAX_ROWS can't be checked; one run keeps at most RULE_MAX_FINDINGS broken rows.
    "RULE_RUN_SECONDS": 30,
    "RULE_MAX_ROWS": 500_000,
    "RULE_MAX_FINDINGS": 20_000,
}


def get(name: str):
    """One setting, from the host's FINDATA block or the default."""
    return getattr(settings, "FINDATA", {}).get(name, DEFAULTS[name])
