{% autoescape off %}# Build a FinData dashboard: rules for the AI

You are building **one HTML file**: a dashboard for the FinData workspace “{{ workspace }}”.
The user will upload it to FinData. Every time it is opened, FinData runs the SQL queries written in the
page and gives the rows to the page. The page never reads a database or a file itself.

Files in this kit:
- `schema.md`: the tables, their columns and types, row counts, what the columns mean, and how the tables relate.
- `sample/*.csv`: a few rows of each table, to show what the values look like. Do not paste them into the page.
- `example-dashboard.html`: a small dashboard that works. Copy its pattern.
{% if style %}
## House style: follow these rules

The people who use this workspace chose this look. Follow every rule; choose the charts yourself.

{% for rule in style %}- {{ rule }}
{% endfor %}{% endif %}
## 1. Write each query in its own block

```html
<script type="text/findata-sql" name="sales_by_month">
  SELECT strftime("Invoice date", '%Y-%m') AS "Month", SUM("Amount") AS "Total"
  FROM "Sales" GROUP BY 1 ORDER BY 1
</script>
```

- `name`: letters, digits and `_`, starting with a letter. Each name is used once.
- One DuckDB `SELECT` per block. Read only the tables in `schema.md`, by name in double quotes.
  Put column names in double quotes too. Nothing may be changed, and no files or web addresses may be read.
- Name every result column with `AS`, and give each column in one query its own name.
- Let SQL do the adding up (SUM, COUNT, GROUP BY). A query keeps at most {{ max_rows }} rows.
  Cards and charts need few rows. Only detail and drill-down tables need many.
- A query block is **loaded** (the default: its rows are in the page when it opens) or **linked**
  (`mode="linked"`: the page asks for it a page at a time; see section 3).
- If a query fails when the page is uploaded, FinData refuses the upload and names the query and the problem.

## 2. Read the rows from `window.FINDATA`

FinData adds this to the page before your own scripts run:

```js
window.FINDATA = {
  "sales_by_month": {
    "columns": ["Month", "Total"],
    "rows": [{"Month": "2026-01", "Total": 120000.5}, {"Month": "2026-02", "Total": 95000}],
    "total": 2,     // rows found
    "cut": false    // true when there were more than {{ max_rows }} rows
  }
};
window.FINDATA_INFO = {"dashboard": "…", "workspace": "…", "version": "…", "refreshed": "2026-03-31T10:15:00"};
```

- Numbers are numbers. Dates are text like `2026-03-31` (with a time: `2026-03-31T10:15:00`). Empty cells are `null`.
- A query that stopped working is left out of `FINDATA`, and FinData shows a red note about it.
  Your code must still work then: use `(FINDATA.name || {rows: []}).rows`.

## 3. Big tables: linked queries

**Use a linked query when the table has more than {{ linked_from }} rows** (see the row counts in
`schema.md`){% if big %}. In this workspace that is: {% for name in big %}“{{ name }}”{% if not forloop.last %}, {% endif %}{% endfor %}{% endif %}.
Use it for the detail table, and for any total or chart that must change when a filter changes.
Small tables, and totals that never change with the filters, stay as loaded queries.

```html
<script type="text/findata-sql" name="invoices" mode="linked">
  SELECT "Invoice date", "Customer", "Amount" FROM "Sales"
  WHERE ($year IS NULL OR year("Invoice date") = $year)
    AND ($regions IS NULL OR "Region" IN (SELECT unnest($regions)))
</script>
```
```js
// one page: {columns, rows, total (all rows that match), offset}
const page = await FINDATA.query("invoices", {year: 2025, regions: ["North", "South"]},
                                 {offset: 0, limit: 100, sort: "Amount", desc: true});
FINDATA.downloadCsv("invoices", {year: 2025});   // every matching row (up to {{ csv_rows }}), as a CSV file
```
- **Filters are `$values`.** Write `($name IS NULL OR …)`: a value the page doesn't send is empty,
  which means "no filter". Values may be text, a number, true/false, `null`, or a list of these.
  They are passed in safely; never build SQL text in JavaScript.
- **Pages:** `limit` is 1 to {{ max_page }} (default 100). `offset` skips rows. `sort` is one of the
  query's own columns; `desc: true` sorts largest first. Show "rows 1–100 of 4,12,530" and Next/Previous buttons.
- `FINDATA.query` returns a Promise: `await` it, and show "Loading…" meanwhile. If it fails
  (`catch`), show the error's message where the table would be.
- Each filter change is one small trip to the server: ask for one page, not everything.
- A linked query is not in `window.FINDATA`. Run it once when the page opens to fill the table.
- In a saved copy (⬇ Download HTML), `FINDATA.query` gives only the first 100 rows without filters,
  with `offline: true`. Show a note then; FinData adds a red one too.

## 4. What the page can use

- **Chart.js 4** is already loaded as `Chart`. Do not load it again.
- Plain HTML, CSS and JavaScript only, all inside the one file.
- **No internet:** the page runs in a locked frame. Scripts, styles, fonts and images from web addresses
  (CDNs, Google Fonts, Tailwind CDN, `fetch`) are blocked. Images must be inline (`data:` or SVG).
- Keep the file under {{ max_mb }} MB.

## 5. Good dashboard parts

- **Tabs** (e.g. Overview | Customers | Invoices), built with buttons that show and hide sections.
- **Filters** (dropdowns, date range, search), applied in JavaScript to the rows already in `FINDATA`,
  or passed as `$values` to a linked query.
- **Cards** (e.g. Total sales, Invoices, Average invoice), worked out from the rows.
- **Charts** with Chart.js: bar, line, pie, doughnut, combo.
- **Tables**, with sorting and paging done in JavaScript.
- **Drill-down:** clicking a bar or a row filters a detail table, e.g. click a region to see its invoices.
- Light and dark theme (`prefers-color-scheme`, or a toggle).
- A "Download" button that saves the page as it is: `new Blob([document.documentElement.outerHTML])`.

## 6. Check before you hand it over

- Every table and column name matches `schema.md` exactly, including upper and lower case and spaces.
- The page still loads when `window.FINDATA` is empty (show "No data").
- Every table of more than {{ linked_from }} rows is read with a linked query, a page at a time.
- Do not name a query `query` or `downloadCsv`.
{% endautoescape %}
