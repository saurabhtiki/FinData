# Phase 45: pick one of the saved AI models in the AI bar

Status: **Done 2026-12-22.** Agreed with CoinERP (its `docs/my-keys-plan.md`, Phase 2, decisions 4, 5, 8-11).

## Goal
A host can keep several AI models per person (CoinERP: My keys). FinData's AI bar (Transform with AI, Ask AI on
rules, Ask, dashboards) shows them in a drop-down, so a person can use another one for a while.

## Built
- Hook `AI_CHOICES`: request -> `[{"id", "label", "provider", "default"}]`, names only, never keys. Models of a
  provider that is off here (`AI_PROVIDERS`) are left out; a failing hook gives no drop-down (logged).
- The pick is kept in the browser session (`company.AI_CHOICE_KEY`) until log out and goes to `AI_SETTINGS` as
  `choice="12"`; the host answers with that model, or its default when it is gone, plus `"choice"`. Without a
  pick the hook is called as before (`hook(request)`), so Phase 43 hosts keep working.
- View `ai_choose` (`/transform/ai/choose/`). Picking the default drops the pick (back to following the host).
- The drop-down shows only with the saved setup in use (a key typed in this session wins) and 2 or more models.
- A pick the host no longer has: the default is used and the bar says "The model you picked is gone, so your
  default is used." once.
- Fix: the AI box on a New rule / Ask / dashboard page now shows the saved setup before any Transform upload
  (`ai_dialog` makes the store, as `ai_test` already did).
- Tests: `tests/test_phase45.py`.
