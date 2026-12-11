# Phase 26 plan: 📊 Dashboards of a workspace (shared engine + your own HTML)

**Status: done.** There are 28 tests in `tests/test_dashboards.py`. The browser journey (`tests/e2e/test_dashboards_journey.py`) downloads the kit, uploads the kit's own example, opens it (the chart is drawn and the filter works), clicks Refresh and downloads the snapshot. Phase 25 plan: `docs/plan-phase-25.md`.

## What the user asked for
Dashboards after Ask AI, made in one of two ways:
1. Generate them with the AI in the app, then fine-tune by chatting.
2. Download the data and descriptions, let your own AI agent build the HTML, then upload it.

After that, pick a dashboard and refresh its data. Both are wanted. Option 2 is built first because it is easier (this phase). Option 1 is Phase 27.

## The idea: HTML + named SQL; the server runs it
The page never opens the DuckDB file. It carries its own queries:
```html
<script type="text/findata-sql" name="sales_by_month">
  SELECT "Month", SUM("Amount") AS "Total" FROM "Sales" GROUP BY 1 ORDER BY 1
</script>
```
When it is opened, the server runs them and adds
`window.FINDATA = {"sales_by_month": {"columns": [...], "rows": [{...}], "total": 12, "cut": false}}`
plus Chart.js. The page draws from those rows. Twelve months means 12 rows, not the whole table.

## What we agreed (suggestions + grill-me)
- The kit has sample rows only, never the full data file. When a table has no rows, it gets 20 FAKE rows built from the column types.
- A dashboard is visible to everyone who can open the workspace. Anyone of them can add, replace, rename or delete, and the last change shows who made it.
- Phase 27 adds AI settings: one shared key, an optional separate Dashboard model, and ⚙ Settings on both screens.
- **Q1** The queries run every time the dashboard is opened, plus a 🔄 Refresh button.
- **Q2** The data is the current version, after the steps (the same as Ask AI).
- **Q3** The dashboard runs in a locked frame with no internet; Chart.js is built in. Outside links only give a warning at upload.
- **Q4** If a query is bad, the upload is refused and nothing is saved. Limit 10 MB. Replacing keeps the name.
- **Q5** Each query keeps at most 50,000 rows, with "showing 50,000 of 72,300 rows" when cut.
- **Q6** The kit has `schema.md`, `sample/<table>.csv`, `README-for-your-AI.md` and `example-dashboard.html`.
- **Q7** A 📊 Dashboards button on each workspace row (and on Ask AI). The list page has Download kit and Upload, and each dashboard has Open / ⬇ HTML / Replace / Rename / Delete.
- **Q8** If a query breaks later, the page still opens, with a red note naming the query. The other queries still work.

## Built
- `Dashboard` model (migration 0022): workspace, name (unique per workspace, any case), html, queries, source, created/changed by and at.
- `findata/dashboards.py`:
  - `parse_queries`, `outside_links`.
  - `check`: SQL guard + `LIMIT 0`, with "Did you mean" for a table or column.
  - `refresh` and `render`: Chart.js and FINDATA go first in `<head>`. The JSON escapes `<`, so the data can't close the script early.
  - `kit_zip` and `example_html`: the example is built from the first table: a group filter, Rows and Total cards, a bar chart with click-to-filter, and a detail table.
  - Rows come from `ask.chat_store` as it is.
- `findata/dashboard_views.py` + 8 URLs under `workspaces/<id>/dashboards/`. The frame response has `Content-Security-Policy: sandbox allow-scripts allow-downloads; default-src 'none'; …` and `X-Frame-Options: SAMEORIGIN`; the `<iframe sandbox>` has no same-origin.
- Templates: `workspace_dashboards.html`, `workspace_dashboard.html`, `partials/dashboard_row.html`, `partials/dashboards_table.html` (django-datatable), `partials/dashboard_problem.html`, and `dashboard_kit/` (schema, README, example).

## Review fixes
- `<meta charset="utf-8">` comes first in the added part, so a downloaded snapshot shows ₹ and names correctly.
- The added scripts skip a `<head>` that appears inside a comment or a script. The red notes are drawn by a script, not spliced into the page.
- Each page has a budget: 120 s and 200,000 rows across all its queries. The queries left over are noted as "not run".
- A name taken at the same moment shows a message, not an error page. Kit sample files never overwrite each other. The list doesn't load the HTML. A bad "replace" value shows a message.
- The example's detail query reads all rows (up to 50,000), so drill-down works, and it says when rows were cut.

## Known limits
- The frame cannot load anything from the web, but a page's script could still send the frame itself to another address. The page only holds this workspace's query results, which the people uploading it can already see.
