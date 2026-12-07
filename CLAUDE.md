# FinData
Reusable Django add-on: define a per-company financial database (masters, transactions, periodic reports) in PostgreSQL, then keep it updated from uploads. Shared rules: `../CLAUDE.md`.
Scope: `docs/project.md`. Current plan: `docs/plan.md`. File loading is `findata/core`, the Transform screens are `findata/transform` (both merged in Phase 15).
Every phase: plan → grill-me questions → user confirms → build → test.

# Current phase
Phase 15 done: data-core and transform-data merged into `findata/core` and `findata/transform` (host adds `findata` + 2 URL lines). 1,729 normal + 14 e2e tests pass. Next: plan the next phase.
