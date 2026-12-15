# Phase 36 plan: Easier follow-ups (one-table allotting, Save all, Set a column, uploader rights)

**Status: done** (`tests/test_follow_ups.py`, `tests/e2e/test_follow_ups_journey.py`). Phase 35 plan: `docs/plan-phase-35.md`. Phase 34 (follow-ups): `docs/plan-phase-34.md`.

## Context
Feedback on Phase 34 follow-ups:
1. The Allot page's "1. Filter the rows" box is confusing. People want one table with its own filters (Advanced filter too), then tick and allot, or save that filter as a rule.
2. Typing values row by row is slow. People want **Save all**, and **Set a column** for many ticked rows, like Edit rows.
3. The person who uploads the list should also be able to fill in the follow-up values.

## Agreed decisions
| Topic | Decision |
|---|---|
| Allot page | No separate filter box. The table's own filters (column filters, Advanced filter AND / OR, Find box) pick the rows. Then tick → **Allot to**, or **Save as rule** |
| What a rule saves | The table's current filter, Find box included ("what you see is what the rule takes"). Example: Area is Pune OR Nashik, and Amount > 50,000 → Ravi |
| Rule columns | The report's own columns only. A filter on Allotted to or a follow-up column greys out **Save as rule**, with a tooltip. It can still be used to tick and allot by hand |
| Old rules | Converted once to the new shape. A rule that can't be converted exactly keeps working as before and is marked "Please re-save this rule" |
| Save all | Button at the top and bottom of the follow-up table. Only changed rows are sent. Good rows are saved; rows with a mistake stay red, with the message ("Saved 12 rows · 1 needs fixing"). The per-row Save stays. Leaving the page with unsaved typing asks first |
| Set a column | Ticks, "Tick all N rows that match your filter" and the **Set a column…** dialog, reused from Edit rows. Saves **at once** after a confirm ("Set Remarks on 40 rows?"). Each row's change goes into its History. Rows you can't edit are skipped and counted ("38 set, 2 skipped: not yours") |
| Uploader | Whoever uploaded the **latest date's** file (all of them, if that date came from two files). An automatic API or server pull gives nobody extra rights |
| Uploader rights | Sees **All** rows of the latest date and can type values, Save all, Set a column and press Looks right. No allotting and no rules (managers only). "My follow-ups" lists the report for them |

## How it is built
**Model** (`findata/models.py` + migration):
- `AllotRule.table_filter` (text): the table's filter as a query string (column filters, advanced rules, Find). The old `filters` stays only for rules that couldn't be converted.
- Old rules are converted the first time their report's rules are read (`convert_old_rules`, safer than a data migration that would need today's code): `in` → Advanced "is" (one value: AND with the rest; several values: OR, and then it must be the only Advanced rule), `range` → the column's range, `contains` → the column's text box, `empty` / `not_empty` → Advanced "is blank" / "is not blank". `not_in` (and anything else with no exact match) is left as is, still runs, and is flagged. Note: Advanced "is" ignores capitals, the old "is one of" did not.

**`findata/follow_ups.py`:**
- `rule_rows(dataset, rule, day)`: builds the follow-up table (`DataTable`) from `table_filter`, so a rule matches exactly the rows the screen showed. `apply_rules` turns each rule's filtered rows into its WHERE, keeping the existing "first rule wins, hand-allotted rows left alone" UPDATE. Old-shape rules still use `rule_where`.
- `rule_columns_ok(table)`: refuses a filter that uses Allotted to or a follow-up column.
- `uploaders(dataset, day)`: the `Upload.user` names of the confirmed uploads that loaded that date (blank names dropped).
- `can_edit_row(row, person, manager, uploader)`: managers, the row's person, or an uploader of the latest date.
- `save_rows(dataset, rows, …)`: Save all; each row goes through the existing `save_row` checks. Returns saved / errors per row.
- `set_column(dataset, keys, column, value, …)`: one value on many rows in one transaction, logged per row, skipping rows the person can't edit.

**`findata/follow_up_views.py`:**
- Allot page: the filter box and `allotFilters()` script are removed. `filter_builder=True`; the "Only not allotted" link becomes an Allotted to = blank filter. Save as rule posts `table.filter_query`. "Allot all N matching" uses the same table filter (like `_picked_keys` in [edit_views.py:44](../findata/edit_views.py#L44)).
- Follow-up page: tick column, the Set-a-column dialog (shared partial taken out of [edit_table.html](../findata/templates/findata/partials/edit_table.html), so Edit rows and follow-ups use one copy), Save all. The uploader gets the **All** view.
- New URLs: `follow_up_save_all`, `follow_up_set`.

**Templates:** `follow_up_allot.html`, `allot_actions.html`, `follow_up_table.html` (custom table with tick column, like `edit_table.html`), `follow_up_row.html` (tick box; inputs marked "changed" on typing). Tooltips on every new button.

## Verification
- `tests/test_follow_ups.py`, new tests:
  - A rule saved from the table filter (column filter, Advanced OR, Find) allots the same rows on the next date.
  - A filter on Allotted to or a follow-up column can't be saved as a rule, but can be ticked and allotted.
  - Old rules are converted; a `not_in` rule keeps running and is flagged.
  - Save all: good rows saved, bad rows reported, nothing else touched.
  - Set a column: ticked rows and all matching, logged per row, other people's rows skipped for an executive, the 10,000-row cap.
  - Uploader: can edit every row of the latest date they uploaded, not after someone else uploads a newer date, can't allot. An API pull gives no rights.
- Browser test: allot with the Advanced filter → Save as rule → next date's upload allots the same rows. Then tick 3 rows → Set a column → Save all.
- Full suite, ruff, `manage.py check`, then `/code-review`. Update `CLAUDE.md` "Current phase", `docs/project.md` roadmap and `docs/plan.md` status.
