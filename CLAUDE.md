# FinData
Reusable Django add-on: define a per-company financial database (masters, transactions, periodic reports) in PostgreSQL, then keep it updated from uploads. Shared rules: `../CLAUDE.md`.
Scope: `docs/project.md`. Current plan: `docs/plan.md`. File loading comes from `../data-core`.
Every phase: plan → grill-me questions → user confirms → build → test.

# Current phase
"Check rows" step done (CSV/Excel: header row + bottom rows). "Odd cells" prompt done on Match columns (N/A, -, nil in number/date columns: blank, 0 or refuse; per upload, not remembered; same-page prompt; pull/fetch-again path skips it). 216 normal + 7 e2e tests pass. `sample.py` still uses first-row headers. No phase in progress.
