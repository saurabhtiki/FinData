# FinData
Reusable Django add-on: define a per-company financial database (masters, transactions, periodic reports) in PostgreSQL, then keep it updated from uploads. Shared rules: `../CLAUDE.md`.
Scope: `docs/project.md`. Current plan: `docs/plan.md`. File loading is `findata/core`, the Transform screens are `findata/transform` (both merged in Phase 15).
Every phase: plan → grill-me questions → user confirms → build → test.

# Current phase
Phase 34 done (follow-up columns on periodic reports: carry-over, allot rules, per-row save; hooks FOLLOW_UP_PEOPLE + FOLLOW_UP_MANAGER; `findata/follow_ups.py`; `docs/plan.md`).
