# Phase 24 plan: Ask AI about a workspace (chat)

**Status: done.** Step 1: button, chat page, settings, text + table answers, "How was this calculated?", one retry. Step 2: charts, docs, browser test (`tests/e2e/test_ask_ai_journey.py`), review fixes. 35 tests in `tests/test_ask_ai.py`. Grill-me Q1–Q12 agreed (Q11: no, keep it simple).
Build notes (step 1): the chat has its own in-memory store per browser and workspace (session key `transform_data_store:ask<id>`), read from the current version's saved copy; the tables are DuckDB views over the frames, locked by the SQL guard. Two AI calls per question: write the query, then explain up to 50 rows (if the second fails, a plain row count is shown). `sqlguard.run` got `max_rows` (keeps 10,000, still counts all). Step 2: the AI adds `"chart": {"type", "x", "y": [...]}` next to `"sql"` (no separate `"show"`); `ask.chart_for` checks it against the result (columns exist, values are numbers, ≤ 500 points, pie ≤ 8 slices else sideways bars) and a misfit is shown as the table with a note. Chart.js 4.6.3 is in `findata/static/findata/vendor/` (ships with the app), drawn by `findata/static/findata/ask_chart.js` with a fixed colour-blind-checked palette and one value axis (combo bars + lines share it). Found in the browser test: Enter never sent the question (`.exact` is not an Alpine modifier), fixed. Phase 23 plan: `docs/plan-phase-23.md`. Phase 25 (suggestions, notes for the AI): `docs/plan.md`.

## What the user asked for
An **Ask AI** button on each workspace row (before Open / Rename / Delete). It opens a chat page
for that workspace. You type a question in plain words, the AI writes a read-only query, the app
runs it, and you get an answer as **text**, a **table** or a **chart**, with a
"How was this calculated?" link that shows the query.

Example: "Which customer had the highest sales in March?" →
*"Acme Ltd, ₹4,20,000 (18% of March sales)."* + a 1-row table + "How was this calculated?".

## What already exists (so we do not rebuild it)
- **AI providers** (`transform/ai/providers.py`): Claude, Gemini, OpenAI-compatible; list models
  (= "Test connection"); `chat()`; the key is never logged or shown in an error.
- **AI setup in memory** (`SharedAi`, one per browser): Transform and Errors & flags already share it.
- **SQL guard** (`rules/sqlguard.py`): one SELECT only, only the named tables, no files, time limit.
- **"Retry once"** pattern: `rules/ai.py` gives the AI the error and one more try.
- **10-message chat**: `AI_CHAT_MESSAGES = 10` in Transform.
- **Column descriptions + relationships** (Phase 22) are kept in each workspace version.
- **Opening a workspace read-only** (`open_workspace`), for people who can't edit.
- **django-datatable `RowsTable`** for rows held in memory (sort, search, pages, CSV).
- Not there yet: **Chart.js** (will be added as a local file in `static/vendor`, like htmx / Alpine).

## How it works (short)
1. Ask AI button → `workspaces/<id>/ask/` chat page (read access is enough).
2. The page opens the workspace's **current version** read-only, so the tables are the ones you see
   in Transform (after your steps).
3. What the AI is sent: table names, column names + types, your column descriptions, the
   relationships, and the last 10 chat messages. **No data rows** (see Q3 for the answer rows).
4. AI answers with one JSON: `{"sql", "chart": {"type", "x", "y"}}` (chart optional)
   or `{"question": "..."}` if your question is unclear.
5. The app checks the SQL with the guard and runs it on DuckDB (time limit). If it fails, the AI
   gets the error once and tries again; a second failure shows a plain message.
6. The answer appears: text, table (django-datatable), or chart (bar, horizontal bar, line, pie,
   scatter, combo bar + line), plus "How was this calculated?" (the SQL, folded).
7. ⚙ Settings on the page: provider, key, Test connection, model list. Key in memory only.

## Safety
- Read-only: only one SELECT, only this workspace's tables, through the SQL guard.
- The key is never saved, logged or shown. Plain messages, e.g. "Claude said the key is wrong.
  Click ⚙ Settings and paste it again." / "The query took longer than 30 seconds and was stopped."
- Errors are logged (without the key) before they are shown.

## Steps (one commit each)
- **Step 1**: button, chat page, settings, text + table answers, "How was this calculated?", retry once.
- **Step 2**: charts (Chart.js, 6 types), docs, browser test, review fixes.

## Tests (written and run with the build)
- Button shows for read-only people too; a user of another company → refused.
- Only names, types, descriptions and relationships go to the AI (fake provider records the prompt).
- Guard refuses UPDATE / DELETE / reading files / other tables; the AI's bad SQL → one retry → plain message.
- Text, table and chart answers; a chart naming a column that isn't in the result → shown as a table.
- 11th message drops the oldest; "New chat" clears it; key never in logs or the page HTML.
- Whole existing suite must still pass.

## Not in this phase
Saved chats per workspace; asking across several workspaces; the AI changing data or steps.

## Decisions (grill-me)
- **Q1 Tables**: the tables **after your steps** (as seen in Transform), not the raw loaded ones.
- **Q2 Version**: the **current version** only; page shows "Asking about: Bank recon · April".
- **Q3 Rows to AI**: never the tables; **up to 50 rows of each answer** so it can explain them.
  Small print on the page says so. No "Send sample rows" tick.
- **Q4 AI setup**: shared with Transform and Errors & flags (one per browser, memory only).
- **Q5 Chat life**: refresh keeps it; **New chat** clears it; gone on logout / restart / session
  timeout; one chat per workspace.
- **Q6 Limits**: table up to 10,000 rows (says "first 10,000 of 52,300"); chart up to 500 points
  (else a table + "try 'by month'"); query stops after 30 seconds.
- **Q7 Answer look**: always a short text line; then a table (more than 1 row or column) or a chart
  (AI's pick or when asked) with a "See the rows" link; "How was this calculated?" (folded SQL) on every answer.
- **Q8 Someone editing**: chat reads the last saved state; never takes the edit lock.
- **Q9 Steps**: as above.
- **Q10 No tables**: button greyed out, tooltip "Load a table first, then ask questions about it."
- **Q11 AI switched off by host**: no special handling; the button is always shown (keep it simple).
- **Q12 First visit, no AI set up**: ⚙ Settings opens by itself with "Pick your AI and paste its key
  to start. The key stays in memory only and is never saved."; question box disabled until a model is picked.
