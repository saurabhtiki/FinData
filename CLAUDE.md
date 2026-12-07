# FinData
Reusable Django add-on: define a per-company financial database (masters, transactions, periodic reports) in PostgreSQL, then keep it updated from uploads. Shared rules: `../CLAUDE.md`.
Scope: `docs/project.md`. Current plan: `docs/plan.md`. File loading is `findata/core`, the Transform screens are `findata/transform` (both merged in Phase 15).
Every phase: plan → grill-me questions → user confirms → build → test.

# Current phase
Phase 17 done: Errors & flags (rules on datasets and Transform tables, Pick a check / Ask AI, auto-run after data changes, waive, Errors/Flags sheets). Review fixes done (locked DuckDB, safe check forms). 1,876 normal + 17 e2e tests pass. Next: plan the next phase.
