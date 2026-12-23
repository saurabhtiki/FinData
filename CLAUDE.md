# FinData
Reusable Django add-on: define a per-company financial database (masters, transactions, periodic reports) in PostgreSQL, then keep it updated from uploads. Shared rules: `../CLAUDE.md`.
Scope: `docs/project.md`. Current plan: `docs/plan.md`. File loading is `findata/core`, the Transform screens are `findata/transform` (both merged in Phase 15).
Every phase: plan → grill-me questions → user confirms → build → test.

# Current phase
Pick-list on ordinary columns done (`DatasetColumn.choices` for any text column: checked in `values.convert`, so on screen and in uploads; saving a list is refused while saved rows hold other values).
Phase 45 done (hook `AI_CHOICES`: a drop-down of the person's saved models in the AI bar, kept until log out and sent to `AI_SETTINGS` as `choice`; view `ai_choose`; `docs/plan-phase-45.md`).
Phase 44 done (hook `ITEM_ACTIONS`: the host's buttons for a whole dataset / workspace, with an optional count, in the dataset header and the workspace bar: `actions.item_available`, tag `item_actions`, `partials/item_actions.html`).
Phase 43 done (badges grouped per action with a count + list, `ACTION_ICONS`; `Dataset` / `DbConnection.created_by`; hooks `CAN_CREATE_DATASETS`, `CAN_EDIT_DATASET`, `CAN_CREATE_CONNECTIONS`, `CAN_EDIT_CONNECTION` (fall back to `CAN_EDIT_DEFINITIONS`); a connection in use can't be deleted; `AI_SETTINGS`: the host's saved AI key, a session key wins).
Phase 39 done (`findata/access.py`: per-person View / Edit on each dataset and workspace via the ITEM_ACCESS hook; `docs/plan.md`).
Phase 38: (`findata/actions.py`: Actions ▾ sends ticked rows on Browse, Follow-ups and Findings to host apps, with 📌 badges; `docs/plan.md`).
