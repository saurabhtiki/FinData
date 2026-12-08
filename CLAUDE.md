# FinData
Reusable Django add-on: define a per-company financial database (masters, transactions, periodic reports) in PostgreSQL, then keep it updated from uploads. Shared rules: `../CLAUDE.md`.
Scope: `docs/project.md`. Current plan: `docs/plan.md`. File loading is `findata/core`, the Transform screens are `findata/transform` (both merged in Phase 15).
Every phase: plan → grill-me questions → user confirms → build → test.

# Current phase
Phase 21 done: saved Transform workspaces per company (auto-save, one per browser tab, edit lock), versions (+ New version, frozen, Make current), ⟳ Update data with before → after, ↶ Undo. Review fixes done. 2,146 normal + 23 e2e tests pass. Next: Phase 22 plan.
