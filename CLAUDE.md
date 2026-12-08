# FinData
Reusable Django add-on: define a per-company financial database (masters, transactions, periodic reports) in PostgreSQL, then keep it updated from uploads. Shared rules: `../CLAUDE.md`.
Scope: `docs/project.md`. Current plan: `docs/plan.md`. File loading is `findata/core`, the Transform screens are `findata/transform` (both merged in Phase 15).
Every phase: plan → grill-me questions → user confirms → build → test.

# Current phase
Phase 19 done: Transform "Reconcile two tables" step, summary card per pair, "Download reconciliation" Excel. Review fixes done. 2,053 normal + 21 e2e tests pass. Next: plan the next phase.
