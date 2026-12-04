"""Ensure each author has a final approver and drop pending ones on removal."""

import datetime

from django.utils import timezone
from simple_history.utils import bulk_update_with_history

from rpc.models import FinalApproval, RfcAuthor, RfcToBe


def requested_date_for(rfc_to_be_id: int) -> datetime.datetime | None:
    """Return the request date for a new approval: now if in final review, else None."""
    in_final_review = RfcToBe.objects.filter(pk=rfc_to_be_id).in_final_review().exists()
    return timezone.now() if in_final_review else None


def set_requested_on_final_review_start(rfc_to_be: RfcToBe) -> None:
    """Set the request date on pending approvals that have none."""
    undated = list(
        FinalApproval.objects.filter(
            rfc_to_be=rfc_to_be, approved__isnull=True, requested__isnull=True
        )
    )
    now = timezone.now()
    for approval in undated:
        approval.requested = now
    bulk_update_with_history(undated, FinalApproval, ["requested"])


def ensure_final_approval_for_author(author: RfcAuthor) -> None:
    """Create a FinalApproval request for an author unless one is already pending.

    Does nothing when the author has no datatracker person.
    """
    if author.datatracker_person_id is None:
        return
    FinalApproval.objects.first_or_create(
        defaults={"requested": requested_date_for(author.rfc_to_be_id)},
        rfc_to_be_id=author.rfc_to_be_id,
        approver_id=author.datatracker_person_id,
        approved=None,
    )


def drop_pending_final_approvals_for_author(author: RfcAuthor) -> None:
    """Withdraw approval requests from an author being removed.

    Only requests still pending are deleted. An approval that was given is kept,
    so removing an author never deletes the record that they approved.
    """
    if author.datatracker_person_id is None:
        return
    FinalApproval.objects.active().filter(
        rfc_to_be_id=author.rfc_to_be_id, approver_id=author.datatracker_person_id
    ).delete()
