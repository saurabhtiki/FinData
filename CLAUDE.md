# FinData
Reusable Django add-on: define a per-company financial database (masters, transactions, periodic reports) in PostgreSQL, then keep it updated from uploads. Shared rules: `../CLAUDE.md`.
Scope: `docs/project.md`. Current plan: `docs/plan.md`. File loading comes from `../data-core`.
Every phase: plan → grill-me questions → user confirms → build → test.

# Current phase
Phase 9 done: periodic reports' expected dates are a schedule (Any / Daily / Weekly / Monthly, every N, `Dataset.schedule`, `periods.py`), set in the dataset editor or on the Dates page. 256 normal + 9 e2e tests pass.
