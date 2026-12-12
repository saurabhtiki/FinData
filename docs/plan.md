# Phase 31 plan: Link FinData with CoinErp (login, companies, permissions, notifications)

**Status: done** (FinData: 14 tests in `tests/test_notify.py`; CoinErp: 20 in `apps/findata_link/tests/`,
run on PostgreSQL with `--ds=config.settings.test_postgres`). Phase 30 plan: `docs/plan-phase-30.md`.

Build notes: the event has no company name (FinData doesn't know it); CoinErp adds it to the title
("Acme Ltd · Sales: 3 new errors"). The link page is `/findata/open/` (not `?company=` on the home page).
CoinErp core got `COMPANY_CODE_CHECKS` (core.masters), `extra_head` / `main_width` / `before_content`
blocks in its base template, and a login-required middleware for `/findata/` and `/transform/`.

## The idea
FinData runs **inside CoinErp** as one more app: same website, same login, same users. CoinErp's
companies are FinData's companies, and CoinErp roles decide who may open it. When new errors appear
or an upload is saved, the right people get a CoinErp message (bell, email, Telegram).

FinData itself never mentions CoinErp. It only calls **hooks** (settings that point at a host
function). Without CoinErp (the `demo/` project), the same FinData works alone.

Example: Ravi logs into CoinErp, opens **FinData** from the menu, picks ACME, and uploads Sales.
3 rows break "Cash below 0". Ravi and Amit (FinData admin of ACME) get one message:
*"ACME · Sales: 3 new errors (Cash below 0: 3)"*, with a **View errors** link.

## Later phases (agreed, not in this one)
- **32** Approvals on selected errors / flags (tick findings → Send for approval with a reason →
  CoinErp approval flow; approved = out of the counts, reopened if the row changes; rejected stays open
  with the remark; many in one request; button hidden without the hook).
- **33** Tasks (e.g. "Upload April sales by 5th"), including "periodic report is late". Optional.

## What we agreed (grill-me)
- **Q1** Three phases: 31 link + notifications, 32 approvals on errors/flags, 33 tasks.
- **Q2** FinData gets general hooks only. CoinErp gets one small linking app, `apps/findata_link/`.
- **Q3** A company picker in FinData's top bar lists only companies where the user's CoinErp role
  gives FinData access. Remembered in the session; with one company it is picked by itself.
- **Q4** Company key = CoinErp code in lower case, other characters → `_` (`ACME` → `acme`,
  `GLX-IN` → `glx_in`). A code is **locked** in CoinErp once that company has FinData data.
- **Q5** FinData is registered in CoinErp's registry. A role with app *FinData* = open + upload;
  FinData *app admin* of the company = define datasets; no role = not in the menu, "no access".
- **Q6** In CoinErp, FinData is switched on **only when the database is PostgreSQL**. CoinErp's own
  SQLite tests stay as they are; the link tests run on Postgres.
- **Q7** Notify on: **new errors** after a data change, **upload saved**, **upload undone**.
  Not flags (too noisy). "Report is late" moves to Phase 33.
- **Q8** CoinErp takes **FinData's colours** (teal buttons, blue, amber, softer corners) for the whole
  app; its dark mode stays, re-tinted to match. FinData pages use CoinErp's page frame (`BASE_TEMPLATE`).
- **Q9** Standalone = the `demo/` project. Default for notifications: send nothing; the demo shows a
  simple email hook. No user / company screens inside FinData.
- **Q15** New errors → the person who made the change + the company's FinData admins.
  Upload saved / undone → FinData admins only.
- **Q16** One message per change (not per row), **new** errors only, counts per rule.
- **Q17** CoinErp's usual channels: bell + email + Telegram, each person's own choice respected.
- **Q18** The link opens FinData on **that company** (picker switched) and that dataset's Errors & flags.
  Lost access → "You no longer have access to ACME in FinData."
- **Q19** Screen edits that bring new errors notify too (never as "upload saved").
- **Q20** Sent after the save, in CoinErp's background queue (django-q2). A failed send never undoes
  the upload; it is logged in CoinErp's notification log.

## How (build notes)

### A. FinData (this repo)
1. **New hook `NOTIFY`** in `findata/conf.py` (default `None` = nothing sent). FinData calls
   `notify(event)` with one plain dict and lets the host pick the people:
   ```python
   {"kind": "errors_found",          # or "upload_saved", "upload_undone"
    "company": "acme", "company_name": "ACME Ltd",
    "dataset": "Sales", "by": "ravi",  # username who made the change
    "title": "ACME · Sales: 3 new errors",
    "message": "Cash below 0: 3",
    "link": "/findata/?company=acme&next=/findata/12/rules/",  # path inside the site
    "counts": {"Cash below 0": 3}}
   ```
   New module `findata/notify.py`: builds the event, calls the hook **after the database transaction
   commits** (`transaction.on_commit`), logs and swallows hook errors (the save must never fail).
2. **Where it is called**:
   - `rules/engine.run_after_change()`: sum `RuleRun.opened` of **error** rules → `errors_found`
     (skipped when 0). Covers uploads, screen edits, undo and date removal.
   - `upload.confirm()` → `upload_saved` (not for mode "Screen edits").
   - `upload.undo()` → `upload_undone`.
3. **Open on a company from a link**: `?company=acme&next=…` on FinData's home switches the company
   through a new optional hook **`SET_COMPANY`** (request, key → bool). Refused → the "no longer have
   access" page. `next` must be a FinData path (no outside redirects).
4. **Demo**: `demo/hooks.py` gets `notify()` that emails the event to `settings.ADMINS`
   (console email backend in development).
5. Docs: `docs/project.md` settings block and roadmap; README "Running inside another app" note.

### B. CoinErp (other repo: `C:\Users\ittik\OneDrive\Documents\AI\CoinErp`)
1. Add `findata` as a dependency (from GitHub, like django-datatable) and to `INSTALLED_APPS`
   **only when the database is PostgreSQL**; `path("findata/", include("findata.urls"))` the same way.
2. New app **`apps/findata_link/`** (the only place that knows both apps):
   - `hooks.py`: `current_company`, `list_companies`, `set_company`, `can_edit_definitions`,
     `can_upload`, `notify`, all using `core.access.services` (roles for app code `findata`).
   - `company_key(company)`: `ACME` → `acme`.
   - `notify(event)`: picks the people (Q15), queues one `core.notifications.services.notify()` per
     person through django-q2, with the link.
   - Registry entry (menu "FinData", app admin permission) in its `AppConfig.ready()`.
   - Code lock (Q4): a check on `Company` save that refuses a code change when schema `co_<key>`
     has FinData datasets, with the message "ACME already has FinData data, so its code can't change."
3. **Top-bar company picker** for FinData pages inside CoinErp's frame.
4. **Theme**: replace `erp-light` in `frontend/source.css` with FinData's colours and corners,
   re-tint `erp-dark`; add the `@source` lines for FinData's templates and `.py` files; rebuild CSS.
   Check the frame loads htmx 2, Alpine 3, DaisyUI 5 and django-datatable's files.
5. CoinErp rules note: FinData's own models don't extend `BaseModel` (it's an outside add-on);
   written in CoinErp's docs as an approved exception. Access goes through the hooks above.

## Tests
- FinData (`tests/test_notify.py`): event built right for each kind; only new **error** counts;
  nothing for 0 new errors or for flags; screen edits don't send `upload_saved`; hook not set = nothing
  called; a hook that raises doesn't break the upload; sent only after commit; `?company=` switch,
  refusal page and unsafe `next` blocked.
- CoinErp (`apps/findata_link/tests/`, run on Postgres): company key rule; companies listed by role;
  no role = no access; app admin = can define; who gets each message; code lock; theme builds.
- Browser test: log in to CoinErp → FinData → pick company → upload with a broken row → bell shows
  the message → link opens Errors & flags on that company.

## Not in this phase
Approvals (32), tasks and late reports (33), flags in messages, notifications for Transform
workspace rules (⟳ Update data on workspace tables: those findings aren't saved or tracked as "new").
