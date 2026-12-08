# Phase 19 plan: Reconcile two tables (Transform data)

**Status: planned, waiting for go-ahead.** Phase 18 plan: `docs/plan-phase-18.md`.

## Context
A separate Streamlit app (`TikitarAi/utils/recon_core_reco.py`) matches two files on key columns
and compares amounts (e.g. Books vs GSTR-2B: IGST, CGST, SGST). Its screens are clumsy and the
"Replace values" list must be uploaded as an Excel file. This phase brings the same logic into
Transform data as a normal step, with a better form. Nothing else on Transform changes.

## Decisions agreed with the user
1. **A new step "Reconcile two tables"** in the step picker, Combine group (next to "Join two tables").
   Saved in the recipe like any step, so it runs again on the next upload.
2. **Form**
   - Left table, Right table.
   - **Key columns**: pairs (Left column ↔ Right column), "+ Add pair". E.g. `Invoice No ↔ Inv Number`.
   - **Columns to reconcile**: pairs, "+ Add pair". Name is automatic: `IGST-IGST`.
   - **Method**: *Total per key* (add up per key, compare totals) or *Row by row* (match single rows
     one-to-one, top to bottom, first fit).
   - **Tolerance**: default **0**. A difference within ± tolerance counts as matched.
   - **Replace values**: a small table on the form (Replace | Replace with, "+ Add row", 🗑).
     Not case sensitive, applied top to bottom, blank "Replace with" removes the text.
     E.g. `PVT LTD` → blank makes `ABC Pvt Ltd` match `ABC`.
   - **Special characters**: "Ignore all special characters and spaces" ON by default, with a
     "But keep these:" box (empty). "Ignore upper/lower case" ON by default.
     E.g. `Inv-12`, `INV 12`, `inv/12` all become `INV12`.
   - Replace values and special characters clean the **key columns only**, on **both** sides,
     and change only the Match key. Original values are never changed.
   - Every box has a tooltip.
3. **Result: one table**, rows of both sides stacked:
   - **Side** (Left / Right) first; every column kept apart with a prefix: `L: Amount`,
     `R: Amount`. A Left row has its `L:` columns filled and its `R:` columns blank (and the
     other way round). The Excel Rec-L / Unrec-L sheets show only Left columns, with their
     own names (no prefix); the same for Right.
   - Added columns: **Row no.** (position in its own table, 1 = first row), **Match key**, and per
     pair `IGST-IGST Status` (**Matched / Unmatched**) and `IGST-IGST Difference`. Row by row also
     adds `IGST-IGST Matched row` (Row no. on the other side).
   - Rows whose keys are all blank are **kept** as Unmatched with key `(blank)`, plus a note
     "3 rows have no key", so totals tie to the source totals.
   - Warnings: a reconcile column with text values ("IGST has 12 text values like 'N/A'"), and one
     key with many rows on both sides.
4. **Summary card** per pair under the step's result, laid out like the user's image: title left,
   "Reconciliation method: Sum Value" top right; lines Total Left, Total Right, Difference
   (Left − Right), Reconciled Left / Right, Unreconciled Left / Right (**Right shown negative**),
   Matching tolerance. A tooltip on each line.
5. **"Download reconciliation"** button on the step: per pair a Summary sheet (title in A1,
   "Reconciliation Method" in C1, value in D1, **no method row at the bottom**), then Rec-L, Rec-R,
   Unrec-L, Unrec-R sheets. The normal Transform Download still works and includes the result table.
6. Ask AI on Transform does **not** build Reconcile steps in this phase.

## Steps (commit after each, tests with each)
1. **Engine + form**: `findata/transform/engine/ops_reconcile.py` (key cleaning: replace values,
   special characters, case; Total per key and Row by row; the result table with `L:` / `R:`
   columns; the summary; warnings). Register the step; two new row boxes (column pairs from two
   tables, Replace rows), the special-characters toggle + "keep these" box, method, tolerance;
   checks before saving (at least one key pair and one reconcile pair, columns exist).
   Unit tests ported from the Streamlit logic (Inv-12 ↔ INV12, tolerance, blank keys, Right
   negative) and form tests.
2. **Summary + Excel + finish**: summary card(s) under the step result (tooltips, daisyUI look);
   "Download reconciliation" workbook in the agreed layout; one e2e journey (pick tables → pairs →
   replace row → run → summary → download); docs (`project.md` roadmap, user guide), `CLAUDE.md`
   current phase, `/code-review`.

## Not in this phase
- Ask AI making Reconcile steps.
- Uploading a Replace values file.
- Changes to Join, Lookup, Append or any other step.
