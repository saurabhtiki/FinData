# Phase 32 plan: Approvals on selected errors and flags

**Status: done** (FinData: `tests/test_approvals.py`; CoinErp: `apps/findata_link/tests/test_approvals.py`
on PostgreSQL). Phase 31 plan: `docs/plan-phase-31.md`.

Build notes: the rule page's tab is `?show=` (not `?status=`, which the table reads as a filter on the
Status column). CoinErp core got two small, optional record hooks: `submit` takes the app from
`access_app_code()`, and "Approval needed" adds the record's `approval_message_text()` (the reason and the
first 10 rows) to the email / Telegram; the request history keeps line breaks. The picker lists every
active person with a role in the company (so a CFO without FinData can approve), minus the sender. A
waiting request whose rule check changes stays open in CoinErp; its decision no longer touches FinData.

## The idea
Some findings are fine for a reason, e.g. *"Big discount"* flags on a festival offer. You tick them on
the rule's page, write the reason and click **Send for approval**. CoinErp's approval flow takes it from
there. Once approved, they leave the error / flag counts and show who approved them and why.

Example: Ravi ticks 15 *Big discount* flags on Sales, writes "Festival offer, scheme FO-24" and sends.
Amit (accounts head) approves in CoinErp. In FinData the 15 rows move to **Approved** and show
*"Approved by Amit: OK as per scheme"*. Next week one discount changes from 40% to 45%: that row goes
back to **Open** with *"Approval dropped: row changed"*.

Without CoinErp (the `demo/` project) the hook isn't set, so there are no tick boxes and no button.

## What we agreed (grill-me)
- **Q10** Approved = out of the counts and no more messages; stays visible under *Approved*. Reopened
  if the row changes.
- **Q11** Rejected: stays open with *"Rejected by Amit: get the credit note"*; can be sent again.
- **Q12** Approvers: the company's FinData flow, or picked people in order if there is no flow.
- **Q13** Many findings in one request; approved or rejected together.
- **Q14** Standalone: no button (hook not set).
- **Q21** CoinErp gets one new table: one record per request (company, rule, findings, reason, copy of
  the rows). Each send is a new record, so a rejected finding can go again.
- **Q22** One-line change in CoinErp core: the approval engine asks the record for its app name
  (`access_app_code()`), so the record counts as *findata*. Other apps behave as now.
- **Q23** CoinErp tells FinData when a request ends; each finding stores state, sender, reason,
  decider, remarks, request link and the row copy at approval.
- **Q24** Tabs: **Open · Waiting · Approved · Cleared**. Waiting still counts and can't be sent twice;
  Approved leaves the counts. The findings CSV gets the approval column.
- **Q25** Returned or withdrawn in CoinErp → back to Open with a note (*"Returned by Amit: add the
  scheme number"*). No withdraw button in FinData; the Waiting note links to the request.
- **Q26** Who sends: anyone who can upload to that company. Nobody approves their own request.
- **Q27** One rule per request, up to 500 rows.
- **Q28** Send box: **Reason** (required) and **Goes to**: the flow's steps, or a people picker if
  there is no flow. FinData gets this through one new hook.
- **Q29** The CoinErp message and request page show the first 10 rows (key, message, amount) and
  attach a CSV of all rows; people with FinData access also get **Open in FinData**.
- **Q30** The approval is dropped when: a value in the row copy changes at the next run; the finding
  clears and later breaks again; or the rule's check is edited. Note *"Approval dropped: …"*; an error
  dropped this way is sent as a new error (Phase 31 messages).
- **Q31** Not covered: Transform-table checks (findings not saved). Approvals never change data.

## Build

### A. FinData
1. **Finding fields** (migration), next to `status` (open / cleared, unchanged meaning "is the row
   broken"):
   - `approval`: "" / `waiting` / `approved` (rejected, returned, withdrawn and dropped go back to "").
   - `approval_note` (e.g. *"Rejected by Amit: get the credit note"*), `approval_link` (the request),
     `approval_by`, `approval_reason`, `approval_at`, `approved_row` (row copy at approval).
2. **Counts**: `engine.open_counts`, the rules list's `open_count` and the run's `opened` leave out
   `approval = approved`. Waiting still counts.
3. **Dropping an approval** in `engine` while updating findings: a changed `row_data` versus
   `approved_row`, or cleared → open, sets `approval=""` with the note and counts it as newly opened
   (so Phase 31 sends it). `rule_save` drops all approvals of a rule when its check (SQL / settings)
   changes.
4. **Hooks** (`conf.py`, default `None`):
   - `APPROVAL_ROUTE(request)` → `{"flow": ["Accounts head", "CFO"]}` or
     `{"people": [(id, name), …]}` for the send box.
   - `REQUEST_APPROVAL(request, rule, findings, reason, approvers)` → the request link, or raises
     `ValidationError` with a user-facing message.
5. **Public function** `findata.approvals.record_decision(company_key, finding_ids, outcome, by,
   remarks, link)`: the host calls it when the request ends; it updates only findings still `waiting`
   on that link. Outcomes: approved / rejected / returned / withdrawn.
6. **Rule page** (`rule_detail`): tabs Open · Waiting · Approved · Cleared; when `REQUEST_APPROVAL` is
   set and the user can upload, a tick box per row (row template per the datatable rules) and
   **Send for approval (n)** opening a DaisyUI modal (reason, goes to / people picker in order).
   Approval column with the note and request link; tooltips on the button and states. Max 500, only
   open findings with no approval.
7. **Demo**: no hooks (button hidden). Tests in `tests/test_approvals.py`.

### B. CoinErp (`apps/findata_link`)
1. **Model** `FindingApproval(ApprovableMixin, BaseModel)`: company, rule id / name, dataset name,
   finding ids, reason, rows (JSON, first copy), `access_app_code()` → "findata",
   `__str__` = *"Sales · Big discount: 15 rows"*, `get_absolute_url` → FinData's rule page (Waiting
   tab) through `/findata/open/`, `approval_message_files` → a CSV of all rows.
2. **Core one-liner**: `core.approvals.services.submit` uses `type(record).access_app_code()` instead
   of `record._meta.app_label`.
3. **Hooks**: `approval_route` (active FinData flow of the company → step names; else people with
   FinData in that company, minus the sender) and `request_approval` (create the record, call
   `submit`, return the request page link).
4. **Listener**: `post_save` on `ApprovalRequest` for app *findata*; when its status becomes approved /
   rejected / returned / withdrawn, calls `record_decision` after the commit.
5. **Message text**: the first 10 rows (key, message, amount) in the approval message and request
   page.
6. Tests on PostgreSQL in `apps/findata_link/tests/`, including the full loop: send → approve →
   finding out of the counts → row changes → back to open.

## Done when
- Ticking findings and sending creates a CoinErp approval; approving, rejecting, returning and
  withdrawing each update FinData's findings as agreed.
- Approved findings leave the counts; a changed row, a re-broken row or an edited check drops the
  approval with a note.
- Standalone shows no tick boxes or button. Both test suites pass; `/code-review` run.
