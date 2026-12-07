# FinData
Reusable Django add-on: define a per-company financial database (masters, transactions, periodic reports) in PostgreSQL, then keep it updated from uploads. Shared rules: `../CLAUDE.md`.
Scope: `docs/project.md`. Current plan: `docs/plan.md`. File loading is `findata/core`, the Transform screens are `findata/transform` (both merged in Phase 15).
Every phase: plan → grill-me questions → user confirms → build → test.

# Current phase
Phase 16 done: richer "Add a calculated column" box (chips, [blanks], IF / SWITCH builders, date + days) and tabbed step picker. 1,754 normal + 15 e2e tests pass. Next: plan the next phase.
