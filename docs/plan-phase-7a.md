# FinData — Phase 7A: browser tests (Playwright), first three tests

No app code changes. Tests only. Nothing is built until the user confirms this plan.

## Why
The 178 tests check the server. Nobody checks what the user sees: the real clicks, the HTMX page swaps, the
error messages on screen. Phase 7A protects the core path: define → upload → preview → confirm → undo.

## Decisions (agreed)
| Topic | Decision |
|---|---|
| Tool | Python `pytest-playwright` as a dev dependency. Chromium only, headless. `--headed` to watch. |
| Where | `tests/e2e/`, marked `e2e`. Plain `uv run pytest` skips them; run with `uv run pytest -m e2e`. |
| Server + DB | `pytest-django` `live_server` on the throw-away `test_<DB_NAME>` Postgres DB. After each test the `co_*` schemas are dropped so data never leaks between tests. |
| Company | A helper clicks the real "pick company" dropdown (ACME by default). |
| Sample files | Written in code into pytest's `tmp_path` (small CSVs). No committed data files. |
| On failure | Screenshot + trace saved to `test-results/` (added to `.gitignore`). |
| Locators | By role / label / visible text (what the user sees). No changes to templates. |

## Build steps
1. Add `pytest-playwright`; run `playwright install chromium`; register the `e2e` marker and skip it by default in `pyproject.toml`.
2. `tests/e2e/conftest.py`: `live_server` setup, schema clean-up, `pick_company(page, "acme")` helper, `write_csv(tmp_path, ...)` helper.
3. Test 1 — full journey: define "Chart of Accounts" from a sample CSV → upload a 3-row CSV → map columns → preview says 3 new → Confirm → Data tab shows 3 rows.
4. Test 2 — undo: after test 1's upload, Undo → the Data tab is empty again.
5. Test 3 — broken link: Sales linked to Chart of Accounts; upload a row for account `4010` that does not exist → page says "account 4010 is not in Chart of Accounts", and there is no way to Confirm.
6. Run: `uv run pytest` (still 178, e2e skipped) and `uv run pytest -m e2e` (3 pass). Run `/code-review`. Update "Current phase" in `FinData/CLAUDE.md`.

## Done when
- 178 existing tests unchanged and green; 3 new browser tests green.
- A failing browser test leaves a screenshot and a trace.
- Phase B (company isolation, HTMX search/delete) and Phase C (responsive, tooltips, axe) are NOT in this phase.

## Open assumptions (will adjust if the screens differ)
- Exact button and message wording is read from the templates when writing the tests.
- If a screen has no stable text to find (e.g. an icon-only button), I will report it and ask before adding a `data-testid`.
