import logging

from django.db import transaction
from django.utils import timezone

from ..models import (
    Assignment,
    BlockingReason,
    DispositionName,
    DocRelationshipName,
    Notification,
    RfcToBe,
    RfcToBeBlockingReason,
    RpcProcessingPeriod,
    RpcRelatedDocument,
)

logger = logging.getLogger(__name__)


def _is_active_or_pending_assignment(rfc: RfcToBe, slugs) -> bool:
    # check for active assignments
    active_assignments_qs = rfc.assignment_set.filter(role__slug__in=slugs).active()

    # check for pending assignments
    pending_assignments_qs = rfc.pending_activities().filter(slug__in=slugs)

    if active_assignments_qs.exists() or pending_assignments_qs.exists():
        return True

    return False


def _refqueue_targets(source_ids: set[int]) -> set[int]:
    return set(
        RpcRelatedDocument.objects.filter(
            source_id__in=source_ids,
            relationship_id=DocRelationshipName.REFQUEUE_RELATIONSHIP_SLUG,
            target_rfctobe__isnull=False,
        ).values_list("target_rfctobe_id", flat=True)
    )


def _refqueue_sources(target_ids: set[int]) -> set[int]:
    return set(
        RpcRelatedDocument.objects.filter(
            target_rfctobe_id__in=target_ids,
            relationship_id=DocRelationshipName.REFQUEUE_RELATIONSHIP_SLUG,
        ).values_list("source_id", flat=True)
    )


def _reachable(start_id: int, step) -> set[int]:
    """Ids reached from start_id by repeatedly applying step.

    step maps a set of document ids to the ids one refqueue reference away from
    them, in one direction: _refqueue_targets (forward) or _refqueue_sources
    (backward). Includes start_id only when a path leads back to it.
    """
    reached: set[int] = set()
    frontier = {start_id}
    while frontier:
        frontier = step(frontier) - reached
        reached |= frontier
    return reached


def reference_loop(rfc: RfcToBe) -> set[int]:
    """Ids of the documents in a normative reference loop with rfc, rfc included.

    Walks the references forward from rfc. If that never leads back to rfc, rfc is
    in no loop and the result is empty. Otherwise the loop is the documents rfc
    reaches that also reach rfc, found by walking backward and intersecting.
    """
    referenced = _reachable(rfc.pk, _refqueue_targets)
    if rfc.pk not in referenced:
        return set()
    return referenced & _reachable(rfc.pk, _refqueue_sources)


def _final_review_finished(rfc_ids: set[int]) -> bool:
    return not any(
        doc.incomplete_activities().filter(slug="final_review_editor").exists()
        for doc in RfcToBe.objects.filter(pk__in=rfc_ids)
    )


def _publisher_done_or_active(rfc: RfcToBe) -> bool:
    publisher_qs = rfc.assignment_set.filter(role__slug="publisher")
    return (
        publisher_qs.active() | publisher_qs.filter(state=Assignment.State.DONE)
    ).exists()


def _loop_ready_to_publish(loop: set[int]) -> bool:
    """Whether the documents of a reference loop can move on to publishing.

    All of them finished final review, and every reference leaving the loop has
    a publisher, so no member is published ahead of one still waiting.
    """
    if not _final_review_finished(loop):
        return False
    leaving = (
        RpcRelatedDocument.objects.filter(
            source_id__in=loop,
            relationship_id=DocRelationshipName.REFQUEUE_RELATIONSHIP_SLUG,
        )
        .exclude(target_rfctobe_id__in=loop)
        .select_related("target_rfctobe")
    )
    return all(
        ref.target_rfctobe is not None and _publisher_done_or_active(ref.target_rfctobe)
        for ref in leaving
    )


def _has_label(rfc: RfcToBe, slug: str) -> bool:
    return rfc.labels.filter(slug=slug).exists()


def _has_reference(rfc: RfcToBe, *relationships: str) -> bool:
    return rfc.rpcrelateddocument_set.filter(
        relationship__slug__in=relationships
    ).exists()


def _iana_hold(rfc: RfcToBe) -> bool:
    """Return whether IANA actions hold the document, by label or IANA status."""
    return (
        _has_label(rfc, "iana-hold")
        or rfc.iana_status == RfcToBe.IanaStatus.NOT_COMPLETED
    )


