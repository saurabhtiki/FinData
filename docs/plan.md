# FinData — Phase 7B: browser tests, company isolation + delete + search

No app code changes. Tests only. Nothing is built until the user confirms this plan.
Same rules as Phase 7A (see `docs/plan-phase-7a.md`): Chromium, `tests/e2e/`, `uv run pytest -m e2e`, helpers from `conftest.py`.

## Why
7A protects the upload journey. 7B protects three things users would notice at once if they broke:
one company seeing another's data, deleting the wrong thing, and the Data tab search.

## Decisions (agreed)
| Topic | Decision |
|---|---|
| Company isolation | ACME uploads Chart of Accounts (3 rows). Switch to Globex: dataset list is empty. Back to ACME: 3 rows still there. |
| Delete dataset | "Delete…" menu → popup. Cancel keeps the dataset; Delete removes it from the list. |
| Blocked delete | Chart of Accounts linked from Sales: menu shows "Delete (linked)", disabled, tooltip names Sales. |
| Search | Data tab (django-datatable) search: type "Cash" → only Cash; clear → all 3 rows. No list-page search exists, so none is tested. |
| File | New `tests/e2e/test_company_and_delete.py`, 4 tests. Reuses `conftest.py` helpers. |

## Build steps
1. Read the dataset list, menu, popup and Data tab templates for exact wording and selectors.
2. Add small helpers to `conftest.py` only if needed (e.g. open dataset menu).
3. Write the 4 tests.
4. Run `uv run pytest -m e2e` (7 pass) and `uv run pytest` (178 pass, 7 deselected); ruff.
5. `/code-review`, fix findings, update "Current phase" in `FinData/CLAUDE.md`.

## Done when
- 7 browser tests green, 178 normal tests unchanged.
- Phase C (responsive, tooltips, axe) is NOT in this phase.

## Open assumptions
- If a control has no stable text (icon-only), I report it and ask before adding a `data-testid`.
