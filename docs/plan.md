# Phase 21 plan: Saved Transform workspaces with versions

**Status: done. Step 1 (saved workspaces, list, auto-save, one space per tab, edit lock), step 2 (versions, Make current, Update data, Undo last update) and step 3 (browser journey, docs, review).** Phase 20 plan: `docs/plan-phase-20.md`.

## Context
Today the Transform Data tab keeps its tables in memory only. Close the browser, wait too long, or
restart the server, and the work is gone. A monthly job (e.g. "Bank recon") is rebuilt by hand
each month, or saved as a recipe file and loaded again.
This phase saves the work as **workspaces**: named, kept until deleted, with one **version** per
period ("March", "April") that keeps the same steps and rules with new data.

## Already agreed (idea, before Phase 20)
- Workspaces belong to a company (no per-user list). A name is compulsory and unique in the company.
- Each version's data is one DuckDB file in a server folder; the details are in PostgreSQL.
  PostgreSQL is never attached to DuckDB.
- Saved automatically. Kept until someone deletes it.
- One editor at a time; the lock frees itself after about 30 minutes of no activity.
  View-only users open read-only.
- **⟳ Update data**: fresh data into the same version; steps and flags run again; a before → after
  summary ("Bank statement: 1,200 → 1,260 rows · Flags: 14 → 9"). **↶ Undo last update** keeps
  one previous copy.
- **+ New version**: free-text name ("April"); same steps, rules and notes, empty data slots;
  company data refills itself.
- Older versions are frozen and read-only. "Make current" picks which version can be edited.
- Passwords are never saved. Recipes stay as they are for dataset uploads.
- Carried in from Phase 20:
  - one space per browser tab (a "Run recipe" in tab B must not catch tab A's edits);
  - demo `SOURCES = ("company", "file", "sql", "api")`.

## Decisions agreed with the user
1. **Only under a company.** Workspaces live on the company's Transform Data tab. The plain
   `/transform/` (projects without companies) stays in memory, as today.
2. **First screen = workspace list** (django-datatable): name, current version, number of versions,
   last changed (when, by whom), "🔒 Priya is editing". **+ New workspace** asks the name first;
   a row opens the workspace.
3. **A version saves**: the input tables, steps, Errors & Flags rules, Notes for AI and where each
   table came from. **Not saved**: AI chat / suggestions, half-done file picks, passwords. Result
   tables are worked out again on open (a big workspace may take a few seconds).
4. **Auto-save after every change** (table, step, rule, undo …). A "Saved ✓ 10:42" badge by the
   name; no Save button.
5. **One space per browser tab**: each page sends its own workspace with every click, so tab A
   ("Bank recon") and tab B ("GST check") never mix. A dataset's "Run recipe" gets its own
   tab-only space too.
6. **Files**: setting `FINDATA["WORKSPACE_DIR"]` (demo: `<project>/data/workspaces`, already ignored by git); one file per
   version (`co_acme/ws12/v3.duckdb`) plus one undo copy (`v3.undo.duckdb`). Deleting a workspace
   deletes its files. Setting missing → "Workspaces are not set up: ask the administrator".
7. **Who**: people who may upload (`CAN_UPLOAD`) create, edit, rename and delete (delete asks to
   type the name). View-only users open read-only and can download.
8. **Edit lock**: the first editor holds it; others see "Read-only: Priya is editing since 10:40".
   Freed after 30 minutes with no click, or at once with **Done editing**. No "Take over" yet.
9. **+ New version** (name, e.g. "April"): copies steps, rules and notes; each input is an empty
   slot ("Bank statement: waiting for a file"). 🏢 Company data refills itself; 🌐 API fetches
   again (asks for a key if it needs one); 🗄️ Database asks for the password; 📄 File asks for the
   file. The new version becomes current; the one before is frozen.
10. **⟳ Update data** (current version only): each input with Refresh / Keep (company data ticked
    to Refresh; a file → upload new or Keep; database / API → Refresh, asking a password or key
    when needed). Then "Bank statement: 1,200 → 1,260 rows · Flags: 14 → 9". **↶ Undo last
    update** puts the previous data back (one level).
11. **Make current** on a frozen version makes it editable and freezes the current one. Nothing
    is deleted.
12. Tables open in memory when this goes live are not moved into a workspace. "Download recipe" /
    "Save as recipe" still work in a workspace. A dataset's "Run recipe" stays a temporary space.
13. Demo `SOURCES = ("company", "file", "sql", "api")`.

## How it is built (short, draft)
- **Models** (`findata/models.py`, one migration): `Workspace` (company_key, name, created_by,
  current version, lock holder and time) and `WorkspaceVersion` (workspace, name, created_at,
  file name, recipe JSON: steps, rules, table sources, notes; last update summary).
- **File**: one DuckDB file per version under `FINDATA["WORKSPACE_DIR"]`, e.g.
  `co_acme/ws12/v3.duckdb`, plus `v3.undo.duckdb` for "Undo last update". It holds the input
  tables only; the result is worked out again from them and the steps (as today).
- **Open**: the file's tables + steps load into today's in-memory Transform store, so every screen
  works as now. Each change is written back (auto-save).
- **Per tab**: the page carries its space (workspace version or recipe run) in every request
  (`hx-headers` on the page, a hidden field in plain forms), instead of one value in the session.
- **Transform stays reusable**: an optional hook `TRANSFORM_DATA["WORKSPACES"]`
  (FinData gives `findata.transform_workspaces`). No hook = today's in-memory behaviour.

## Steps (3 at most; commit after each, tests with each)
1. **Workspaces you can keep**: models + migration, `WORKSPACE_DIR`, the workspace list,
   new / rename / delete, open and auto-save of one version, one space per browser tab (also for
   "Run recipe"), edit lock + read-only view, demo with all four sources. Tests: save → server
   memory cleared → open again gives the same tables and steps; two tabs don't mix; a second user
   is read-only; lock frees after 30 minutes; view-only user can't change; `/transform/` without
   the hook unchanged.
2. **Versions**: + New version (empty slots, company data refills), frozen older versions,
   Make current, ⟳ Update data with the before → after summary, ↶ Undo last update. Tests for
   each, including "password never saved" and "frozen version refuses changes".
3. **Finish**: e2e journey (new workspace → company data + file → steps → reopen → new version
   "April" → Update data → Undo); docs (`project.md`, user guide); `CLAUDE.md` current phase;
   `/code-review`.

## Not in this phase
- Comparing two versions side by side.
- Sharing a workspace with another company.
- Scheduled (automatic) "Update data".
