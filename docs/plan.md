# Phase 30 plan: Filter company data before loading

**Status: done** (step 1: 37 tests in `tests/test_company_filters.py`; step 2: 31 in
`tests/test_company_filters_step2.py` + browser test `tests/e2e/test_company_filters_journey.py`).
Phase 29 plan: `docs/plan-phase-29.md`.

Build notes (step 2): relative dates are ops `last` (values `["12", "months"]`, boxes `:number` / `:unit`)
and `this_fy`; `company_data.date_span(name, item, today)` turns them into dates on every read
(`FY_START_MONTH` = 4). Optional host hooks `filter_values` (top `MAX_VALUES` = 200, NULL and "" both
"(empty)", search any case) and `count`, served by `transform_data:company_values` (JSON) and
`company_count` (HTML, `?dataset=`; the count line has its own `hx-target="this"`, else it inherits the
form's). A host without them: values typed one per line, no count.

Build notes (step 1): the filters are `company_data.read_filters` (form → `[{"column", "op", "values"}]`),
`OPS` / `OPS_BY_KIND` (date columns: from – to, empty; yes/no: is one of, empty), `filter_words` / `filters_text`.
The host's `datasets()` gives each dataset's `columns` (that turns ＋ Filter rows on) and `read(..., filters=…)`
builds the WHERE in `transform_company._filter_where` (values parsed by `values`, sent as parameters; `contains`
escapes % and _; "is not one of" keeps blank rows unless (empty) is listed; a date-and-time column's "to" date
counts the whole day in the site's time zone). `rules.sources.where_of` joins it with the As-of dates for both the
count and the read. Typed values in step 1: one per line; (empty) already works when typed.

## The idea
In a workspace, **🏢 Company data**: tick *Sales*, click **＋ Filter rows**, pick
*Region is one of North, West*, then Load. Only those rows leave Postgres (a `WHERE` in the
database), not all 3 million rows to be filtered later in Transform. Faster, less memory, and
big datasets that are refused today ("more than 5,00,000 rows") can load once filtered.

## Why (what happens today)
- `transform_company.read()` → `rules.sources._read_rows()` reads **every row** of the dataset
  (only "Dates to bring" adds a `WHERE`), and `_checked_count()` refuses on the **whole** dataset's rows.
- "Advanced: write your own SELECT" (`transform_company.query()`) also copies each whole dataset
  into DuckDB first, then runs the SELECT there. It is not faster.

## What we agreed (grill-me)
- **Q1 Where**: under each ticked dataset (next to "Table name") a **＋ Filter rows** link; each line is
  `[Column ▾] [condition ▾] [values]`.
- **Q2 Conditions**: **is one of**, **is not one of**, **from – to** (numbers, dates; one end may be blank),
  **contains** (text), **is empty / is not empty**.
- **Q3** All lines must match (AND). OR on one column = "is one of". At most 5 lines per dataset.
- **Q4 Values**: for is one of / is not one of, a searchable list of the column's real values with counts
  (the 200 most common, e.g. "North (12,400)"); a value not listed can still be typed.
- **Q5 Kept in the recipe**: the filters are saved in the table's source; ⟳ Update data and recipe runs
  apply them again. Label `company: Sales (2 filters)`, hover shows them in words.
- **Q6 Limit counts filtered rows**: the row limit (DB_MAX_ROWS) checks rows *after* the filters.
  Too many → "Sales has 2,10,000 rows with these filters, more than 1,00,000. Add a filter."
- **Q7 Live count**: "≈ 21,200 rows will load" under the filters, updated as they change.
- **Q8** Works together with "Dates to bring" (both apply).
- **Q9** No editing filters after loading: load again under the same name to change them.
- **Q10** The SELECT box stays as it is; add a tip "For big datasets, use ＋ Filter rows first: it's faster."
- **Q11 Relative dates**: a date column also offers **in the last [N] [days / months / years]** and
  **this financial year** (April–March), worked out again on every ⟳ Update data.
- **Q12** contains ignores case; is one of is exact.
- **Q13** The value list includes **(empty)**.
- **Q14 Filter column gone later**: ⟳ Update data stops: "Sales: the filter on Region can't run, that
  column is gone. Load Sales again with new filters." Never quietly brings all rows.
- **Q15** "Pick the dataset to use as X" (replacing a missing recipe table): no filters, none carried over.
- **Q16** Ask AI and the Dashboards AI get one line per filtered table:
  *"Sales holds only rows where Region is one of North, West."*

## How (build notes)
- Filters are kept as data, never as SQL text: `[{"column": "Region", "op": "in", "values": ["North", "West"]}]`
  in the source (`company_data.source_of(..., filters=...)`), column by its label.
- The host maps labels → stored columns (`_labels`), and builds the `WHERE` with
  `psycopg.sql.Identifier` + `%s` parameters (no typed value ever goes into the SQL text).
  `_read_rows` gets an optional extra `WHERE` beside `days`; the count uses the same `WHERE`.
- New optional host hooks (like `query`): `filter_values(request, name, column, search)` and
  `count(request, name, dates, filters)`. A host without them → no value list / no live count; typing still works.
- Checked on the server too: known column, known condition, condition fits the column type, ≤ 5 lines,
  values parse as the column's type (plain message per line, e.g. "Amount: “abc” is not a number.").

## Steps (one commit each)
- **Step 1**: ＋ Filter rows lines (typed values), all conditions except relative dates, `WHERE` in Postgres,
  limit after filtering (Q6), saved in the recipe and re-run on ⟳ Update data, label + hover, Q14 message,
  Q16 AI line.
- **Step 2**: searchable value list with counts and (empty), live row count, relative dates (Q11),
  SELECT-box tip, docs (`project.md`, user guide), browser test, `/code-review` fixes.

## Tests
- Each condition gives the right rows (text, number, date, empty); AND of several lines; with "Dates to bring".
- Only the filtered rows are read from Postgres (query has the `WHERE`; a 600,000-row dataset filtered to
  50,000 loads; filtered still too big → the "Add a filter" message).
- Bad input refused with a plain message: unknown column, wrong condition for the type, "abc" as a number, 6 lines.
  A value like `x' OR 1=1 --` is just a value (no rows, no error).
- Recipe: filters saved; ⟳ Update data brings new matching rows only; column gone → Q14 message, nothing loaded.
- Relative dates move with today's date; financial year April–March.
- Value list: top 200 with counts, (empty), search; live count matches what Load brings.
- Another company's dataset → refused; "use as X" picker has no filters.
- Ask AI / Dashboards AI prompt has the filter line.
- Browser test: tick Sales, filter Region is one of North, see the count, Load, ⟳ Update data.
- Whole existing suite still passes.

## Not in this phase
Changing filters after loading; OR between lines; filters on a linked dataset's column
(e.g. Sales where the Customer's city is Pune); running the SELECT box inside Postgres.