def _always_reasons(rfc: RfcToBe) -> set[str]:
    """Collect reasons that block whether or not a stage is active."""
    reasons: set[str] = set()
    if _has_label(rfc, "author-input-required"):
        reasons.add(BlockingReason.LABEL_AUTHOR_INPUT_REQUIRED)
    if _has_label(rfc, "stream-hold"):
        reasons.add(BlockingReason.LABEL_STREAM_HOLD)
    if _has_label(rfc, "tools-issue"):
        reasons.add(BlockingReason.TOOLS_ISSUE)
    if _has_label(rfc, "new-version-pending"):
        reasons.add(BlockingReason.LABEL_NEW_VERSION_PENDING)
    if _has_reference(rfc, DocRelationshipName.NOT_RECEIVED_RELATIONSHIP_SLUG):
        reasons.add(BlockingReason.REFERENCE_NOT_RECEIVED)
    if rfc.actionholder_set.active().exists():
        reasons.add(BlockingReason.ACTION_HOLDER_ACTIVE)
    if _has_label(rfc, "extref-hold"):
        reasons.add(BlockingReason.LABEL_EXTREF_HOLD)
    if _has_reference(rfc, DocRelationshipName.NOT_RECEIVED_2G_RELATIONSHIP_SLUG):
        reasons.add(BlockingReason.REFERENCE_NOT_RECEIVED_2G)
    elif _has_reference(rfc, DocRelationshipName.NOT_RECEIVED_3G_RELATIONSHIP_SLUG):
        reasons.add(BlockingReason.REFERENCE_NOT_RECEIVED_3G)
    elif _has_reference(rfc, DocRelationshipName.WITHDRAWNREF_RELATIONSHIP_SLUG):
        reasons.add(BlockingReason.REFERENCE_NOT_RECEIVED)
    return reasons


def _second_edit_reasons(rfc: RfcToBe) -> set[str]:
    reasons: set[str] = set()
    if _iana_hold(rfc):
        reasons.add(BlockingReason.LABEL_IANA_HOLD)
    # any document this draft normatively references has not completed first edit
    for ref in rfc.rpcrelateddocument_set.filter(relationship="refqueue"):
        target = ref.target_rfctobe
        if (
            # Not in the queue, so not published.
            target is None
            or target.incomplete_activities().filter(slug="first_editor").exists()
        ):
            reasons.add(BlockingReason.REFQUEUE_FIRST_EDIT_INCOMPLETE)
    return reasons


def _final_review_reasons(rfc: RfcToBe) -> set[str]:
    if rfc.finalapproval_set.active().exists():
        return {BlockingReason.FINAL_APPROVAL_PENDING}
    if rfc.finalapproval_set.exists():
        # All approvals are in. Wait for any document this draft normatively
        # references that is in the queue and has not finished final review.
        waiting_on = RfcToBe.objects.filter(
            rpcrelateddocument_target_set__source=rfc,
            rpcrelateddocument_target_set__relationship=(
                DocRelationshipName.REFQUEUE_RELATIONSHIP_SLUG
            ),
            disposition_id__in=DispositionName.ACTIVE_SLUGS,
        ).exclude(pk__in=RfcToBe.objects.final_review_done())
        if waiting_on.exists():
            return {BlockingReason.REFQUEUE_PUBLISH_INCOMPLETE}
    return set()


def _publish_reasons(rfc: RfcToBe) -> set[str]:
    reasons: set[str] = set()
    if _iana_hold(rfc):
        reasons.add(BlockingReason.LABEL_IANA_HOLD)
    if rfc.finalapproval_set.active().exists():
        reasons.add(BlockingReason.FINAL_APPROVAL_PENDING)
    # any document this draft normatively references is not ready for publication
    loop = None
    loop_ready = False
    for ref in rfc.rpcrelateddocument_set.filter(relationship="refqueue"):
        target = ref.target_rfctobe
        if target is None:
            # Not in the queue, so not published.
            reasons.add(BlockingReason.REFQUEUE_PUBLISH_INCOMPLETE)
            continue
        # block if publisher has no done or active assignment
        if _publisher_done_or_active(target):
            continue
        # Documents referencing each other would otherwise wait on each
        # other forever; they move on together.
        if loop is None:
            loop = reference_loop(rfc)
            loop_ready = bool(loop) and _loop_ready_to_publish(loop)
        if target.pk in loop and loop_ready:
            continue
        reasons.add(BlockingReason.REFQUEUE_PUBLISH_INCOMPLETE)
    return reasons


# Stages in workflow order: the assignment roles that make each one active, and
# its own rules, or None when it has none.
STAGES = (
    (("ref_checker", "formatting"), None),
    (("first_editor",), None),
    (("second_editor",), _second_edit_reasons),
    (("final_review_editor",), _final_review_reasons),
    (("publisher",), _publish_reasons),
)


def get_block_reasons(rfc: RfcToBe) -> set[str]:
    """Compute whether blocked and collect blocking reasons.

    Only the first stage with an active or pending assignment is checked. A
    document in a terminal disposition is never blocked: blocking says work
    cannot proceed, and there is none left.
    """
    if rfc.disposition_id not in DispositionName.ACTIVE_SLUGS:
        return set()

    reasons = _always_reasons(rfc)
    for slugs, stage_reasons in STAGES:
        if _is_active_or_pending_assignment(rfc, slugs):
            if stage_reasons is not None:
                reasons |= stage_reasons(rfc)
            return reasons
    return reasons


