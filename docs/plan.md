# Phase 17 plan: Errors & Flags

**Status: in progress.** Phase 16 plan: `docs/plan-phase-16.md`.

## Context
Users want rules on each dataset. **Error** = a hard condition is broken (e.g. cash balance below zero). **Flag** = a soft alert that something may be wrong (e.g. top 5 sales with low margin, top 5 overdue customers). My Insights already has rules (AI-written SQL, preview, save, waive) but no error / flag split. We port that idea into FinData, kept simple: no tasks, no playbook.

## Decisions agreed with the user
1. One rule type field: Error or Flag. Separate lists and totals (red / amber).
2. New rule has two tabs, like My Insights: "Pick a check" and "Ask AI".
3. Rules run on a "Run now" button and automatically after upload, screen edit or undo. Each rule has a switch to run by hand only.
4. A rule can use columns of linked datasets (e.g. Customer › Credit limit) through the links already saved on the dataset. No joins to write.
5. Transform: add rules on the result, run, download Data + Errors sheet + Flags sheet (user ticks which). Rules are saved with the recipe.
6. Out of scope: tasks, playbook.

## Steps (commit after each)
1. Models `Rule`, `RuleRun`, `Finding` + migration.
2. Engine `findata/rules/`: run a rule, save findings (new = open, seen again = updated, fixed = cleared, waived stays waived), read-only SQL guard, linked-table joins.
3. "Pick a check" forms: limit, duplicates, blanks, outliers, top N.
4. "Ask AI" (reuses `findata/transform/ai/providers.py`).
5. Screens: rule list split Errors / Flags, new-rule tabs, preview, findings table (django-datatable), waive.
6. Auto-run after `upload.confirm()`, `undo()`, `remove_date()`.
7. Transform: rules panel, saved with recipe, download sheets.
8. Docs and CLAUDE.md.

## Tests
Run per kind; finding states; linked-table rule; auto-run hooks; unsafe SQL refused; AI reply with fake provider; Transform run + Excel sheets; recipe round trip; one e2e journey.

## Risks
- Auto-run slows big uploads: run after commit, time-limit each rule, show last run status.
- "Top N" and linked rules need SQL, not the formula engine: check forms write the SQL.
- Transform runs in memory, datasets in Postgres: one rule format, two runners.

## Out of scope
Tasks, playbook, per-row (incremental) checking.
