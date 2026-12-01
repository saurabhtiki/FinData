# Phase 8: New dataset "From a database" (saved connection or SQLite file)

**Status: built and tested** (229 normal + 8 e2e). How the build differs from the plan below:
- The review page has a **Key** tick-box per column, so a table with no primary key can still be created.
- Server: the password stays in the same form for "Show tables" and "Next: review". It is never
  shown again on a page or put in the session.
- Kind guess: a table that links out *and* has a date is a Transaction (Sales), and so is a
  table that links to a Transaction (Sales lines). Everything else is Master.
- The review page has **Leave out** per table. Links to a table that was left out become plain data, with a note.
- An empty table: every column is Text, its own key is kept, and a note says so.
- Postgres keys are read inside a savepoint, so a refusal there still lets the tables be read.

## Context
Today **New dataset** can only start from a CSV/Excel sample, a copy, or blank. Users often already
have the data in a database (e.g. `findb` on MySQL with 5 tables, or a `.db` SQLite file). They want
to tick one or more tables and get datasets **with their links already set**
(e.g. `sales.party_id → parties`).

Most of the parts are already there:
- Reading tables from a connection or SQLite file: `findata/db_source.py`, `data_core/databases.py`.
- Guessing column types and keys: `findata/sample.py` (`_guess`, `_suggest_key`).
- Real database links between datasets: `DatasetColumn.references` and `schema_builder.create_table`.

What's missing: reading primary keys and foreign keys from the database, a "From a database" card,
and a page that creates several datasets at once.

**Decisions (confirmed):**
1. Tick tables → **one review page** → one click creates them all. Fine-tune each later in the normal editor.
2. Column types are **guessed from about 1000 rows** (same as a sample file), not taken from the database's own types.
3. A link that can't be kept (its table isn't ticked, its table has a 2-column key, or it points to its own table)
   is **dropped with a note**. The column stays as plain text or number.
4. **Structure only**: no rows are loaded, but each dataset remembers its source, so **Pull again** fills it
   through the normal upload checks.

## Step 1: data-core (separate repo; push, then `uv lock --upgrade-package data-core` in FinData)
Why: data-core is the shared reader. Today it tells FinData only table and column names, so it also
needs to report each table's key and links. These changes only add things, so my-insights and the
current uploads are unaffected.
In `data_core/databases.py`:
- Add `Table.primary_key: list[str]` and `Table.links: list[Link]`, where
  `Link(columns, target_table, target_columns)`. Both default to empty, so existing callers don't break.
- Fill them in each reader's `tables()`:
  - Postgres: `pg_constraint` (types `p` and `f`).
  - MySQL: `information_schema.KEY_COLUMN_USAGE` (and `TABLE_CONSTRAINTS` for the PK).
  - SQLite: `PRAGMA table_info` (pk) and `PRAGMA foreign_key_list`.
- If the key lookup fails (for example, no rights), log it and leave the lists empty. Listing tables still works.

In `data_core/loading.py`:
- Add a public `load_rows(store, name, label, headers, rows) -> dataset`.
- It wraps the existing `write_raw` + `_build_dataset`, the same pattern as `json_loading.py:293`
  and `my-insights/db_loading.py:242`.
- This way FinData doesn't import private functions.

Tests go in data-core's `tests/test_databases.py`. Build a SQLite file with a PK, a FK, a 2-column PK and a self-link, then check what's read.

## Step 2: FinData service, new file `findata/db_define.py`
- `read_tables(reader, picked: list[str]) -> list[TableGuess]`:
  - For each ticked table, read about 1000 rows (stop early) and call `data_core.load_rows`.
  - Then reuse `sample._guess`. Small refactor: `_guess` becomes callable with any DataStore dataset.
- **Key:**
  - If the database's primary key exists, use it and mark those columns `is_key` and `required`.
  - Otherwise fall back to `sample._suggest_key`.