def has_open_blocking_reason(rfc: RfcToBe) -> bool:
    """Return True if the rfc has an unresolved blocking reason."""
    return RfcToBeBlockingReason.objects.filter(
        rfc_to_be=rfc, resolved__isnull=True
    ).exists()


def _notify_unblocked(rfc: RfcToBe) -> None:
    """Announce that work on the rfc can go on; a closed document has none."""
    if rfc.disposition_id not in DispositionName.ACTIVE_SLUGS:
        return
    Notification.emit(
        Notification.EventType.UNBLOCKED,
        f"{rfc.name} was unblocked",
        rfc_to_be=rfc,
    )


def _sync_block_reasons(rfc: RfcToBe, reasons: set[str]) -> bool:
    """Resolve stored reasons that no longer apply and store new ones.

    A manual hold is left alone; only apply_manual_unblock resolves it.
    RPC processing ends when the last final review reason is resolved.
    """
    active = RfcToBeBlockingReason.objects.filter(
        rfc_to_be=rfc, resolved__isnull=True
    ).exclude(reason_id=BlockingReason.MANUAL_HOLD)
    stored = set(active.values_list("reason_id", flat=True))
    stale, new = stored - reasons, reasons - stored
    now = timezone.now()
    for reason in active.filter(reason_id__in=stale):
        reason.resolved = now
        reason.save(update_fields=["resolved"])
    for reason_slug in new:
        RfcToBeBlockingReason.objects.create(
            rfc_to_be=rfc, reason_id=reason_slug, comment="", since_when=now
        )
    final_review = BlockingReason.FINAL_REVIEW_SLUGS
    if stale & final_review and not reasons & final_review:
        RpcProcessingPeriod.objects.filter(rfc_to_be=rfc, ended__isnull=True).update(
            ended=now
        )
    if stale or new:
        logger.info(
            "Block reasons for rfc %s: resolved %s, added %s",
            rfc.pk,
            sorted(stale),
            sorted(new),
        )
    return bool(stale or new)


def withdraw_assignments_for_rfc(rfc: RfcToBe) -> None:
    """Withdraw the active assignments of a withdrawn document."""
    with transaction.atomic():
        for assignment in rfc.assignment_set.active():
            assignment.state = Assignment.State.WITHDRAWN
            assignment.save(update_fields=["state"])


def update_block_reasons(rfc: RfcToBe) -> bool:
    """Bring the stored blocking reasons in line with the blocking rules.

    Assignments are not changed. Returns True if a reason was added or resolved.
    """
    try:
        with transaction.atomic():
            # lock the rfc row to avoid races
            locked = RfcToBe.objects.select_for_update().get(pk=rfc.pk)
            was_blocked = has_open_blocking_reason(locked)
            changed = _sync_block_reasons(locked, get_block_reasons(locked))
            if was_blocked and not has_open_blocking_reason(locked):
                _notify_unblocked(locked)
            return changed
    except Exception as err:
        logger.exception(
            "Failed to apply blocking reasons for rfc %s", getattr(rfc, "pk", None)
        )
        raise RuntimeError("Failed to apply blocking reasons") from err


def apply_manual_block(rfc: RfcToBe, comment: str = "") -> None:
    """Store a manual hold reason."""
    try:
        with transaction.atomic():
            locked = RfcToBe.objects.select_for_update().get(pk=rfc.pk)
            RfcToBeBlockingReason.objects.create(
                rfc_to_be=locked, reason_id=BlockingReason.MANUAL_HOLD, comment=comment
            )
            logger.info("Stored manual hold for rfc %s", locked.pk)
    except Exception as err:
        logger.exception(
            "Failed to apply manual block for rfc %s", getattr(rfc, "pk", None)
        )
        raise RuntimeError("Failed to apply manual block") from err


def apply_manual_unblock(rfc: RfcToBe) -> None:
    """Resolve the manual hold reason."""
    try:
        with transaction.atomic():
            locked = RfcToBe.objects.select_for_update().get(pk=rfc.pk)
            was_blocked = has_open_blocking_reason(locked)
            now = timezone.now()
            for reason in RfcToBeBlockingReason.objects.filter(
                rfc_to_be=locked,
                reason__slug=BlockingReason.MANUAL_HOLD,
                resolved__isnull=True,
            ):
                reason.resolved = now
                reason.save(update_fields=["resolved"])
            if was_blocked and not has_open_blocking_reason(locked):
                _notify_unblocked(locked)
            logger.info("Resolved manual hold for rfc %s", locked.pk)
    except Exception as err:
        logger.exception(
            "Failed to apply manual unblock for rfc %s", getattr(rfc, "pk", None)
        )
        raise RuntimeError("Failed to apply manual unblock") from err
