# FinData
Reusable Django add-on: define a per-company financial database (masters, transactions, periodic reports) in PostgreSQL, then keep it updated from uploads. Shared rules: `../CLAUDE.md`.
Scope: `docs/project.md`. Current plan: `docs/plan.md`. File loading comes from `../data-core`.
Every phase: plan → grill-me questions → user confirms → build → test.

# Current phase
Phase 11 done: Transform Data's row picker and odd-values screens (`transform_data.screens`, `partials/row_picker.html`, `partials/odd_values.html`) are used in plain uploads (remembered rows / N/A choice per dataset) and in the recipe path (month 1 asks per file input, then remembered on `RecipeInput`). 277 normal + 11 e2e tests pass. Next: Phase 12, one recipe → several datasets.