- **Links:** for each FK, keep it only if the target table is ticked and its key is exactly one column.
  Otherwise drop it with a note, e.g.
  `"sales.region_id links to regions, which wasn't ticked, so it was kept as plain text."`
  The column's type is set to match the target key, the same rule as `definition._check_link`.
- **Kind guess** (the user can change it on the review page):
  - A table that other ticked tables link to → Master.
  - A table that links to others and has a date column → Transaction.
  - Anything else → Master.
- `create_all(company_key, guesses, user)`:
  1. Inside `transaction.atomic()`, sort the tables so link targets come first. A loop between tables is
     refused with a message.
  2. For each table, build a payload → `definition.check()` → `definition.save()`. The target's new dataset id
     goes into `references`.
  3. Then `db_source._remember(dataset, connection_id_or_None, table, "")` so **Pull again** works.
  4. If any table fails, nothing is created, and the page shows which table and why
     (e.g. "Sales: a dataset with this name already exists").
- Passwords are never stored. The password is typed once on the pick step and is only used to read keys and sample rows.

## Step 3: Screens (HTMX + Alpine + DaisyUI; use the frontend-design, htmx and daisyui skills)
- `findata/templates/findata/new.html`: add a 4th card, **"From a database"**, with two tabs:
  - **Saved connection**: pick connection + password. The server card only shows when `ALLOW_DB_CONNECT` is on.
  - **SQLite file**: accepts `.db`, `.sqlite`, `.sqlite3`.
- **Tick tables page:** a list with checkboxes showing table name, row count and "links to …"
  (reuse the look of the `server_tables` partial).
- **Review page:** one card per table showing:
  - dataset name (editable) and kind (editable dropdown);
  - key, columns with their guessed types, and links kept;
  - yellow notes for links that were dropped.
  The guesses travel as hidden JSON, like the editor payload, so the database isn't read again.
  One **Create N datasets** button. Tooltips explain Kind, Key and dropped links.
- **SQLite file storage:** the file is saved to `UPLOAD_DIR/new_<random>.db` and its path is kept in the session.
  It is deleted after Create, or when it is more than a day old.
- New URLs in `findata/urls.py`:
  `new/database/`, `new/database/tables/`, `new/database/review/`, `new/database/create/`.
- Views go in `findata/db_views.py`. Reuse `_password_and_connection`, `db_source.server_for`, `limits()`,
  `open_sqlite`, and the `MAX_FILE_MB` check from `new_from_sample`.

## Tests (`tests/test_db_define.py` + 1 e2e)
Use a SQLite file `findb.db` with these tables:
- `parties` (PK id)
- `items` (PK code)
- `sales` (FK party_id→parties, a date)
- `sales_lines` (2-column PK, FK→sales and items)
- `accounts` (self-link parent_id)

Check that:
- Ticking all 5 creates 5 datasets with real Postgres FKs: sales→parties, and sales_lines→items.
- `sales_lines→sales` is kept only if `sales` has a one-column key.
- The self-link and the link to an unticked table are dropped with notes.
- Kinds are guessed correctly (parties = Master, sales = Transaction).
- After creating, `remembered_source` is set and **Pull again** loads rows.
- A name clash rolls everything back.
- A table with no PK falls back to the suggested key.
- The live server path is checked with the existing mocked-server test style in `tests/test_db_source.py`.

The e2e test (Playwright): New dataset → SQLite → tick 2 tables → review → create → see the link in the editor.

## Docs at the end
- `docs/project.md`: add "from a database" to *Defining a dataset* and the roadmap.
- `docs/plan.md`: this phase.
- `CLAUDE.md`: update the "Current phase" line.
- Run `/code-review`.

## Verification
- `uv run pytest` (all 216 + new tests pass).
- `uv run pytest -m e2e`.
- By hand: New dataset → From a database → SQLite tab → upload the test `findb.db` → tick all 5 →
  review shows 1 dropped self-link note → Create → open Sales in the editor and see
  "Links to: Parties" → Pull again loads rows.
