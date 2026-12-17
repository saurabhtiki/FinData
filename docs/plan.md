# Phase 38 plan: Row actions (send ticked rows to another app)

**Status: done** (`tests/test_row_actions.py`). Phase 37 plan: `docs/plan-phase-37.md`.

## Context
A user ticks rows in FinData and sends them to any app in the host (CoinERP), e.g. "Create task" or "Send for approval". New host apps can join the menu later **without changing FinData**.

Example: in `sales`, Ravi ticks INV-101 and INV-117 and picks **Actions ▾ → Create task**. CoinERP's "New task" page opens in a new tab, already filled in ("Follow up Ravi: 2 invoices, ₹7,000"). He picks the owner and saves. Back in FinData, both rows show **📌 Task #45**.

**Before this phase (CoinERP check):** FinData's company key comes from CoinERP's company code (`ACME` → `acme`). CoinERP already refused a code whose key another company uses, and locked the code once the company had datasets. The lock now also counts workspaces, database links, recipes, rules and report tasks (`apps/findata_link/services.py`).

## Agreed decisions
| Topic | Decision |
|---|---|
| Who draws the form | **Hand-off.** FinData saves the selection and opens the host app's own page **in a new tab**. That page shows its own form |
| Where | **Browse** (dataset rows), **Follow-ups** and **rule Findings**. Workspace tables come later |
| Which rows | Ticked rows, or every row matching the filter. **Max 1,000** per action |
| Row identity | The dataset's key columns (plus the as-of date for dated datasets), as edits and history use. Every dataset already has key columns or a Row ID, so all datasets can use actions. A badge is matched by the row's key text, the same text rule findings use ("2026-04-01 \| INV-101") |
| Who sees which action | The host decides through a new hook. FinData shows the menu only to people who can open the dataset |
| Joining the menu | One hook, `ROW_ACTIONS`. A new host app adds one entry |
| What is handed over | A **pick**: company, dataset, user, screen, the rows' keys and **a copy of all column values as seen at click time**. For findings it also holds the finding id and message |
| Columns | **All columns** go. The host page uses what it needs |
| Who may open a pick | Only the person who made it, in the same company. It **expires after 1 day** |
| Badge | The host reports "pick → Task #45 + link". The rows show **📌 Task #45** on all three screens. Ticking rows that already have the same action gives a warning, not a block |
| Remove badge | The host can remove it, e.g. when the task is cancelled. Closing the tab without saving gives no badge |

## Hook (FINDATA settings)
```python
"ROW_ACTIONS": "myapp.hooks.row_actions",
# request, dataset_name -> [
#   {"key": "task", "label": "Create task", "tip": "A follow-up task for these rows",
#    "url": "/tasks/new-from-findata/"},
# ]
# Return only the actions this user may use on this dataset. [] or no hook = no menu.
```

## Functions for the host page (`findata/actions.py`, public like reading.py)
```python
from findata.actions import read_pick, record_result, remove_result, RowActionError

pick = read_pick(request, "8f3a…")
# pick.dataset "sales", pick.action "task", pick.screen "browse" / "follow_ups" / "findings"
# pick.rows -> [{"key": {"invoice_no": "INV-101"}, "values": {"customer": "Ravi", "amount": 5000, ...},
#               "finding": None or {"id": 7, "message": "Big discount: 18%"}}, ...]

record_result(request, "8f3a…", ref="Task #45", link="/tasks/45/")   # rows get the badge
remove_result("Task #45", action="task", company_key="acme")         # badge goes away
```
Errors raise `RowActionError` with a message to show users, e.g. "This selection isn't yours or has expired. Go back to FinData and tick the rows again."

## How it is built
- **Models:**
  - `RowPick`: a random token, company_key, dataset, action key, screen, user, rows JSON, created_at.
  - `RowActionMark`: company_key, dataset, row key JSON, action key, ref, link, pick, created_at, plus an index on (dataset, row key).
- **Menu:** a shared partial `row_actions.html` with an **Actions ▾** dropdown (DaisyUI) next to the tick boxes. It is disabled until rows are ticked, and gives a tooltip per action.
- **Ticking:** Browse gets a tick column (django-datatable `lead_template` and `lead_heading`, as Follow-ups already does). Follow-ups and Findings reuse their existing ticks.
- **Sending:** a POST makes the pick (ticked keys or "all matching" up to 1,000; more gives "More than 1,000 rows match. Narrow the filter."). It saves the rows' current values, then returns the host URL `?pick=<token>`, which the page opens in a new tab. If any ticked row already has a badge for that action, FinData warns and asks "Send anyway?"
- **Badges:** the row templates show 📌 ref links for the rows on the page (one query per page). Findings show them by row key.
- **Clean-up:** expired picks are deleted when a new pick is made. Marks stay until removed.
- **Findings:** only the ticked findings (no "all matching"), as Send for approval works there.
- **Demo:** the demo project gets a "Make a note" action and page. It reads the pick, shows the rows, and on Save calls `record_result`, all end to end.

## Tests (`tests/test_row_actions.py`)
- Menu: shown only with the hook, only the actions the hook returns, only on datasets with keys.
- Pick: from ticked rows, all-matching rows, the 1,000-row limit, and copies of values at click time.
- Findings carry their id and message.
- read_pick: other user, other company and expired picks are refused with clear errors.
- Badges: record, show on all three screens, warn on repeat, remove.
- The demo action works end to end.

## Docs
- README: a "Row actions" section with the hook and the three functions, plus an example.
- CLAUDE.md: Current phase line.

## Out of scope
- The real **Create task** and **Send for approval** actions in CoinERP (separate CoinERP work after this).
- Actions on workspace tables.
- Writing rows from another app (a later phase).
