# Phase 39 plan: who may see each dataset and workspace

**Status: package part done** (`findata/access.py`, `tests/test_item_access.py`). Phase 38 plan: `docs/plan-phase-38.md`.
The host side (grants, the People page) is built in CoinERP (`apps/findata_link`). The agreed plan, shared with CoinERP:



## Goal
Today anyone whose role opens FinData in a company sees **every** dataset and workspace there.
After this phase each dataset and each workspace has its own list of people: **Edit**, **View** or
nothing (= **No access**).

Example (Acme): Amit is a FinData admin → Edit on everything. Ravi: Edit on *Sales*, View on *Debtors*,
nothing on *Salaries* → *Salaries* is gone from his lists, search, rules, follow-ups and tasks.
Ravi has View on workspace *Payroll check*, which pulls in *Salaries* → he sees that workspace in full
(its tables, dashboards and Ask AI): **the workspace grant wins**.

## Decisions (your answers)
| # | Topic | Decision |
|---|---|---|
| 1 | Default | **Closed.** No grant = no access. |
| 2 | Granted to | **People** (not roles). |
| 3 | FinData admins | Always **Edit** on everything in their company; no grant needed. Superuser too. |
| 4 | Data that flows between items | **Workspace grant wins**: what is inside a workspace shows to its people, even if it came from a dataset they can't see. |
| 5 | Messages, tasks, follow-ups | Only to people who can see that dataset. |
| 6 | Day one | **Start empty.** When this goes live, non-admins see nothing until an admin grants access (no seeding command). Tell users before go-live. |
| 7 | Who sets access | **Dataset:** FinData admins. **Workspace:** its creator or an admin (if the creator loses FinData, admins still manage it). |
| 8 | Follow-ups | **View** is enough to work your own follow-ups. |
| 9 | No access | The item **vanishes** (no greyed name, no "ask for access"). |
| 10 | Grants table | New `ItemGrant` in `core/access` (OK given). |
| 11 | Approvers | The copy in Coin (reason, rows, CSV) is enough; "Open in FinData" is hidden if they can't View the dataset; no automatic grant. |
| 12 | Row actions (Phase 38) | **View** is enough (keep it simple). |
| 14 | Send errors / flags for approval | **View** is enough (changed after build). |
| 13 | Other apps reading FinData (Phase 37) | With a person: only what they may View. Background job (no person): everything. |

## What each level means
| | No access | View | Edit |
|---|---|---|---|
| **Dataset** | Not in any list; its links show "not found" | See rows, uploads, rules and their findings; download CSV; work own follow-ups; row actions; send errors / flags for approval | View + upload, undo upload, edit rows, run rules |
| **Workspace** | Not in any list; links show "not found" | Open it, its tables, dashboards and Ask AI (ask questions) | View + take the edit lock, change steps, update, add / change dashboards, AI notes, rename |

Stays **admin only** (as today): create / change / delete a dataset's definition (columns, rules,
recipe, database links), delete a workspace, and set who has access to a **dataset**.
A workspace's access is set by its creator or an admin (decision 7).

Other rules:
- A role that opens FinData **read-only** caps a person at View, even with an Edit grant.
- The person who **creates a workspace** gets Edit on it automatically.
- When adding a dataset to a workspace, only datasets the person can **View** are offered.
  Updating a workspace re-reads its existing inputs even if the person can't see them (rule 4).
- A rule that reads another dataset: its findings follow the grant of the rule's **own** dataset.
- Background jobs (daily tasks job, scheduled rules) run as the system, so grants don't stop them.
- Losing FinData in a company (role removed) still removes everything, whatever the grants say.

## Where the work is
### A. FinData package (local: `Documents/AI/django/Apps/FinData`, GitHub saurabhtiki/FinData) — generic, knows nothing about Coin
1. New hook `FINDATA["ITEM_ACCESS"]`: `(request, kind) -> {item_id: "edit" | "view"}` for `kind` =
   `"dataset"` or `"workspace"`; missing id = no access. Asked once per request (cached).
   Hook not set → everything is Edit, as today (other hosts see no change).
