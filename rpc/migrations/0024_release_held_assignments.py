# Copyright The IETF Trust 2026, All Rights Reserved

import datetime

from django.db import migrations
from django.utils import timezone

INACTIVE_STATES = ["done", "withdrawn", "closed_for_hold"]
CHANGE_REASON = "Blocking no longer changes assignments"
# Reason rows written before blocking stamped a swap with one timestamp start a
# few milliseconds after the row they replace.
SWAP_GAP = datetime.timedelta(seconds=1)


def _save_with_history(HistoricalAssignment, assignment, now):
    """Save the assignment and add the history record the stats read."""
    assignment.save(update_fields=["state", "comment"])
    record = (
        HistoricalAssignment.objects.filter(id=assignment.pk)
        .order_by("-history_date", "-history_id")
        .first()
    )
    record.history_id = None
    record.history_date = now
    record.history_type = "~"
    record.history_change_reason = CHANGE_REASON
    record.history_user = None
    record.state = assignment.state
    record.comment = assignment.comment
    record.save()


def release_held_assignments(apps, schema_editor):
    """Reopen the assignments a current block put on hold; close the blocked ones.

    A held assignment belongs to the current block when no later assignment of
    the same document, role and person exists: earlier blocks re-created theirs
    on unblock. It goes back to its state and comment from before the hold.
    """
    Assignment = apps.get_model("rpc", "Assignment")
    HistoricalAssignment = apps.get_model("rpc", "HistoricalAssignment")
    now = timezone.now()

    blocked = Assignment.objects.filter(role_id="blocked").exclude(
        state__in=INACTIVE_STATES
    )
    blocked_doc_ids = set(blocked.values_list("rfc_to_be_id", flat=True))

    for held in Assignment.objects.filter(
        rfc_to_be_id__in=blocked_doc_ids, state="closed_for_hold"
    ):
        if Assignment.objects.filter(
            rfc_to_be_id=held.rfc_to_be_id,
            role_id=held.role_id,
            person_id=held.person_id,
            pk__gt=held.pk,
        ).exists():
            continue
        records = list(
            HistoricalAssignment.objects.filter(id=held.pk).order_by(
                "history_date", "history_id"
            )
        )
        hold_index = max(
            i for i, record in enumerate(records) if record.state == "closed_for_hold"
        )
        while hold_index > 0 and records[hold_index - 1].state == "closed_for_hold":
            hold_index -= 1
        if hold_index == 0:
            continue
        before = records[hold_index - 1]
        held.state = before.state
        held.comment = before.comment
        _save_with_history(HistoricalAssignment, held, now)

    for assignment in blocked:
        assignment.state = "done"
        _save_with_history(HistoricalAssignment, assignment, now)


def bridge_reason_gaps(apps, schema_editor):
    """Start a reason row where the row it replaced ended.

    Only gaps shorter than SWAP_GAP are bridged, so a real unblocked interval
    between two reasons stays.
    """
    RfcToBeBlockingReason = apps.get_model("rpc", "RfcToBeBlockingReason")
    ends_by_doc: dict[int, list] = {}
    for doc_id, resolved in RfcToBeBlockingReason.objects.filter(
        resolved__isnull=False
    ).values_list("rfc_to_be_id", "resolved"):
        ends_by_doc.setdefault(doc_id, []).append(resolved)

    for reason in RfcToBeBlockingReason.objects.filter(
        rfc_to_be_id__in=ends_by_doc
    ).order_by("since_when"):
        earlier_ends = [
            end
            for end in ends_by_doc[reason.rfc_to_be_id]
            if end < reason.since_when and reason.since_when - end < SWAP_GAP
        ]
        if earlier_ends:
            reason.since_when = max(earlier_ends)
            reason.save(update_fields=["since_when"])


class Migration(migrations.Migration):
    dependencies = [
        ("rpc", "0023_clusternote"),
    ]

    operations = [
        migrations.RunPython(release_held_assignments, migrations.RunPython.noop),
        migrations.RunPython(bridge_reason_gaps, migrations.RunPython.noop),
    ]
