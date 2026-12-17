# Phase 37 plan: Reading FinData from another app (read-only)

**Status: done** (`tests/test_reading.py`). Phase 36 plan: `docs/plan-phase-36.md`.

## Context
CoinERP (the host) wants a new app that reads FinData data:
1. **Dataset tables** in Postgres, e.g. `sales`.
2. **Workspace tables** after the steps have run, e.g. "Recon result" in the "Bank recon" workspace.

Read-only. Today there is no official way to do this: `browse.rows()` is internal, and a workspace needs three internal pieces glued together. So FinData gets one small public file, `findata/reading.py`. CoinERP imports only from it, and FinData keeps it working when its own insides change.

Writing (add or update rows from another app) is a later phase. It will go through FinData's checks, history, undo and approvals, never straight SQL.

## Agreed decisions
| Topic | Decision |
|---|---|
| How | Python functions in `findata/reading.py`. CoinERP calls them directly (same database and disk). No web API |
| Which company | From the request, through the host's `GET_COMPANY` hook. A background job with no user passes `company_key="acme"` and `request=None`. CoinERP is responsible for that call being allowed |
| Who may read | Anyone the company hook allows. Which users can open CoinERP's pages is CoinERP's job |
| Follow-up rows | **No** per-person filtering. Every reader sees all rows |
| Dataset read | `dataset_rows(...)` returns a Django queryset (filter in Postgres). `dataset_frame(...)` returns a pandas table |
| Dated datasets (snapshots) | The latest date by default. `as_of=date(2026, 3, 31)` gets one date, `as_of="all"` gets every date |
| Internal columns | **Not hidden**: `_batch_id`, `_updated_at` and the follow-up columns come back as well |
| pandas headings | Column names (`invoice_no`) by default. `labels=True` gives display labels ("Invoice No.") |
| Workspace version | The current version by default. `version="March"` picks one by name. Only saved work is read, never unsaved edits in Transform |
| Workspace tables | Any table by name, input or made by the steps, the same list as Transform |
| Speed | Workspace tables are built once and kept in memory until the workspace is saved again (same as Ask AI) |
| Memory full | A clear error: "The server is busy (its memory is full). Please try again in a few minutes." |
| Lists | `list_datasets` and `list_workspaces` for pick-lists |
| Errors | One error type, `FinDataReadError`, with a message ready to show users. Logged before raising |

## The functions (`findata/reading.py`)
```python
from findata.reading import (
    dataset_rows, dataset_frame, list_datasets,
    workspace_table, workspace_tables, list_workspaces, FinDataReadError,
)

dataset_rows(request, "sales").filter(customer="Ravi")        # queryset
dataset_frame(request, "stock", as_of=date(2026, 3, 31))      # pandas, one date
dataset_frame(None, "sales", company_key="acme", labels=True) # background job
list_datasets(request)                       # ["customers", "sales", "stock"]

workspace_table(request, "Bank recon", "Recon result")        # one pandas table
workspace_tables(request, "Bank recon", version="March")      # {"Bank": ..., "Recon result": ...}
list_workspaces(request)                     # ["Bank recon", ...]
```
Example errors:
- "Dataset 'sales' not found for company ACME"
- "Workspace 'Bank recon' has no saved version yet"
- "Workspace 'Bank recon' has no table 'Recon'. Tables: Bank, Ledger, Recon result"
- "Step 3 'Match' failed: column 'amount' is missing"

## How it is built
- **Company:** `_company(request, company_key)`. With a request it uses `company.current_company(request)` and refuses if no company is set. With `company_key` and no request it trusts the caller.
- **Datasets:** reuse `browse.row_model(dataset)` and `browse.rows(dataset)`. A missing table becomes a `FinDataReadError` instead of an empty result. Snapshots are filtered on `as_of` (latest by default). `dataset_frame` builds the pandas table from `.values()`, with columns in the definition's order and Decimal/date types kept.
- **Workspaces:** the same steps as `ask.chat_store`:
  1. `version_file(version)`
  2. `load_tables`
  3. `restore` into a store from `registry` (after `check_capacity()`)
  4. read `store.result`

  A small module-level cache maps `(version.pk, version.saved_at)` to the store id. A new save changes the stamp, so the tables are built again. A store swept for being idle is rebuilt too. A lock stops two requests building the same version at once. Copies of the frames are handed out so callers can't change the cached ones.
- Failed steps (`RecipeFailed` and similar), `WorkspaceGone`, a locked DuckDB file and `ServerBusy` all become `FinDataReadError` with a clear message.
- **Nothing writes:** no saves, no locks taken on the workspace and no change to `changed_at`.

## Tests (`tests/test_reading.py`)
- Dataset read: queryset and frame; filters work; internal columns present; `labels=True` headings.
- Snapshot: latest date by default, one chosen date, `"all"`.
- Company: from the request; `company_key` for a background job; a dataset of another company is not found; no company → error.
- Workspace: current version; named version; input and step-made tables; unknown table or version → error listing what exists; no saved version → error.
- Cache: a second read doesn't rebuild; after a save, the next read rebuilds.
- Memory full → `FinDataReadError` "busy" message.
- Lists return names sorted.

## Docs
README section "Reading FinData from another app", with the examples above and a note that writing is not supported yet.

## Not in this phase
- Writing rows from another app (a later phase).
- The CoinERP app itself (built in CoinERP after this phase).
