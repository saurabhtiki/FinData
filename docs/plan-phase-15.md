# Phase 15 plan: merge data-core and transform-data into FinData

**Status: done.** Changes made while building: Transform keeps its own URL line (`path("transform/", include("findata.transform.urls"))`), since Django can't put it at `/transform/` from inside `findata.urls`; the core and transform test helpers stay in `tests/core/conftest.py` and `tests/transform/conftest.py` (transform's tests get their own settings there); core has 195 tests, transform 1,194.
Phase 14 plan: `docs/plan-phase-14.md`. Phase 16 plan: `docs/plan.md`.

## Context
FinData installs two outside packages from GitHub:
- **data-core** (~3,300 lines): loads CSV / Excel / JSON, formulas, database and API fetch.
- **transform-data** (~13,700 lines): the Transform screens, the step engine, AI, recipes.

My Insights (the only other user) is retired, so FinData becomes the single owner.
Goal: FinData installs with no data-core and no transform-data. One repo, one test run.

Example of the change: `from data_core.loading import load_file` becomes `from findata.core.loading import load_file`.

## Decisions agreed with the user
1. Code goes inside the package: `findata/core/` (was `data_core`) and `findata/transform/` (was `transform_data`).
2. One Django app. A project adds only `"findata"` and one URL line. Transform screens stay at `/transform/`.
3. Move everything as-is. No code is deleted in this phase (trimming = a later phase).
4. Every Transform screen, including AI, keeps working.
5. Move all tests: `tests/core/` and `tests/transform/`. One `pytest` run covers all.
6. Clean copy, no git history. Old repos stay on GitHub with a "moved into FinData" line in their README.
7. Two steps, tests green after each, one commit after each.

## Choices I made (say if you want any changed)
- **Setting names stay** `DATA_CORE` and `TRANSFORM_DATA`, and the URL namespace stays `transform_data`. Fewer things break for the demo and for any host.
- **Template folder stays** `transform_data/...` (now at `findata/templates/transform_data/`), so the existing `{% include "transform_data/partials/..." %}` lines work unchanged.
- **Template tags**: `transform_data` tag library moves into `findata/templatetags/`, same name, so `{% load transform_data %}` still works.
- **Startup hook**: Transform's logout hook (frees a user's memory on logout) moves into `FinDataConfig.ready()` in `findata/apps.py`.
- **Engine folder** `findata/transform/engine/` keeps its own style: ruff skips it, as it does today.
- **Dependencies**: add what the two packages needed: `duckdb`, `python-calamine`, `psutil`, `pandas>=3.0` (transform's stricter limit wins), `fsspec`, `numpy`, `xlsxwriter`. Keep the `mysql` extra.
- No database migrations: neither package has models.

## Steps

### Step 1: data-core into `findata/core/`
- Copy `data_core/*.py` to `findata/core/`. Copy its tests to `tests/core/`, with its `conftest.py` helpers (`csv_bytes`, `excel_bytes`, `core_settings`) merged into FinData's conftest.
- Replace `data_core` with `findata.core` everywhere: FinData code, tests, docs.
- Remove the `data-core` dependency and its `[tool.uv.sources]` line from `pyproject.toml`. Add its libraries. Run `uv sync`.
- Check: all 191 core tests + 340 FinData tests pass. The transform tests are not moved yet, and transform-data from GitHub still needs data-core, so it is also re-pointed by the next step.
  - To keep Step 1 testable, `transform-data` stays installed for now and is patched to call `findata.core` through a small, temporary `data_core` alias. The alias is deleted in Step 2.
- Commit.

### Step 2: transform-data into `findata/transform/`
- Copy `transform_data/` (python, `engine/`, `ai/`, templates, templatetags, urls) into `findata/transform/` and the template / tag locations above.
- Replace `transform_data` with `findata.transform` in imports. Keep names in templates, URL namespace and settings (see above).
- Merge `urls.py` into FinData's URLs so `include("findata.urls")` also serves `/transform/`. Remove the separate `transform_data` entries from `demo/settings/base.py`, `demo/urls.py`, README.
- Copy its tests to `tests/transform/` (and `tests/transform/engine/`), merge conftest fixtures.
- Delete the temporary alias from Step 1. Remove `transform-data` from `pyproject.toml`.
- Tailwind: change `tools/tailwind.input.css` to scan `findata/transform/**` and `findata/templates` instead of the `.venv/.../transform_data` paths. Rebuild the CSS (`tools/build_css.ps1`) and check the pages look the same.
- Check: all ~1,171 transform tests + all FinData tests pass.
- Commit.

### Step 3: tidy up
- `uv.lock` has no `data-core` or `transform-data` entries left (`grep` shows none).
- Run the 14 e2e tests.
- Quick manual check in the demo: upload a file, open Transform, add a step, download, recipe open / return.
- Update docs: README install section, `docs/project.md` (one line), FinData `CLAUDE.md` (Current phase, and the "File loading comes from ../data-core" line).
- Add "moved into FinData (Phase 15)" to the README of `data-core` and `transform-data`. Their CLAUDE.md files get the same note.
- Run `/code-review` and check the output against the coding conventions.

## Tests (the proof nothing was lost)
- Test counts before: core 191, transform ~1,171, FinData 340 + 14 e2e.
- After: the same tests all pass. Total should be about 1,700 normal + 14 e2e. Any drop in count must be explained.
- `rg "data_core|transform-data|data-core"` in FinData (outside `docs/plan-phase-*.md` history) returns nothing, except the kept setting names `DATA_CORE` and template folder name.

## Risks
- **Template name clash**: both apps have a `base.html`. Transform's is `transform_data/base.html` (a namespaced folder), so it should not clash. Check at Step 2.
- **Tests that patch module paths** as strings (for example `"data_core.store.something"`) won't fail on import, only at run time. The test run catches them.
- **Very long single commit** is avoided by the per-step commits.

## Out of scope
- Deleting unused code, renaming settings or URL names, any new feature.
