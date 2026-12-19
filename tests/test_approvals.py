"""Phase 32: approvals on selected findings (hooks APPROVAL_ROUTE, REQUEST_APPROVAL)."""

import pytest
from django.core.exceptions import ValidationError

from findata import approvals
from findata.models import Finding, RuleRun
from findata.rules import engine

from .test_rule_autorun import CHART_CSV, FIXED_CSV, NEGATIVE_BALANCE, make_rule
from .test_upload import confirm, send

pytestmark = pytest.mark.django_db

LINK = "/approvals/9/"
CHANGED_CSV = "Account Code,Account Name,Group,Opening Balance\nA1,Cash,Assets,-200\n"


@pytest.fixture(autouse=True)
def upload_folder(settings, tmp_path):
    settings.FINDATA = {**settings.FINDATA, "UPLOAD_DIR": str(tmp_path)}


@pytest.fixture
def host(settings):
    """A host that takes approvals: records what it was sent; `refuse` makes it say no."""
    sent = {"requests": [], "refuse": ""}

    def request_approval(request, approval):
        if sent["refuse"]:
            raise ValidationError(sent["refuse"])
        sent["requests"].append(approval)
        return LINK

    settings.FINDATA = {
        **settings.FINDATA,
        "REQUEST_APPROVAL": request_approval,
        "APPROVAL_ROUTE": lambda request: {"flow": ["Accounts head", "CFO"]},
    }
    return sent


@pytest.fixture
def broken(acme, chart):
    """A rule with one open error (A1, balance -100)."""
    rule = make_rule(chart, NEGATIVE_BALANCE)
    confirm(acme, send(acme, chart, CHART_CSV)[0])
    return rule


def page(client, rule, status="open"):
    return client.get(f"/findata/{rule.dataset_id}/rules/{rule.id}/?show={status}")


def send_for_approval(client, rule, ids=None, reason="Festival offer", approvers=(), split=False):
    ids = [item.id for item in rule.findings.all()] if ids is None else ids
    post = {"findings": ids, "reason": reason, "approvers": list(approvers)}
    if split:
        post["split"] = "1"
    return client.post(f"/findata/{rule.dataset_id}/rules/{rule.id}/approval/", post, follow=True)


def only(rule):
    return rule.findings.get()


def errors_open(rule):
    return engine.open_counts(rule.dataset)["error"]


def test_without_the_hook_there_is_no_button_and_nothing_can_be_sent(acme, broken):
    assert "Send for approval" not in page(acme, broken).content.decode()
    response = send_for_approval(acme, broken)
    assert "send rows for approval here" in response.content.decode()
    assert only(broken).approval == ""


def test_the_page_shows_tick_boxes_and_the_flow(acme, broken, host):
    text = page(acme, broken).content.decode()
    assert "Send for approval" in text and 'name="finding_tick"' in text
    assert "Accounts head → CFO" in text
    assert 'name="finding_tick"' not in page(acme, broken, "cleared").content.decode()


def test_people_picker_when_there_is_no_flow(acme, broken, host, settings):
    settings.FINDATA = {
        **settings.FINDATA,
        "APPROVAL_ROUTE": lambda request: {"people": [(7, "Amit Shah")]},
    }
    text = page(acme, broken).content.decode()
    assert "pick who approves" in text and "Amit Shah" in text


def test_sending_marks_findings_waiting_and_they_still_count(acme, broken, host):
    response = send_for_approval(acme, broken, approvers=["7", ""])
    assert "Sent 1 row for approval" in response.content.decode()
    (approval,) = host["requests"]
    assert approval["rule"] == "Negative balance" and approval["reason"] == "Festival offer"
    assert approval["approvers"] == ["7"] and approval["company"] == "acme"
    assert approval["findings"][0]["row_key"] == only(broken).row_key
    assert approval["link"].endswith("show%3Dwaiting")
    item = only(broken)
    assert (item.approval, item.approval_link) == (Finding.WAITING, LINK)
    assert item.approved_row == item.row_data and item.approval_reason == "Festival offer"
    assert errors_open(broken) == 1  # waiting still counts
    assert "Waiting" in page(acme, broken, "waiting").content.decode()


@pytest.mark.parametrize(
    ("reason", "ids", "expected"),
    [
        ("  ", None, "Write the reason"),
        ("Fine", [], "Tick at least one row"),
    ],
)
def test_send_needs_a_reason_and_ticked_rows(acme, broken, host, reason, ids, expected):
    assert expected in send_for_approval(acme, broken, ids, reason).content.decode()
    assert host["requests"] == [] and only(broken).approval == ""


def test_too_many_rows_are_refused(acme, broken, host, monkeypatch):
    monkeypatch.setattr(approvals, "MAX_SEND", 0)
    assert "At most 0 rows" in send_for_approval(acme, broken).content.decode()


def test_a_row_cannot_be_sent_twice(acme, broken, host):
    send_for_approval(acme, broken)
    response = send_for_approval(acme, broken)
    assert "sent or fixed meanwhile" in response.content.decode()
    assert len(host["requests"]) == 1


