"""Approvals on selected findings (Phase 32), done by the host through two hooks.

Example: Ravi ticks 15 "Big discount" flags, writes "Festival offer" and sends them. FinData calls
REQUEST_APPROVAL; the host (CoinErp) runs its approval flow and, when it ends, calls
`record_decision`. Approved findings leave the counts until their row changes.

Hooks (FINDATA settings, both optional; without REQUEST_APPROVAL nothing can be sent):
- APPROVAL_ROUTE(request) -> {"flow": ["Accounts head", "CFO"]} when the company has a flow, or
  {"people": [(id, "Amit Shah"), ...]} to pick from, in order.
- REQUEST_APPROVAL(request, approval) -> link to the request in the host, or raises
  ValidationError with a message for the user. `approval` is a dict: company, dataset, dataset_id,
  rule, rule_id, kind, findings [{id, row_key, message, amount, row_data}], reason, approvers
  (picked ids, as text, in order), by, link (the rule's Waiting tab, through /findata/open/),
  split (Phase 40: True = the sender wants one request per row).
  With split the host may return {finding_id: link}, one link per row; one link for all still works.
"""

import logging

from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from . import access, notify
from .company import _hook, can_upload
from .models import Finding, Rule

logger = logging.getLogger(__name__)

MAX_SEND = 500  # findings in one request
MAX_SPLIT = 50  # findings in one send when each row gets its own request
NOTE_MAX = LINK_MAX = 500  # Finding.approval_note / approval_link lengths
APPROVED, REJECTED, RETURNED, WITHDRAWN = "approved", "rejected", "returned", "withdrawn"
OUTCOME_WORDS = {
    APPROVED: "Approved",
    REJECTED: "Rejected",
    RETURNED: "Returned",
    WITHDRAWN: "Withdrawn",
}


def is_on() -> bool:
    """True when the host can take approvals (the REQUEST_APPROVAL hook is set)."""
    return _hook("REQUEST_APPROVAL") is not None


def can_send(request, dataset_id: int | None = None) -> bool:
    """Approvals are on and the person may see this dataset (View is enough to send)."""
    if not is_on():
        return False
    if dataset_id is None:
        return can_upload(request)
    return access.can_view(request, access.DATASET, dataset_id)


def route(request) -> dict:
    """Where a request would go: {"flow": [step names]} or {"people": [(id, name)]}; {} unknown."""
    hook = _hook("APPROVAL_ROUTE")
    if hook is None:
        return {}
    try:
        return hook(request) or {}
    except Exception:  # the send box still opens; the host decides on send
        logger.exception("FINDATA APPROVAL_ROUTE failed")
        return {}


def _user(request) -> str:
    return request.user.get_username() if request.user.is_authenticated else ""


def _links(answer, findings) -> dict[int, str]:
    """The host's answer as {finding id: link}. One link (text) goes to every row; a dict must
    name every sent row. Raises ValidationError (logged) when it doesn't fit."""
    if isinstance(answer, dict):
        try:
            links = {int(key): str(value or "") for key, value in answer.items()}
        except (TypeError, ValueError):
            logger.error("REQUEST_APPROVAL gave links keyed by non-ids: %.200r", answer)
            links = {}
    else:
        links = {item.pk: str(answer or "") for item in findings}
    missing = [item.pk for item in findings if item.pk not in links]
    if missing:
        logger.error("REQUEST_APPROVAL gave no link for findings %s", missing[:10])
        raise ValidationError(
            "The approval request could not be created (some rows got no request). "
            "Tell your administrator."
        )
    too_long = next((link for link in links.values() if len(link) > LINK_MAX), None)
    if too_long is not None:
        logger.error(
            "REQUEST_APPROVAL gave a link of %s characters: %.80s", len(too_long), too_long
        )
        raise ValidationError(
            "The approval request could not be created (its link is too long). "
            "Tell your administrator."
        )
    return links


