# Phase 25 plan: Ask AI suggestions and notes for the AI

**Status: done.** 43 tests in `tests/test_ask_ai.py` (8 new); the browser journey (`tests/e2e/test_ask_ai_journey.py`) clicks a suggestion and saves notes. Grill-me Q1–Q4 agreed. Phase 24 plan: `docs/plan-phase-24.md`.

## What the user asked for
1. The example questions in an empty chat were fixed ("Which customer had the highest sales?") and often did not fit the workspace.
2. A "system prompt" for the AI in that chat.

## What we agreed (grill-me)
- **Q1 Suggestions from the workspace's own tables**, no AI call (instant, free, work before a key is set). From the first table with a number column:
  - "Top 5 Customer by total Amount" (a text column and a number column)
  - "Chart of total Amount by month" (only with a date column)
  - "How many rows are in Sales?"
  With several tables the name is added: "… in Bills". The question box's placeholder is the first suggestion.
- **Q2 📝 Notes for the AI, saved with the workspace** (`Workspace.ai_notes`, migration 0021), so everyone asking about it uses the same notes. E.g. "Amounts are in ₹ lakhs. The financial year starts on 1 April."
- **Q3 Anyone who can ask can edit them**, up to 2,000 characters. They are added *after* the built-in rules ("the rules above always come first"), and the SQL guard still blocks any change, so notes can't make the AI write. The text of the notes is never logged, only that they were saved.
- **Q4 One step.**

## Built
- `ask.suggestions(store)`, `ask.NOTES` (added to the system prompt when notes exist, for the query and the explanation), `ask(..., notes=)`.
- `POST workspaces/<id>/ask/notes/` (`ask_views.workspace_ask_notes`): saves and answers the box with "Saved."; too long → refused, the text stays in the box.
- Page: **📝 Notes for the AI** button (with an "on" badge when there are notes, updated on Save) opens a dialog (`partials/ask_notes.html`) with a character count.
- Review fixes: a line break counts as one character (the browser sends two); suggestions are worked out once per version read, from the first 1,000 rows, by column position; the notes show who last changed them (`Workspace.ai_notes_by`), since anyone who may ask may edit them; "Saved." hides once the text is edited again; the empty-question message no longer names columns the workspace may not have.
