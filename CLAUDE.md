# FinData
Reusable Django add-on: define a per-company financial database (masters, transactions, periodic reports) in PostgreSQL, then keep it updated from uploads. Shared rules: `../CLAUDE.md`.
Scope: `docs/project.md`. Current plan: `docs/plan.md`. File loading is `findata/core`, the Transform screens are `findata/transform` (both merged in Phase 15).
Every phase: plan → grill-me questions → user confirms → build → test.

# Current phase
Phase 20 done: [ Datasets ] [ Transform Data ] tabs per company, "🏢 Company data" source (tick datasets or own SELECT, no login), recipes replay by name. Review fixes done. 2,093 normal + 22 e2e tests pass. Next: Phase 21 plan (saved workspaces).
