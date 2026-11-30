# FinData
Reusable Django add-on: define a per-company financial database (masters, transactions, periodic reports) in PostgreSQL, then keep it updated from uploads. Shared rules: `../CLAUDE.md`.
Scope: `docs/project.md`. Current plan: `docs/plan.md`. File loading comes from `../data-core`.
Every phase: plan → grill-me questions → user confirms → build → test.

# Current phase
Phase 7B done (browser tests with Playwright: 7 tests incl. company isolation, delete, search; run with `uv run pytest -m e2e`; 178 normal tests unchanged). Phase 5 skipped (use My Insights → From database). No phase in progress.
