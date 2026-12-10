# Phase 22 plan: Workspace tabs, column descriptions and relationships

**Status: done (step 1 tabs + column descriptions, step 2 relationships).** Grill-me: Q1–Q13 all "yes".
Notes: the Errors & flags tab has a small "New rule on: <table>" picker (the table used to come
from tab 1). Company links are added when a 🏢 table is loaded (not again on a recipe load), so a
removed link stays removed. Phase 21 plan: `docs/plan-phase-21.md`.

## Context
A Transform workspace shows everything on one page: tables, steps, the data preview, and
Errors & flags below it. Later an AI assistant will read the workspace, and it needs to know
what each column means and how the tables link to each other.
This phase adds two things the user types in once and keeps:
- **Column descriptions**, e.g. `Inv_No` = "Invoice number, one per bill".
- **Relationships** (parent → child), e.g. `Invoices.Inv_No` → `Invoice_Lines.Inv_No`.
No AI work in this phase. It only stores the information cleanly.

## Decisions agreed with the user
1. **Four tabs**: Load & transform · Column descriptions · Relationships · Errors & flags.
   - "Load & transform" is today's tables + steps + data preview, unchanged.
   - "Errors & flags" is today's panel, moved into its own tab as it is.
2. **Column descriptions for all tables**, including the ones made by steps.
3. **Relationships can be inside one table**, e.g. `Accounts.Account` → `Accounts.Parent_Account`.
4. **Relationship check shows counts only** (no "make it an Error rule" button).
5. **Company data (🏢) fills the description boxes** from the dataset's own column descriptions.

## Details agreed in grill-me
- Company descriptions fill **empty** boxes only; the user's own text is never overwritten.
- Relationship values are compared as **trimmed text** (`1001` matches `"1001 "`).
- **One column on each side** only (two-column links: a later phase if needed).
- Excel / JSON **downloads unchanged** (no Descriptions / Relationships sheet); the recipe file
  carries them.

- **Tab in the address** (`?tab=columns`) so a refresh or a reopened workspace lands on the same
  tab. Each tab label shows a count: "Descriptions 12/20", "Relationships 3",
  "Errors & flags 5 found".
- **Column descriptions tab**: pick a table (list on the left, as in tab 1). One row per column:
  name · type · 3 sample values · description box (up to 500 characters).
  Saves by itself as you type (same "Saved ✓" badge). Read-only users see the text, can't edit.
- **Renamed / removed column**: its description is kept and shown with
  "⚠ column not found in this table" and a ✕ to remove it. Nothing is lost quietly.
- **Relationships tab**: a list plus "+ Add relationship": Parent table, Parent column,
  Child table, Child column (each a drop-down from the current tables). Up to 50.
  Each row shows its check:
  - "✓ Parent column is unique" or "⚠ 4 parent values repeat"
  - "✓ Every child row has a parent" or "⚠ 5 child rows have no parent"
  - Blank child values are not counted as missing (blank = "no parent", e.g. a top account).
  - "⚠ table or column not found" if a step removed it.
- **Company data also fills relationships**: if a 🏢 table's column links to another company
  dataset (`references`) and that dataset is also in the workspace, the relationship is added
  by itself (once; the user can remove it).
- **Saved like rules**: in the workspace version (so versions, "+ New version", Update data and
  Undo keep them) and in a downloaded recipe (so "Load a recipe" next month brings them back).
- **Plain `/transform/` (no company)** gets the same tabs; there the descriptions and links are
  kept in memory until logout, like Notes for AI today.

## How it is built (short, draft)
- `TransformStore` (`findata/transform/state.py`): two new fields,
  `column_notes = {table: {column: text}}` and `relationships = [{parent_table, parent_column,
  child_table, child_column}]`. "Start over" clears them.
- New module `findata/transform/data_notes.py`: add / change / remove, limits, the relationship
  check (pandas, on the tables as they are now), company prefill.
- Saved by `workspaces.state_of` / `restore` and by the recipe (`downloads.recipe_dict` /
  `recipe_rules` style reader). Old workspaces and recipes without them still open.
- Company prefill: the company data host gives each column's `help_text` and `references`
  (FinData's `transform_workspaces` provider); a host without it gives nothing.
- Templates: tabs on `transform_data/home.html` (daisyUI `tabs`), each new tab loaded with
  htmx; new partials `column_notes.html` and `relationships.html`. Tooltips on every button.
- No new database table: everything lives in the workspace version's saved recipe JSON.

## Steps (commit after each, tests with each)
1. **Tabs + column descriptions**: the four tabs (tab 1 and Errors & flags unchanged), the
   descriptions tab, auto-save, saved in workspace + recipe, company prefill, ⚠ missing columns.
   Tests: tabs render and `?tab=` works; existing Transform / rules tests still pass;
   description survives save → reopen, + New version, Update data, Undo, recipe download → load;
   read-only user can't change; company table fills from `help_text`; renamed column warns.
2. **Relationships + finish**: the relationships tab, its checks, company `references` prefill,
   e2e journey (add tables → describe a column → add a relationship → reopen workspace),
   docs (`docs/project.md`, app `CLAUDE.md`), `/code-review`.
   Tests: same-table link; orphan and repeat counts; blanks not counted; removed column warns;
   limits; saved and restored like descriptions.
