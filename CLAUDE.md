# FinData
Reusable Django add-on: define a per-company financial database (masters, transactions, periodic reports) in PostgreSQL, then keep it updated from uploads. Shared rules: `../CLAUDE.md`.
Scope: `docs/project.md`. Current plan: `docs/plan.md`. File loading comes from `../data-core`.
Every phase: plan → grill-me questions → user confirms → build → test.

# Current phase
Phase 10 done: uploads can be cleaned by a Transform Data recipe (`Recipe`, `RecipeInput`, `recipe.py`, `recipe_views.py`; inputs file / database / API; one output; failed step opens Transform Data). 269 normal + 10 e2e tests pass. Next: Phase 11, one recipe → several datasets.
