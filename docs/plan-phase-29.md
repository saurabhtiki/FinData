# Phase 29 plan: Make and fine-tune a dashboard with the AI in the app

**Status: done** (steps 1 and 2; 26 tests in `tests/test_dashboard_ai.py`, browser test `tests/e2e/test_dashboard_ai_journey.py`). Phase 28 plan: `docs/plan-phase-28.md`. Dashboards so far: `plan-phase-26.md`, `plan-phase-27.md`.

Build notes (step 1): `findata/dashboard_ai.py` (drafts, background job, prompt, changes, check, Undo) and `findata/dashboard_ai_views.py` (URLs under `workspaces/<id>/dashboards/ai/`). The AI answers in JSON: `{"note", "name", "html"}` for a whole page, `{"note", "changes": [{"find", "replace"}]}` for a change, or `{"question"}` (JSON works with every provider, Gemini included). The prompt is the kit's README + schema + notes + example, so the AI in the app and the kit never drift apart (`dashboards.kit_context`). The logo is never sent to the AI: the page gets it as `window.FINDATA_INFO.logo`. A dashboard answer may be up to 16,000 tokens (a whole page fits without streaming) and waits up to 5 minutes; a cut-off answer is `providers.AiCutOff`. The draft lives in the browser's Ask AI store of the workspace (gone on logout / restart), at most 5 per workspace. The preview frame and its linked queries reuse the dashboard frame and the message bridge (`partials/dashboard_bridge.html`). Step 2: **✨ Fine-tune** on each row and **✨ Fine-tune with AI** on the open dashboard (both post `dashboard=<id>` to `ai/new/`). Every rendered dashboard tells its script errors to the page around it (`dashboards.ERRORS_SCRIPT`, at most 5, no line numbers); only the AI page listens and shows them with **🔧 Ask AI to fix**, which sends them as one normal request. Starter ideas: `dashboard_ai.ideas` (from column types, like Ask AI's suggestions, kept per version).

## The idea
On a workspace's 📊 Dashboards page, click **✨ Make with AI** and type what you want:
*"Monthly sales with a Region filter and the top 10 customers"*. The AI writes a normal FinData
dashboard (HTML + named SQL, the same format as an uploaded one). The app checks it and shows it
next to the chat. Then fine-tune in plain words: *"make the bars green"*, *"add a pie of sales by
product"*. Happy with it → **💾 Save**.

## What already exists (reuse, don't rebuild)
- AI providers, `chat()`, Test connection (`transform/ai/providers.py`); the shared AI setup per browser (`SharedAi`).
- Ask AI's ⚙ Settings, suggestions from columns (Phase 25), 📝 Notes for the AI, "retry once".
- Dashboards: `parse_queries`, `check` (with "Did you mean"), `refresh`, `render`, locked frame, linked queries, kit README + example, 🎨 Dashboard style (`dashboards.py`, `dashboard_style.py`).
- `Dashboard.source` already has `"ai"` ("Made with AI").

## What we agreed (grill-me)
- **Q1 Two ways in**: **✨ Make with AI** on the Dashboards page (new), and **✨ Fine-tune with AI** on every dashboard row (uploaded ones too).
- **Q2 Screen**: chat on the left, live preview on the right (same locked frame, real data), reloaded after each AI answer.
- **Q3 What the AI gets**: what the kit has: tables, columns, row counts, column descriptions, relationships, 🎨 style, 📝 Notes for the AI, the kit's rules and example. **No data rows**, unless you tick **"Send 5 sample rows per table"** (off by default).
- **Q4 Fine-tuning**: the first make is a whole page. After that the AI sends only the changes ("find this → replace with this"). If a change can't be applied, the app asks once for the whole page.
- **Q5 Waiting**: the AI works in the background. Screen shows "✨ Working… 0:45" with **Cancel**, checking every 2 seconds.
- **Q6 Draft**: AI changes go into a draft in memory. Nobody else sees them until **💾 Save**.
  New → Save asks a name (AI suggests one). Existing → **Save** (same name) or **Save as new**.
  **↶ Undo** steps back one AI change (up to 20). Draft is lost on logout / restart.
- **Q7 Saved by someone else meanwhile**: "Priya changed this dashboard at 3:10 PM after you started. **Save over it** / **Save as new**."
- **Q8 Checks**: every AI page goes through the upload check. A bad query → the AI gets the error, **one retry**.
  A script error in the preview → red note + **🔧 Ask AI to fix** (a click, never an automatic loop).
- **Q9 Memory**: the AI gets the current page + your last 10 requests in this draft (text only, not old pages).
- **Q10 Dashboard model**: ⚙ Settings (on Ask AI and Dashboards) gets **"Model for dashboards: Same as Ask AI ▾"**, same model list, memory only like the key.
- **Q11 Limits**: dashboard calls wait up to 5 minutes and may give a longer answer than Ask AI.
  Cut off anyway → "The dashboard got too big for one answer. Ask for fewer things at a time."
- **Q12 Starter ideas**: the empty chat shows 3–4 ideas from your own columns, e.g. "Sales by month with a Region filter".
- **Q13 Two steps** (below).
- Same as Phase 26: anyone who can open the workspace can make, fine-tune and save dashboards. Saved from the AI → source "Made with AI".

## Steps (one commit each)
- **Step 1**: ✨ Make with AI page (chat + preview), background job with Cancel, whole-page make,
  change-only fine-tuning with whole-page fallback, check + one retry, draft with ↶ Undo, 💾 Save / Save as new
  (with the "changed meanwhile" warning), sample-rows tick, dashboard model in ⚙ Settings, longer wait / answer.
- **Step 2**: ✨ Fine-tune with AI on existing dashboards, 🔧 Ask AI to fix (preview script errors),
  starter ideas, docs (`project.md`, user guide), browser test, `/code-review` fixes.

## Tests
- Fake AI provider: the prompt has names, types, descriptions, relationships, style, notes; **no rows** unless ticked (then 5 per table).
- Make: AI page → checked → preview shows real data; bad query → one retry → plain message; cut-off answer → message.
- Fine-tune: changes applied; a change that doesn't match → whole page asked once; Undo goes back; 21st change drops the oldest undo.
- Save: new name (taken name refused), Save over, Save as new, "changed meanwhile" warning; others don't see the draft.
- Background job: Working… then done; Cancel stops it; another company's workspace → 404.
- Settings: dashboard model used for dashboards, Ask AI model for Ask AI; key never in logs or page HTML.
- Browser test: make a dashboard, fine-tune it once, Undo, Save, open it from the list.
- Whole existing suite still passes.

## Not in this phase
The AI seeing a screenshot of the page; saved chats; dashboards across several workspaces.
