# Phase 10: clean uploads with Transform Data recipes

**Status: built and tested** (269 normal + 10 e2e in FinData; 1171 in transform-data).
- Excel inputs: only the chosen sheet is read (a one-sheet copy is made), so empty "Notes" sheets don't stop the run.
- A database input's password and an API input's headers are typed on the run page each time, never saved.
- The input file boxes are `required`: the browser names the missing one; the server checks again.

## Context
Today FinData cleans an upload only with "Check rows" (header row / bottom rows). Real monthly files need more: joins, filters, formulas. Transform Data already does this with saved recipes (steps as JSON, AI helper). Goal: a dataset can have a **recipe**. Month 1 you build it in Transform Data. Every month after that, FinData pulls the inputs, replays the recipe, and goes on to mapping → check → preview → confirm.

Example (Salary report dataset):
- Month 1: on Recipe inputs you add "Salary master" (file) and "Attendance" (Tally server, table attendance). Click "Build recipe". Transform Data opens with both tables loaded, you add steps, mark "Monthly salary" as the output, and click "Use this table in FinData". You map the columns, preview, and confirm.
- Month 2: Upload → drop the salary master file, type the Tally password → Next → Preview "12 new, 3 changed" → Confirm.

## Decisions (grill-me, confirmed)
1. Reuse by dependency: FinData adds `transform-data` from git (like `data-core`). No copied code. Package changes are made in the transform-data repo, pushed, then FinData upgrades.
2. **One output per recipe in Phase 10** (one recipe fills one dataset). Phase 11: one recipe can have several outputs, each sent to a different dataset. The storage is ready for this now.
3. A recipe is **its own record**, linked to its dataset. A dataset has at most one recipe. A recipe is optional: datasets without one keep today's flow (Check rows…). A "Remove recipe" option is available.
4. Inputs are set up on a FinData **Recipe inputs** page. Each input has a label (= its table name in the recipe) and a kind:
   - File: CSV/Excel, with remembered header row, bottom rows to skip, and sheet.
   - Database: a saved `DbConnection` plus a table or query. The password is typed on every run and never saved.
   - API: a saved API source, fetched automatically.
   When Transform Data is opened from FinData, its own Database/API tabs are hidden.
5. Month 2 runs the recipe **automatically**. Every input is required: Next is disabled until all are filled, and a tooltip names the missing one. If the sheet or header row doesn't fit, FinData asks.
6. Same columns as last time → **straight to Preview** (reuses `remembered_mapping` and `_straight_to_preview`). New or changed columns → the mapping page.
7. **A failed step** opens Transform Data with this month's inputs and the recipe, and shows the failed step ("Step 4: column Emp Code not found"). You fix it and click "Use this table in FinData", which saves the fixed recipe.
8. **Edit recipe**: Transform Data opens with this month's inputs and the recipe. Only the latest recipe is kept. Each Upload stores a copy of the recipe that was used.
9. The "Use this table in FinData" button appears only when FinData opened the screen. It is enabled only when exactly one table is marked as output, and a tooltip explains why when it isn't. The output goes back as a CSV file (header row 1) and continues as a normal upload. Helper tables are not loaded and not kept.
10. Error messages use row numbers of the cleaned (output) table.
11. History keeps the cleaned output CSV. Input files and snapshots are deleted after confirm or cancel.
12. Periodic reports: the As-of date works as today (one picked date, or a date column from the output).
13. AI helper as in Transform Data: the user picks Claude/Gemini/OpenAI and types their own key (never saved). It can be switched off with `AI_PROVIDERS = ()`.
14. Anyone who can upload to the dataset can create or edit its recipe.
15. The server must run as one process only while the Transform Data screen is open (it holds the data in memory). This will be noted in the README.

## Facts found (reuse)
- transform-data `engine/template.py`: `SavedPipeline` (tables, steps, outputs), `PipelineTable`. `engine/pipeline.py`: `apply_steps_with_report` reports which step failed. `views.py`: `RECIPE_SAVE` / `RECIPE_LOAD` hooks, `_apply_recipe`. `state.py`: `TransformStore` is the in-memory store for each user. `conf.SOURCES` can be limited to files.
- transform-data currently matches inputs **by file name** (`PipelineTable.key`). The recipe run must match by table name (label) instead.
- FinData: `Dataset.remembered_mapping`, `mapping.remember`, `_straight_to_preview`, `uploads.opened`, `check_rows`, `db_source.pull` (password used once, then a SQLite snapshot), `api_source`, `Dataset.remembered_source`.

## Work
**A. transform-data (its own repo, own tests)**
- Django-free `run_recipe(recipe: dict, inputs: dict[label, DataFrame]) -> DataFrame`. It matches inputs by table name, requires exactly one output, and raises an error naming the step number and message.
- A host entry point: open the screen with tables already loaded (label → DataFrame) and a recipe, through a session hand-off from the host.
- New conf `RETURN_HOOK` (host function), plus the "Use this table in FinData" button. The button is enabled only with exactly one output. It calls the hook with (request, recipe dict, output DataFrame) and redirects to the URL the hook returns.
- (Changed while building: FinData's `RecipeInput` keeps the header row, bottom rows and sheet; transform-data gets ready tables.)

**B. FinData**
- Models + migration: `Recipe` (company, dataset FK unique for now, recipe JSON, timestamps); `RecipeInput` (recipe, label, kind file/db/api, sheet, header_row, skip_bottom, connection FK, table/query, api source JSON); `Upload.recipe_used` (JSON).
- New `findata/recipe.py` with `pull_inputs` (file / db snapshot / api → DataFrames through data-core), `run(upload)`, and `hand_off_to_transform`. Plus `recipe_views.py`: the Recipe inputs page, the run page (one box per input, password fields for database inputs), Edit recipe, Remove recipe, and the return hook (writes the CSV, saves the recipe, then continues with existing `map_columns` / `_straight_to_preview`).
- The dataset upload page shows "Filled by recipe" with Run / Edit, and keeps the plain upload for datasets without a recipe.
- Settings: add `transform_data` to INSTALLED_APPS and its urls. `TRANSFORM_DATA = {"BASE_TEMPLATE": ..., "SOURCES": ("file",), "RETURN_HOOK": "findata.recipe_views.take_output"}`. The Tailwind build scans transform_data templates.
- UI uses DaisyUI + HTMX with tooltips on disabled buttons. Error messages are specific and logged before they are shown.

**C. Docs**: `docs/plan.md` (Phase 10), the README (one-process note), and the "Current phase" line in FinData `CLAUDE.md`.

## Verification
- transform-data unit tests: replay with files of different names, matched by label; failed step → error with step number; zero or two outputs refused; the return hook is called with the output.
- FinData unit tests: recipe models; file/db/api inputs pulled (db password not stored); a missing input is refused; same columns → straight to preview; new column → mapping page; failed step → hand-off to Transform Data; the Upload keeps a copy of the recipe; datasets without a recipe still use Check rows.
- E2E (Playwright): salary example. Month 1: set up inputs → build the recipe → map → confirm. Month 2: drop the file + type the password → preview → confirm.
- Existing 256 normal + 9 e2e tests in FinData and the 1159 tests in transform-data still pass. Then run `/code-review`.
