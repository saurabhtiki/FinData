# FinData
Reusable Django add-on: define a per-company financial database (masters, transactions, periodic reports) in PostgreSQL, then keep it updated from uploads. Shared rules: `../CLAUDE.md`.
Scope: `docs/project.md`. Current plan: `docs/plan.md`. File loading comes from `../data-core`.
Every phase: plan → grill-me questions → user confirms → build → test.

# Current phase
Phase 12 done: the preview lists every row (preview table `_preview_<id>`, built in `upload.stage`, read via `browse.preview_model`) with buttons All/New/Changed/Deleted/Unchanged/Not in file, yellow old → new cells, "Only changed columns", CSV. 289 normal + 12 e2e tests pass. Next: Phase 13, on-screen editing (one recipe → several datasets is on hold).
