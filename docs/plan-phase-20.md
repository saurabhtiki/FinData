# Phase 20 plan: Company tabs + "Company data" in Transform

**Status: done. Steps 1–3 built (tabs, one Transform space per company, recipe run in its own space; "🏢 Company data" tick list and own SELECT, recipe `type: company` and its replay; e2e journey; docs).** Phase 19 plan: `docs/plan-phase-19.md`.
Phase 21 (saved workspaces with versions, one DuckDB file each) is agreed as an idea only; it gets its own plan.

## Context
The company page shows only Datasets. Transform Data lives on a separate page (`/transform/`), does not
know the company, and can't read the company's own tables without typing database details.
This phase puts both under the company and lets Transform read the company's datasets with no login.
Transform still keeps its tables in memory for the session (saved workspaces come in Phase 21).

## Decisions agreed with the user
1. **Tabs under the company**, on the Datasets page and the Transform page:
   `ACME Ltd · schema co_acme` then `[ Datasets ] [ Transform Data ]`. The active tab is highlighted;
   each tab has a tooltip. The Datasets tab is today's page, unchanged.
2. **`/transform/` keeps working on its own** for hosts without companies (no tabs, no Company data).
3. **Each company has its own Transform tables.** Work loaded under ACME is not seen under Beta Ltd;
   switching back to ACME shows ACME's tables again (while the session lasts).
4. **New source "🏢 Company data"** next to File / Database / Web API:
   - tick one or more of the company's datasets (name, kind, rows shown), **or**
   - write your own SELECT over the datasets by name (advanced), checked by the same SQL guard the
     rules use (one SELECT, only the company's datasets, no files, a time limit).
   - Read-only, only the current company's schema, the database's own connection (no credentials).
   - Same row limit as the Database source (`DB_MAX_ROWS`, 500,000 per table or query).
   - Anyone who can open the company can use it, including view-only users.
   - **Periodic reports** load all dates, with an "As of" column (a Filter step picks one date).
   - **Own columns only** (no linked `customer_id.credit_limit` columns; use "Join two tables").
   - **Empty datasets stay tickable**: they load as an empty table with all their columns, marked
     "0 rows yet" (tooltip: useful to build a recipe now; it reads the rows when run later).
   - Table name = dataset name; a second "Payments" becomes "Payments_2", like the other sources.
5. **Recipes remember it**: a table from Company data is saved as `{"type": "company", "dataset":
   "Payments"}` (or the SELECT). Running the recipe again reads fresh rows, with no question asked.
   - It reads the dataset **by name in the current company**: an ACME recipe run under Beta Ltd reads
     Beta's "Payments", never ACME's.
   - Dataset gone or renamed: the run stops with "Payments is no longer a dataset in ACME — pick
     another table for it", and the user picks a replacement (like a missing file today).
6. **A dataset's "Run recipe" gets its own Transform space**, so it never wipes the tab's tables.
7. **No company picked** (site uses companies): the Transform tab shows the same "Pick a company
   first" message as Datasets.
8. Nothing else changes: datasets, uploads, Connections, rules, recipes on dataset uploads, the other
   Transform sources.

## How it is built (short)
- **Company scope**: Transform gets an optional hook `TRANSFORM_DATA["SCOPE"]` (request → text). FinData's
  demo/host settings point it at the current company key; the session keeps one store per scope.
  No hook = today's behaviour.
- **Tabs**: one partial `findata/partials/company_tabs.html`, shown on the Datasets page and, through an
  optional `TRANSFORM_DATA["HEADER_TEMPLATE"]`, on top of Transform's page. URL for the tab: `/transform/`.
- **Company data**: Transform asks an optional hook `TRANSFORM_DATA["COMPANY_DATA"]` (FinData provides
  `findata.transform_company`) for the list of datasets and their rows. It reuses the rules' reader
  (`findata/rules/sources.py`) and guard (`findata/rules/sqlguard.py`). The source tab only shows when
  the hook is set and `"company"` is in `SOURCES`.
- Column names are the dataset's column labels (e.g. "Invoice No"), not database names.

## Steps (commit after each, tests with each)
1. **Tabs + company scope**: tabs partial and header hook; one Transform store per company; a dataset's
   "Run recipe" in its own space; "Pick a company first"; tests that ACME's tables don't show under Beta,
   a recipe run leaves the tab's tables alone, and `/transform/` without hooks is unchanged.
2. **Company data, tick datasets**: the hook, the "🏢 Company data" tab (list with kind and rows,
   "0 rows yet", tooltips), load into Transform, the recipe source `type: company` and its replay;
   tests (limits, empty dataset loads its columns, periodic "As of", "Payments_2", other company's
   dataset refused, view-only user, replay under another company by name, dataset gone → pick another).
   The own SELECT loads as a table called "query", like the Database source's query box.
3. **Own SELECT + finish**: the SELECT box with the guard; one e2e journey (tab → Company data → tick
   Payments + upload a bank file → Reconcile); docs (`project.md` roadmap, user guide), `CLAUDE.md`
   current phase, `/code-review`.

## Not in this phase
- Saved workspaces and data versions (Phase 21).
- Sending a Transform table into a dataset from the tab.
- Writing to company tables from Transform.
