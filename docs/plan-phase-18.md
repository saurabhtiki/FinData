# Phase 18 plan: Rules, the full set (checks, AI setup, my-insights look)

**Status: done (all 7 steps).** Phase 17 plan: `docs/plan-phase-17.md`.

## Context
Phase 17 gave rules only 6 ready-made checks, and Ask AI said "open Transform first" to set up the AI. My Insights has 23 checks in 5 groups and a friendlier picker. This phase brings both over, so FinData rules work and look like My Insights.

## Decisions agreed with the user
1. **One shared AI setup** for Transform and Rules. Set it up on either page; both use it. Kept in memory only (gone on log out or restart). Ask AI gets its own "Set up AI" box (provider → key → test → pick model).
2. **All 23 checks** of My Insights, in its 5 groups:
   - 🔍 Wrong or missing data in a row: Custom filter, Wrong calculation, Wrong format, Missing value, Keyword, Date check, Same value in two columns
   - 💰 Amounts that stand out: Limit, Round amount, Outlier, Compare with the usual value, Ratio
   - 👯 Repeats and look-alikes: Duplicate, Similar names, Shared value, Opposite entry
   - 🔗 Something missing: Sequence gap, Missing match in other data
   - 📈 Over time and big players: Trend, Ageing, New value, Quiet then active, Top N / share
   Saved Phase 17 rules (incl. Top N rows / Top N groups) keep working and open as before.
3. The checks work on **datasets and Transform tables**. "Missing match" and "Shared value" pick another dataset (or another table on Transform).
4. **Amount at stake** box on every check (sets the finding's amount). No "Belongs to".
5. **Wrong calculation**: formula typed in the form (FinData's formula engine, "A + B" / "A × rate %" starters). No calculated-field copies.
6. **My Insights layout**: picker page (search, group tabs with icon and hint, cards with "For example"), then a form page ("1 · Limit", form card, "What it finds" preview, name, Error/Flag, Save), and "Something else? Ask AI instead".
7. **Up to 10** "Only rows where" lines (was 3).
8. Column pickers include **linked columns** (e.g. Customer › Credit limit).
9. **Wrong format** offers GSTIN, PAN, IFSC, Email, Mobile number and a custom pattern.
10. Ask AI gets a **"Send sample rows"** tick (off by default; tooltip says what is sent), **Notes for AI** (saved per dataset) and **recent questions** (memory only).

## Steps (commit after each, tests with each)
1. Shared AI setup + "Set up AI" box on Ask AI (no more "Open Transform").
2. Notes for AI, sample rows tick, recent questions.
3. New check picker page: search, group tabs, cards with examples.
4. New form page layout, 10 filter lines, Amount at stake.
5. Checks part 1: Custom filter, Wrong calculation, Wrong format, Keyword, Date check, Same value in two columns, Round amount, Compare with the usual value, Ratio.
6. Checks part 2: Similar names, Shared value, Opposite entry, Sequence gap, Missing match, Trend, Ageing, New value, Quiet then active, Top N / share.
7. Transform tables for all checks, one e2e journey, docs, `CLAUDE.md` current phase, `/code-review`.

## What was built (how it works)
- **Checks**: `findata/rules/checks.py` (pickers, form helpers, Limit / Missing value / Duplicate / Outlier / Top N), `check_rows.py` (one row at a time, amounts, ratio) and `check_across.py` (look-alikes, missing, over time, Top N / share). Every check makes SQL over `WITH base AS (…)`; typed numbers and words go in as `$settings`, never into the SQL text.
- **Other data**: a check may read another dataset of the same company (or another table on the Transform page) by its name. Only the data the SQL names is loaded. A dataset rule that reads other data runs again after that data changes too.
- **Wrong calculation** takes a formula with column names as people see them, e.g. `[Amount] + [Tax]` or `[Amount] * 18 / 100` (no `%` sign).
- **Form**: boxes appear only when they apply (e.g. "Allowed difference (days)" only for a date column); picking Other data reloads the form with its columns and keeps what was typed.
- **Times** (Date check → working hours) are read in the site's time zone (`TIME_ZONE`).
- **Similar names** compares at most 5,000 names and stops with a plain message above that.
- **Ask AI `@` list** (from My Insights): type `@` in the question or Notes box to pick a column, e.g. `@Sales.amount`; it lists the dataset and its linked datasets (on Transform: every table on the page). Names and types only, never values.
- **Preview never stays silent**: a server error or lost connection shows a message where the rows would be. Data is loaded with DuckDB looking at every row before choosing a column's type (it used to sample 1,000, and one big number it missed crashed every preview on that dataset).
- **Check form as in My Insights**: Wrong calculation's *Should equal* box is Transform's formula box (column chips, signs, functions, IF / SWITCH builders) plus the *Start from* buttons (A + B, A × rate %, Rate by type) and a live ✓ / ✗ check. The filter box offers tests by column kind (e.g. text: is one of, starts with; numbers and dates: between) and an *Any one of these* box (OR), e.g. Phone is blank or Email is blank.
- **Rule name at the top** of both tabs; Preview fills it with a suggestion when it is empty.
- **No Waive**: a found row is Open or Cleared. Waived rows were opened again (migration 0016); the next run clears them if they are fixed. The found-rows table starts with a **Rule** column.
- Not ported: My Insights' Holidays / Keywords company lists, and saving a formula as a calculated field.

## Tests
Each check: builds, finds the right rows, quotes odd labels (' and $), refuses a bad form with a plain message. AI setup shared between Transform and Rules; key never in logs or pages; sample rows sent only when ticked. Old Phase 17 rules still open and run. Picker search finds a check by an example word. `uv run pytest`, then `uv run pytest -m e2e` (not at the same time).

## Risks
- 160 KB of My Insights check code: port the SQL ideas, not its workspace/profile code; FinData builds on `checks.py` pickers and the locked DuckDB.
- Over-time checks need a date column: the form shows only date columns, and says so when there are none.
- Similar names can be slow on big tables: cap rows compared and say so.
