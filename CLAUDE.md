# FinData
Reusable Django add-on: define a per-company financial database (masters, transactions, periodic reports) in PostgreSQL, then keep it updated from uploads. Shared rules: `../CLAUDE.md`.
Scope: `docs/project.md`. Current plan: `docs/plan.md`. File loading comes from `../data-core`.
Every phase: plan → grill-me questions → user confirms → build → test.

# Current phase
Phase 14 done: optional "Add Row ID" (`row_id` identity column; it is the key when no column is Key, an extra fixed number with 2+ key columns, not allowed with 1). 340 normal + 14 e2e tests pass. Next: plan the next phase.
