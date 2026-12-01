# FinData
Reusable Django add-on: define a per-company financial database (masters, transactions, periodic reports) in PostgreSQL, then keep it updated from uploads. Shared rules: `../CLAUDE.md`.
Scope: `docs/project.md`. Current plan: `docs/plan.md`. File loading comes from `../data-core`.
Every phase: plan → grill-me questions → user confirms → build → test.

# Current phase
Phase 8 done: New dataset → From a database (server or SQLite file), tick tables, keys + links kept, structure only (`db_define.py`). Needs data-core with `Table.primary_key/links` + `load_rows`. 229 normal + 8 e2e tests pass.
