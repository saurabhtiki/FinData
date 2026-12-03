# FinData
Reusable Django add-on: define a per-company financial database (masters, transactions, periodic reports) in PostgreSQL, then keep it updated from uploads. Shared rules: `../CLAUDE.md`.
Scope: `docs/project.md`. Current plan: `docs/plan.md`. File loading comes from `../data-core`.
Every phase: plan → grill-me questions → user confirms → build → test.

# Current phase
Phase 13 done: on-screen editing. Data tab "Edit rows": a per-person draft (Upload source "screen", mode "edits", status "draft", table `_edits_<id>`, engine `edits.py`). Review builds the stage table and `_drop_<id>`, then the usual preview / confirm / undo. 319 normal + 13 e2e tests pass. Next: plan the next phase (one recipe → several datasets is on hold).
