# Phase 11: Transform Data's "Check rows" and "Fix odd values" screens in FinData

**Status: built and tested** (277 normal + 11 e2e in FinData; 1177 in transform-data, commit 018340b).
After `/code-review`:
- A file input's expected columns are checked **before** its odd cells, so a moved header shows the row picker, not questions about junk columns.
- Inputs of recipes built in Phase 10 get `odd_choices = {"*": "keep"}` (migration 0011). Odd columns stay text, as their steps saw them, and nothing new is asked.
- A remembered "Make 0" that no longer fits (the column is now dates) is asked again, not silently skipped.
- Only columns on the page take an answer.
- A CSV's rows are remembered under "(csv)", because the file name changes every month.
Phase 10 (recipes) is done. "One recipe → several datasets" moves to **Phase 12**.

## Context
Transform Data has two good screens:
- **Check your rows**: you click the row that has the column names. Rows above it show "skipped", and "Skip last N rows" crosses out the bottom rows.
- **Fix a few odd values**: badges like `N/A ×18`, `- ×3`, with a choice for each column.

FinData has plainer versions: you type the header row number, and N/A is asked as a simple list. The recipe path ("Clean with Transform Data first") skips both screens. Goal: use the same two screens in both places, without copying code.

Example (plain upload, Internal_Audit_Library_v2.xlsx):
Check rows → "Processes" tab → click row 3 → Skip last 0 → Next → match columns → "Amount: N/A ×4" → Make 0 → Preview → Confirm.
Next month row 3 and "Make 0" are already picked.

Example (recipe, Salary report):
Month 1: Build → one page with a tab per file input → click the header in "Salary master" → Next → "Days: N/A ×5" → Make blank → Transform Data opens.
Month 2: drop the files → the remembered picks are used silently → Preview.

## Decisions (grill-me, confirmed)
1. **Shared screens live in transform-data.** Each screen is split into a plain reusable piece: the row picker (one sheet) and the odd-value list. Transform Data's own screens use these pieces and look the same as today. FinData shows the same pieces. Changes are made in the transform-data repo, pushed, then FinData upgrades. No copied code.
2. Phase numbers: this is Phase 11. Several datasets per recipe becomes Phase 12.
3. **Plain upload, Check rows**: keep FinData's sheet tabs. Each tab shows the click-to-pick row table plus "Skip last N rows". The typed "Which row has your headers?" box goes away.
4. **Plain upload, N/A**: still asked at the **Columns step**, because FinData knows the real column types there. It uses Transform Data's look (value badges with counts). The choices stay FinData's three: **Make blank / Make 0 / Leave as they are (rows refused)**.
5. **Recipe path, header rows**: in month 1, before Transform Data opens, every **file input** gets the row picker. The answers are remembered. From month 2 the files are read silently, and the picker shows again only for an input that no longer fits. This replaces the typed boxes on today's "Check the inputs" page.
6. **Recipe path, N/A**: right after the row picker, the "Fix a few odd values" screen appears for input columns that are mostly numbers or dates. Choices: Make blank / Make 0 / Keep as text. They are remembered per input column and applied silently every month. The Columns-step check (decision 4) still runs on the cleaned output.
7. **Plain upload remembers the rows**: the picker starts on the last upload's header row and bottom rows for that sheet. The first upload starts on the guess. You can always click another row.
8. **Recipe path: files only.** Database and API inputs skip both screens.
9. **Recipe path: one page.** A tab per file input (and per sheet), with one Next button. Then, if needed, one "Fix odd values" page for all inputs.
10. **Recipe path: a remembered choice covers the whole column.** Example: "Make blank" for Days also handles a new `nil` next month. It asks only when a column is odd for the first time.
11. **Plain upload remembers N/A choices**: the question is still shown, with last time's choice pre-selected per dataset column.

## Build steps

### A. transform-data repo
- `partials/row_picker.html`: one sheet block (click a row, Skip last, crossed-out rows). Inputs: the sheet data, plus the field names for the header and skip boxes. It has no form and no URL, so any host can use it.
- `partials/odd_values.html`: the badges and radio buttons for one column. Inputs: the column, its odd values with counts, the choices to offer, the field name and the pre-selected choice.
- A public helper `transform_data.screens.sheet_blocks(previews)` (today's `_preview_sheets`) turns data-core `SheetPreview`s into what `row_picker.html` needs.
- Transform Data's `upload_preview.html` and `upload_fix.html` use these pieces and work as today. Its tests still pass. Push, then FinData runs `uv lock --upgrade-package transform-data`.

### B. FinData, plain upload
- `upload_rows.html`: tabs stay, and each tab includes `row_picker.html` (fields `header_<i>` / `bottom_<i>`, so the view is unchanged).
- `Dataset.remembered_rows` (JSON, per sheet: header and bottom). It is saved when you press Next and is used as the starting pick.
- `upload_map.html`: the odd-values block uses `odd_values.html` with FinData's three choices.
- `Dataset.remembered_odd` (JSON, per column: blank / zero / reject) pre-selects the choice.

### C. FinData, recipe path
- New page **Check the inputs** (`recipe_rows`): tabs per file input and sheet, each with `row_picker.html`. It is shown in month 1 (Build), and later only for inputs that don't fit. It replaces the typed boxes in `recipe_fix.html`. Non-file problems keep their message.
- Then **Fix odd values** (`recipe_odd`), using `odd_values.html`. It uses data-core `fixes` (mixed columns) on each file input after loading.
- `RecipeInput.odd_choices` (JSON, per column: blank / zero / keep) is applied in `recipe.load_inputs` every month. A newly odd column stops on `recipe_odd`.
- Migration `0011`: `Dataset.remembered_rows`, `Dataset.remembered_odd`, `RecipeInput.odd_choices`.

## Tests
- transform-data: its existing upload tests stay green, plus a render test for each new partial.
- FinData:
  - Plain upload: clicking a row posts the right header; the pick is remembered for the next upload; N/A badges show counts; the last choice is pre-selected.
  - Recipe path: month 1 shows the picker for file inputs only (not database/API); answers are remembered; month 2 is silent; a moved header shows the picker again.
  - Recipe N/A: the choice is applied silently; a new odd column asks; a new odd value in a known column doesn't ask.
- e2e: plain upload (click a row → Make 0 → confirm) and recipe month 1 → month 2.
- At the end: run all tests, then `/code-review`, then update "Current phase" in `CLAUDE.md`.
