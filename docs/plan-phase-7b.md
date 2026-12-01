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


# FinData — Upload: "Check rows" step and "odd cells" prompt (done)

Both were agreed with the user before building.

## Check rows (CSV / Excel)
New screen between upload and Match columns: preview of the first 20 / last 5 rows, "Which row has your headers?" and "How many bottom rows to skip?", per sheet for Excel. Saved on `Upload.header_rows` / `skip_bottoms`, passed to data-core `load_file`. Not remembered. JSON and SQLite skip it.

## Odd cells (N/A, -, nil in number / date / yes-no columns)
FinData reads files with `keep_text=True`, so data-core's `mixed` / `convert_column` do not apply. FinData checks cells against the dataset column types itself.
- After "Next: preview" on Match columns, `uploads.odd_values` lists odd cells per column with counts.
- Per column: blank, 0 (numbers only) or leave (rows refused, as before). Saved on `Upload.odd_choices`, used in `_convert_rows`. Not remembered.
- Required column + blank: still a row problem. Column more than half odd: no fix offered.
- Not covered: the pull / fetch-again shortcut that skips Match columns.

Tests: 216 normal + 7 e2e pass. `/code-review` run; findings fixed (odd choices reset when rows change, duplicate required-blank problem). Not fixed (nits): the file is read twice on submit; header row has no upper bound before data-core.
