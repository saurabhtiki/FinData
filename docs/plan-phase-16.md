# Phase 16 plan: a better calculated column and a tabbed step picker

**Status: done.** Phase 15 plan: `docs/plan-phase-15.md`.

## Context
- Transform's "Add a calculated column" box was basic: column chips, a folded list of function names, 4 examples.
- My Insights' "New calculated field" box is much easier to use. Both use the same formula language, so the gap was the screen.
- The "What would you like to do?" picker was one long list of 7 groups.

## Decisions agreed with the user
1. **Upgrade the existing step**, no second step. Name, "Round to this many decimals" and "Put the result" stay. The step's saved settings don't change, so old recipes and AI steps still work.
2. **Tabs: All + one per group** (Combine tables, Calculated columns, Summarise, Filter & sort, Columns, Dates, Tidy up). Opens on All. Search always looks in every group.
3. **"Add an if/else column" stays** as it is.

## What was built
**Formula engine** (`findata/core/formula.py`, ported from My Insights):
- `FUNCTION_SAMPLES`: a ready example per function, e.g. `IF([Field?] > 10, "Yes", "No")`.
- Blanks such as `[Field?]` left in a formula give "Replace [Field?] with a column: click a column chip." A real column named e.g. `Rate` is not a blank.
- A date ± a number is a date: `[Bill date] + 30` is the due date.

**Formula box** (`partials/formula_tools.html`, script in `partials/formula_script.html`, loaded once by `home.html`):
- Column chips with a kind icon (# numbers, Aa text, 📅 dates, ✓ yes/no). Click, or drag into the box.
- Sign chips (`+ - * / ( ) & = <> > < >= <= AND OR NOT`), each with a tooltip.
- Function chips: a click puts the example in and selects the first [blank]; a clicked column fills it; Tab jumps to the next blank.
- "IF / Else if — build by clicking": tests change with the column (text: contains / starts with; dates: before / after). It writes an IF or IFS.
- "SWITCH — match a column's values", e.g. MUM → West.
- Column kinds come from `ops_derive.formula_column_kinds` (text holding only numbers counts as numbers, as the step converts it).

**Step picker** (`partials/step_picker.html`): tabs, a "no step matches" line, Alpine only (no server change).

## Tests
- `tests/core/test_formula_samples.py`: every sample works once its blanks are filled, blank message, date + days.
- `tests/transform/test_views.py`: the form shows the helpers and kinds; the picker has All + 7 tabs and every step; an IFS saves.
- `tests/e2e/test_transform_formula.py`: tabs, search, function chip + column fills the blank, the IF helper, save.