2. One helper (`findata/access.py`): `visible(request, kind, queryset)`, `level(request, kind, obj)`,
   `need(request, kind, obj, "view" | "edit")` → 404 if no access, 403 if View only.
   Every one of the ~43 dataset and workspace look-ups (18 + 5 files) goes through it:
   browse, upload, edit rows, rules, follow-ups, recipes, Transform company picker, API / DB sources,
   workspaces, dashboards, Ask AI, row actions (Phase 38) and `findata/reading.py` (Phase 37:
   with a request, other apps see only what that person may View; with no request = system, all).
3. New hook `FINDATA["ACCESS_URL"]`: `(request, kind, item_id) -> url | None`; a **People** button
   on the dataset page (admins) and the workspace page (creator + admins) links to it.
4. New event `FINDATA["NOTIFY"]` kind `"workspace_created"` (who, which) so the host can give the
   creator Edit; and `"item_deleted"` so the host can drop its grants.
5. `TASK_PEOPLE` and `FOLLOW_UP_PEOPLE` also get the dataset (`dataset_id=`), so the host can offer
   only people who can see it. Old one-argument hooks still work.
6. Package tests for the helper with a fake hook (no access / view / edit, list filtering, 404 / 403).

### B. Coin — shared access layer (`core/access`)
7. New model **`ItemGrant`** (extends `BaseModel`: company, who made it, history):
   `app_code` ("findata"), `item_kind` ("dataset" / "workspace"), `item_id` (text), `user`,
   `level` ("view" / "edit"). One row per person per item (unique). **New table → needs your OK.**
8. Services: `item_levels(user, company, app_code, item_kind)` → `{item_id: level}` (applies admin =
   Edit, read-only role cap, no-role = nothing); `set_item_level(...)`; `people_with_item(...)`.
   No permission check is written inside `findata_link`.

### C. Coin — `apps/findata_link`
9. Hooks: `item_access`, `access_url`; `notify` handles `workspace_created` / `item_deleted`;
   `task_people`, `follow_up_people` and `people_to_tell` filter by the dataset's grants.
10. Screen **"Who can see Sales"** (`/findata-link/access/<kind>/<id>/`), admins (+ the workspace's creator):
    a django-datatable of the company's FinData users with **No access / View / Edit** per row
    (admins shown as "Edit · admin", fixed; read-only people capped at View). Saves by HTMX per row;
    tooltips explain each level. Back link to the FinData page.
11. Approvals: hide "Open in FinData" for an approver who can't View the dataset (decision 11).

## Order of work
1. Package: helper + `ITEM_ACCESS` + guard every look-up + tests (push to FinData repo, update lock).
2. Coin: `ItemGrant` model + migration + services + tests.
3. Coin: hooks + messages / tasks / follow-up filtering + tests.
4. Coin: People screen + `ACCESS_URL` button.
5. Before go-live: tell FinData users that admins must grant access (decision 6).

## Tests (Coin: `uv run pytest apps/findata_link core/access --ds=config.settings.test_postgres`)
- Ravi with no grant: *Salaries* not in lists; its page / CSV / rules / follow-ups → 404.
- View grant: page opens; upload / edit / undo / run rule → refused.
- Edit grant with a read-only role → acts as View.
- Admin and superuser see and edit everything without grants.
- Workspace View pulling *Salaries*: Ravi sees its tables, dashboards, Ask AI; can't take the lock.
- Workspace creator gets Edit; deleting an item removes its grants.
- Error message for *Salaries* goes only to admins + the changer if they still can see it.
- Task owner and follow-up pickers list only people with access to that dataset.
- People screen: admins open it for any item; a workspace's creator for that workspace; others get 403.
- Row actions and own follow-ups work with View.
- `reading.py` with Priya's request can't read *Sales* without a grant; with no request it can.
- Approver without View: request page in Coin shows rows + CSV, no "Open in FinData" link.