def send(
    request,
    rule: Rule,
    finding_ids: list[int],
    reason: str,
    approvers: list[str],
    split: bool = False,
) -> int:
    """Send open findings of one rule for approval. Returns how many were sent.
    split: one request per row (at most MAX_SPLIT rows), e.g. so each discount is decided alone.
    Raises ValidationError with a message for the user."""
    reason = reason.strip()
    if not can_send(request, rule.dataset_id):
        logger.warning(
            "Approval send refused for %s: approvals off or no access to the dataset",
            _user(request),
        )
        raise ValidationError("You can't send rows for approval here.")
    if not finding_ids:
        raise ValidationError("Tick at least one row to send.")
    if len(finding_ids) > MAX_SEND:
        logger.info("Approval send of %s rows refused (max %s)", len(finding_ids), MAX_SEND)
        raise ValidationError(f"At most {MAX_SEND} rows in one request. Untick some.")
    if split and len(finding_ids) > MAX_SPLIT:
        logger.info("Split approval send of %s rows refused (max %s)", len(finding_ids), MAX_SPLIT)
        raise ValidationError(
            f"At most {MAX_SPLIT} rows when each row gets its own request. "
            "Untick some, or send them as one request."
        )
    if not reason:
        raise ValidationError("Write the reason, so the approver knows why these rows are fine.")
    with transaction.atomic():
        findings = list(
            Finding.objects.select_for_update()
            .filter(rule=rule, pk__in=finding_ids, status=Finding.OPEN, approval="")
            .order_by("row_key")
        )
        if len(findings) != len(set(finding_ids)):
            logger.info("Approval send on rule %s: ticked rows changed meanwhile", rule.pk)
            raise ValidationError(
                "Some ticked rows were sent or fixed meanwhile. Reload the page and tick again."
            )
        approval = {
            "company": rule.company_key,
            "dataset": rule.dataset.name,
            "dataset_id": rule.dataset_id,
            "rule": rule.name,
            "rule_id": rule.pk,
            "kind": rule.kind,
            "findings": [
                {
                    "id": item.pk,
                    "row_key": item.row_key,
                    "message": item.message,
                    "amount": item.amount,
                    "row_data": item.row_data,
                }
                for item in findings
            ],
            "reason": reason,
            "approvers": [value for value in approvers if value],
            "by": _user(request),
            "split": bool(split),
            "link": notify.link(
                rule.company_key,
                reverse("findata:rule", args=[rule.dataset_id, rule.pk]) + "?show=waiting",
            ),
        }
        try:
            answer = _hook("REQUEST_APPROVAL")(request, approval)  # an error rolls all back
        except ValidationError:
            raise
        except Exception as error:
            logger.exception("FINDATA REQUEST_APPROVAL failed for rule %s", rule.pk)
            raise ValidationError(
                "The approval request could not be created. Try again, or tell your administrator."
            ) from error
        links = _links(answer, findings)
        now = timezone.now()
        for item in findings:
            item.approval, item.approval_link = Finding.WAITING, links[item.pk]
            item.approval_by, item.approval_reason, item.approval_at = approval["by"], reason, now
            item.approved_row = item.row_data
            item.approval_note = f"Waiting: sent by {approval['by']}"
        Finding.objects.bulk_update(
            findings,
            [
                "approval",
                "approval_link",
                "approval_by",
                "approval_reason",
                "approval_at",
                "approved_row",
                "approval_note",
            ],
        )
    logger.info(
        "%s sent %s finding(s) of rule %s for approval", approval["by"], len(findings), rule.pk
    )
    return len(findings)


def record_decision(
    company_key: str, finding_ids: list[int], outcome: str, by: str, remarks: str, link: str
) -> int:
    """The host's request ended. Updates only findings still waiting on that request.
    Example: record_decision("acme", [4, 5], "approved", "Amit Shah", "OK as per scheme", "/a/9/").
    Returns how many findings changed."""
    if outcome not in OUTCOME_WORDS:
        logger.error("record_decision: unknown outcome %r", outcome)
        raise ValueError(f"Unknown approval outcome {outcome!r}.")
    note = f"{OUTCOME_WORDS[outcome]} by {by}" + (f": {remarks}" if remarks else "")
    note = note[: NOTE_MAX - 60]  # room for the "dropped" ending below
    with transaction.atomic():
        findings = list(
            Finding.objects.select_for_update().filter(
                pk__in=finding_ids,
                rule__company_key=company_key,
                approval=Finding.WAITING,
                approval_link=link,
            )
        )
        for item in findings:
            if outcome != APPROVED:
                item.approval, item.approval_note = "", note
            elif item.status == Finding.CLEARED:
                item.approval = ""
                item.approval_note = f"{note}. Not kept: the row was fixed meanwhile."
            elif item.row_data != item.approved_row:
                item.approval = ""
                item.approval_note = f"{note}. Approval dropped: the row changed while it waited."
            else:
                item.approval, item.approval_note = Finding.APPROVED, note
        Finding.objects.bulk_update(findings, ["approval", "approval_note"])
    if not findings:  # e.g. the rule's check changed while it waited
        logger.warning(
            "Approval %s (%s) ended but no finding of %s was waiting on it",
            link,
            outcome,
            company_key,
        )
    logger.info(
        "Approval %s (%s) recorded on %s finding(s) of %s",
        link,
        outcome,
        len(findings),
        company_key,
    )
    return len(findings)


def drop_for_rule(rule: Rule) -> int:
    """The rule's check changed: every approval of it is dropped (waiting ones too)."""
    count = (
        Finding.objects.filter(rule=rule)
        .exclude(approval="")
        .update(approval="", approval_note="Approval dropped: the rule's check was changed.")
    )
    if count:
        logger.warning(
            "Rule %s check changed: %s approval(s) dropped (waiting ones too)", rule.pk, count
        )
    return count
