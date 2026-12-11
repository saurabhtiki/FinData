# Phase 27 plan: 📊 Dashboards follow-ups (bigger files, a house style, linked queries)

**Status: done.** There are 18 new tests in `tests/test_dashboards.py` (46 in all). A new browser test (`tests/e2e/test_dashboards_journey.py`) saves a style, checks the kit's README, opens a linked table, filters it on the server and downloads its CSV. Phase 26 plan: `docs/plan-phase-26.md`. Making dashboards with the AI in the app moves to Phase 28.

## 1. Upload limit 10 MB → 50 MB
- `MAX_BYTES = 50 MB` in `findata/dashboards.py`. The upload message, the list page and the kit README already read the constant, so they all say 50 MB.
- Example: a 20 MB dashboard that is refused today uploads fine.

## 2. 🎨 Dashboard style (one per workspace)
A form on the Dashboards page ("🎨 Dashboard style"). What is saved there is written into `README-for-your-AI.md` in the kit, as a "House style" section the AI must follow.

| Group | Choices |
|---|---|
| Layout | Filter pane: left / top · can be hidden (Yes/No) · can be resized (Yes/No) |
| Look | Light/dark toggle (Yes/No) · default theme: light / dark / follow the computer |
| Tables | Search box on top (Yes/No) · Download CSV button (Yes/No) · filter on every column (Yes/No) · rows per page (10 / 25 / 50 / 100) |
| Numbers | Negatives in red (Yes/No) · number style: 1,00,000 (Indian) / 100,000 · currency symbol (e.g. ₹, blank = none) · decimals (0–4) |
| Extras | "Last updated" date (Yes/No) · company name in the header (Yes/No) · logo (small image, see Q3) |
| Any other rules | Free text, up to 2,000 characters |

- Charts are left out on purpose: the AI picks them.
- Saved on the workspace (`dashboard_style`, a JSON field, migration 0023). Empty = the AI's own choices, as today.
- Example: tick "Filter pane: left, resizable" and "Negatives in red"; the kit's README then says
  "Put the filters in a pane on the left that the user can drag wider or narrower" and "Show negative amounts in red".
- Later (not now): presets reused across workspaces, live preview.

## 3. Linked queries for big tables (100,000+ rows)
Today every query's rows are copied into the page (up to 50,000). New: a query block can be **linked**; its rows are fetched only when the page asks, a page at a time, with the filters passed in.

```html
<script type="text/findata-sql" name="invoices" mode="linked">
  SELECT "Date", "Customer", "Amount" FROM "Sales"
  WHERE ($year IS NULL OR year("Date") = $year)
</script>
```
```js
const page = await FINDATA.query("invoices", {year: 2025}, {offset: 0, limit: 100, sort: "Amount", desc: true});
// page = {columns, rows (100), total: 412530}
FINDATA.downloadCsv("invoices", {year: 2025});   // every row, as a CSV file
```
- Example: "sales per month" on 5,00,000 rows returns ~12 rows; the invoice table shows 100 at a time.
- **Safety stays the same.** The frame still has no network. It sends a message to the FinData page around it; that page asks the server. The server only runs a query **saved with the dashboard** (checked at upload), and filter values are **bound** as `$year`, never pasted into the SQL. Values may be text, numbers, true/false, empty, or a list of these. Sort must be one of the result's columns.
- A `$value` the page doesn't send is empty (NULL), so `($year IS NULL OR …)` means "no filter".
- Pages: at most 1,000 rows per call. Each call has the same time limit as Ask AI.
- "Load rows" stays the default for small tables. The kit's schema shows each table's row count, and the README says: **a table with more than 50,000 rows → use a linked query for its detail table and for totals that change with filters.**
- Trade-off: each filter change is a small trip to the server (well under a second for most queries), instead of loading everything up front.

## What we agreed (grill-me)
- **Q1** Offline snapshot: a linked query keeps its first 100 rows without filters, plus a red note: "Filters, more rows and full CSV downloads work only inside FinData".
- **Q2** Full CSV: up to 10,00,000 rows. When it is cut, the file name says so: `invoices-first-1000000-of-4000000.csv`.
- **Q3** Logo: PNG, JPG or SVG, up to 200 KB. The kit has `logo.png` and `logo-data-url.txt`.
- **Q4** Linked queries are for tables of more than 50,000 rows.
- **Q5** Up to 1,000 rows per call.
- **Q6** This is Phase 27. AI-made dashboards move to Phase 28.

## Built
- `dashboards.py`: `MAX_BYTES`; `mode="linked"` in `parse_queries`; `check` binds NULL for every `$value`; `refresh` skips linked queries; `run_linked(store, query, values, offset, limit, sort, desc)`; `csv_rows`; style → README text; row counts in the schema.
- `dashboard_views.py`: `…/dashboards/<id>/query/` (POST, JSON) and `…/dashboards/<id>/csv/` (POST, file); style form view.
- Frame: a small `FINDATA.query` / `FINDATA.downloadCsv` script added to the page. Open page: a listener that only answers messages from its own frame.
- Templates: style form (`workspace_dashboard_style.html`, `partials/style_field.html`: Yes/No are switches), README "House style" and "Big tables: linked queries" sections, example dashboard uses a linked detail table (with ← Previous / Next →) when the first table is big.
- `findata/dashboard_style.py`: the form, the logo check (the file's first bytes, not its name) and `rules()` (the choices as plain sentences). The style page also shows "What your AI is told now".

## Known limits
- If a dashboard's own script sends its frame to another web address, that page could ask for this dashboard's linked queries too. It is still sandboxed and can't read anything else. This is the same limit as Phase 26. Only people who can already see the data can upload a dashboard.

## Tests
- 50 MB: 20 MB passes, 51 MB refused with "the limit is 50 MB".
- Style: save, reload, wrong values refused with a message; README contains the chosen rules; empty style → no section.
- Linked: upload accepted with `$values`; query runs with values bound, paging, sort; unknown name / not linked / bad sort / bad value refused; another company's dashboard → 404; SQL injection in a value stays a value; CSV has all rows.
- Browser journey: open a dashboard with a linked table, change a filter, next page, CSV download.