def test_a_refusing_host_leaves_the_rows_open(acme, broken, host):
    host["refuse"] = "No approval flow is set up for this app in Acme. Ask your admin."
    assert "No approval flow is set up" in send_for_approval(acme, broken).content.decode()
    assert only(broken).approval == ""


def test_approved_rows_leave_the_counts(acme, broken, host):
    send_for_approval(acme, broken)
    item = only(broken)
    assert approvals.record_decision("acme", [item.id], "approved", "Amit", "OK", LINK) == 1
    item.refresh_from_db()
    assert item.approval == Finding.APPROVED and item.approval_note == "Approved by Amit: OK"
    assert errors_open(broken) == 0
    assert "Approved by Amit: OK" in page(acme, broken, "approved").content.decode()
    assert f'value="{item.id}" x-model="ticked"' not in page(acme, broken).content.decode()


@pytest.mark.parametrize(
    ("outcome", "note"),
    [
        ("rejected", "Rejected by Amit: get the credit note"),
        ("returned", "Returned by Amit: get the credit note"),
        ("withdrawn", "Withdrawn by Amit: get the credit note"),
    ],
)
def test_other_outcomes_put_the_rows_back_open(acme, broken, host, outcome, note):
    send_for_approval(acme, broken)
    approvals.record_decision(
        "acme", [only(broken).id], outcome, "Amit", "get the credit note", LINK
    )
    item = only(broken)
    assert (item.approval, item.approval_note) == ("", note)
    assert errors_open(broken) == 1
    send_for_approval(acme, broken, reason="Credit note attached")  # can go again
    assert only(broken).approval == Finding.WAITING


def test_a_decision_only_touches_its_own_request(acme, broken, host):
    send_for_approval(acme, broken)
    item = only(broken)
    assert approvals.record_decision("acme", [item.id], "approved", "Amit", "", "/other/") == 0
    assert approvals.record_decision("other", [item.id], "approved", "Amit", "", LINK) == 0
    with pytest.raises(ValueError, match="Unknown approval outcome"):
        approvals.record_decision("acme", [item.id], "maybe", "Amit", "", LINK)
    assert only(broken).approval == Finding.WAITING


def test_a_changed_row_drops_the_approval_and_counts_as_new(acme, chart, broken, host):
    send_for_approval(acme, broken)
    approvals.record_decision("acme", [only(broken).id], "approved", "Amit", "", LINK)
    confirm(acme, send(acme, chart, CHART_CSV)[0])  # same values: still approved
    assert only(broken).approval == Finding.APPROVED
    confirm(acme, send(acme, chart, CHANGED_CSV)[0])  # -100 becomes -200
    item = only(broken)
    assert (item.approval, item.approval_note) == ("", "Approval dropped: the row changed.")
    assert errors_open(broken) == 1
    assert RuleRun.objects.filter(rule=broken).latest("id").opened == 1  # told as a new error


def test_a_row_fixed_then_broken_again_loses_its_approval(acme, chart, broken, host):
    send_for_approval(acme, broken)
    approvals.record_decision("acme", [only(broken).id], "approved", "Amit", "", LINK)
    confirm(acme, send(acme, chart, FIXED_CSV)[0])
    assert only(broken).status == Finding.CLEARED
    confirm(acme, send(acme, chart, CHART_CSV)[0])
    item = only(broken)
    assert item.status == Finding.OPEN and item.approval == ""
    assert item.approval_note == "Approval dropped: the row was fixed and broke again."


def test_a_row_that_changed_while_waiting_is_not_approved(acme, chart, broken, host):
    send_for_approval(acme, broken)
    confirm(acme, send(acme, chart, CHANGED_CSV)[0])
    assert only(broken).approval == Finding.WAITING  # still waiting
    approvals.record_decision("acme", [only(broken).id], "approved", "Amit", "OK", LINK)
    item = only(broken)
    assert item.approval == ""
    assert item.approval_note.endswith("Approval dropped: the row changed while it waited.")


def test_changing_the_rules_check_drops_its_approvals(acme, broken, host):
    send_for_approval(acme, broken)
    approvals.record_decision("acme", [only(broken).id], "approved", "Amit", "", LINK)
    post = {
        "source": "sql",
        "rule_id": broken.id,
        "name": broken.name,
        "kind": "error",
        "sql": NEGATIVE_BALANCE + " AND 1 = 1",
    }
    acme.post(f"/findata/{broken.dataset_id}/rules/new/save/", post)
    item = only(broken)
    assert (item.approval, item.approval_note) == (
        "",
        "Approval dropped: the rule's check was changed.",
    )


def test_saving_the_rule_unchanged_keeps_approvals(acme, broken, host):
    send_for_approval(acme, broken)
    approvals.record_decision("acme", [only(broken).id], "approved", "Amit", "", LINK)
    post = {
        "source": "sql",
        "rule_id": broken.id,
        "name": "Renamed",
        "kind": "error",
        "sql": broken.sql,
    }
    acme.post(f"/findata/{broken.dataset_id}/rules/new/save/", post)
    assert only(broken).approval == Finding.APPROVED


