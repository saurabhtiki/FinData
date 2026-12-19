# FinData
Reusable Django add-on: define a per-company financial database (masters, transactions, periodic reports) in PostgreSQL, then keep it updated from uploads. Shared rules: `../CLAUDE.md`.
Scope: `docs/project.md`. Current plan: `docs/plan.md`. File loading is `findata/core`, the Transform screens are `findata/transform` (both merged in Phase 15).
Every phase: plan → grill-me questions → user confirms → build → test.

# Current phase
Phase 39 done (`findata/access.py`: per-person View / Edit on each dataset and workspace via the ITEM_ACCESS hook; `docs/plan.md`).
Phase 38: (`findata/actions.py`: Actions ▾ sends ticked rows on Browse, Follow-ups and Findings to host apps, with 📌 badges; `docs/plan.md`).