def test_a_crashing_host_gives_a_clear_message(acme, broken, host, settings):
    def broken_hook(request, approval):
        raise ConnectionError("approval service down")

    settings.FINDATA = {**settings.FINDATA, "REQUEST_APPROVAL": broken_hook}
    assert "could not be created" in send_for_approval(acme, broken).content.decode()
    assert only(broken).approval == ""


def test_a_too_long_link_from_the_host_is_refused(acme, broken, host, settings):
    settings.FINDATA = {**settings.FINDATA, "REQUEST_APPROVAL": lambda request, approval: "/" * 501}
    assert "link is too long" in send_for_approval(acme, broken).content.decode()
    assert only(broken).approval == ""


def test_long_remarks_are_cut_to_fit(acme, broken, host):
    send_for_approval(acme, broken)
    approvals.record_decision("acme", [only(broken).id], "rejected", "Amit", "x" * 900, LINK)
    item = only(broken)
    assert item.approval == "" and len(item.approval_note) <= 500


def test_a_row_fixed_while_waiting_is_not_approved(acme, chart, broken, host):
    send_for_approval(acme, broken)
    confirm(acme, send(acme, chart, FIXED_CSV)[0])
    approvals.record_decision("acme", [only(broken).id], "approved", "Amit", "OK", LINK)
    item = only(broken)
    assert (item.status, item.approval) == (Finding.CLEARED, "")
    assert item.approval_note == "Approved by Amit: OK. Not kept: the row was fixed meanwhile."


def test_unreadable_ticked_rows_get_their_own_message(acme, broken, host):
    response = send_for_approval(acme, broken, ids=["abc"])
    assert "were not understood" in response.content.decode()


# ---------- Phase 40: one request per row ----------

TWO_BAD_CSV = (
    "Account Code,Account Name,Group,Opening Balance\nA1,Cash,Assets,-100\nA2,Bank,Assets,-50\n"
)


@pytest.fixture
def two_broken(acme, chart):
    """A rule with two open errors (A1 and A2)."""
    rule = make_rule(chart, NEGATIVE_BALANCE)
    confirm(acme, send(acme, chart, TWO_BAD_CSV)[0])
    assert rule.findings.count() == 2
    return rule


def per_row_host(settings, sent):
    """A host that makes one request per row and answers {finding id: link}."""

    def request_approval(request, approval):
        sent.append(approval)
        return {item["id"]: f"/approvals/{item['id']}/" for item in approval["findings"]}

    settings.FINDATA = {**settings.FINDATA, "REQUEST_APPROVAL": request_approval}


def test_the_send_box_offers_one_request_per_row(acme, broken, host):
    text = page(acme, broken).content.decode()
    assert "One request for all rows" in text and "One request per row" in text
    assert 'name="split" value="0" class="radio radio-sm" checked' in text  # all rows by default


def test_a_normal_send_says_split_false(acme, broken, host):
    send_for_approval(acme, broken)
    assert host["requests"][0]["split"] is False


def test_each_row_keeps_its_own_link_and_decision(acme, two_broken, settings):
    sent = []
    per_row_host(settings, sent)
    response = send_for_approval(acme, two_broken, split=True)
    assert "Sent 2 rows for approval, one request each" in response.content.decode()
    assert sent[0]["split"] is True
    first, second = two_broken.findings.order_by("row_key")
    assert first.approval_link == f"/approvals/{first.id}/"
    assert second.approval_link == f"/approvals/{second.id}/"
    approvals.record_decision("acme", [first.id], "approved", "Amit", "", first.approval_link)
    approvals.record_decision("acme", [second.id], "rejected", "Amit", "no", second.approval_link)
    first.refresh_from_db()
    second.refresh_from_db()
    assert (first.approval, second.approval) == (Finding.APPROVED, "")


def test_a_host_giving_one_link_still_works_for_a_split_send(acme, two_broken, host):
    send_for_approval(acme, two_broken, split=True)
    assert {item.approval_link for item in two_broken.findings.all()} == {LINK}


def test_a_split_send_is_limited(acme, two_broken, host, monkeypatch):
    monkeypatch.setattr(approvals, "MAX_SPLIT", 1)
    text = send_for_approval(acme, two_broken, split=True).content.decode()
    assert "At most 1 rows when each row gets its own request" in text
    assert host["requests"] == []
    assert (
        "Sent 2 rows" in send_for_approval(acme, two_broken).content.decode()
    )  # one request is fine


@pytest.mark.parametrize(
    "make_answer",
    [
        lambda ids: {ids[0]: LINK},  # the second row got no request
        lambda ids: {"abc": LINK},
        lambda ids: dict.fromkeys(ids, "/" * 501),
    ],
    ids=["a row without a link", "keys that are not ids", "a too long link"],
)
def test_a_bad_answer_for_a_split_send_sends_nothing(acme, two_broken, settings, make_answer):
    answer = make_answer(list(two_broken.findings.values_list("id", flat=True)))
    settings.FINDATA = {**settings.FINDATA, "REQUEST_APPROVAL": lambda request, approval: answer}
    assert (
        "could not be created" in send_for_approval(acme, two_broken, split=True).content.decode()
    )
    assert set(two_broken.findings.values_list("approval", flat=True)) == {""}
