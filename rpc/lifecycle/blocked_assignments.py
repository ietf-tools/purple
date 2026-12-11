import logging

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import NotFound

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
    RpcRole,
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


def get_block_reasons(rfc: RfcToBe) -> set[str]:
    """Compute whether blocked and collect blocking reasons.

    A document in a terminal disposition is never blocked: blocking says work
    cannot proceed, and there is none left.
    """
    if rfc.disposition_id not in DispositionName.ACTIVE_SLUGS:
        return set()

    reasons: set[str] = set()

    # Gate 0: Always blocks regardless of current assignment. These reasons are
    # kept alongside those of the current stage, so all of them are shown.
    if rfc.labels.filter(slug="author-input-required").exists():
        reasons.add(BlockingReason.LABEL_AUTHOR_INPUT_REQUIRED)
    if rfc.labels.filter(slug="stream-hold").exists():
        reasons.add(BlockingReason.LABEL_STREAM_HOLD)
    if rfc.labels.filter(slug="tools-issue").exists():
        reasons.add(BlockingReason.TOOLS_ISSUE)
    if rfc.rpcrelateddocument_set.filter(
        relationship__slug=DocRelationshipName.NOT_RECEIVED_RELATIONSHIP_SLUG
    ).exists():
        reasons.add(BlockingReason.REFERENCE_NOT_RECEIVED)

    # Gate 1: Blocks formatting / reference checks
    slugs = ["ref_checker", "formatting"]
    if _is_active_or_pending_assignment(rfc, slugs):
        if rfc.actionholder_set.active().exists():
            reasons.add(BlockingReason.ACTION_HOLDER_ACTIVE)
        if rfc.labels.filter(slug="extref-hold").exists():
            reasons.add(BlockingReason.LABEL_EXTREF_HOLD)
        # any related documents not received (2g/3g/withdrawn), add only first
        blocking_slugs = [
            DocRelationshipName.NOT_RECEIVED_2G_RELATIONSHIP_SLUG,
            DocRelationshipName.NOT_RECEIVED_3G_RELATIONSHIP_SLUG,
            DocRelationshipName.WITHDRAWNREF_RELATIONSHIP_SLUG,
        ]
        if rfc.rpcrelateddocument_set.filter(
            relationship__slug__in=blocking_slugs
        ).exists():
            if rfc.rpcrelateddocument_set.filter(
                relationship__slug=DocRelationshipName.NOT_RECEIVED_2G_RELATIONSHIP_SLUG
            ).exists():
                reasons.add(BlockingReason.REFERENCE_NOT_RECEIVED_2G)
            elif rfc.rpcrelateddocument_set.filter(
                relationship__slug=DocRelationshipName.NOT_RECEIVED_3G_RELATIONSHIP_SLUG
            ).exists():
                reasons.add(BlockingReason.REFERENCE_NOT_RECEIVED_3G)
            elif rfc.rpcrelateddocument_set.filter(
                relationship__slug=DocRelationshipName.WITHDRAWNREF_RELATIONSHIP_SLUG
            ).exists():
                reasons.add(BlockingReason.REFERENCE_NOT_RECEIVED)
        return reasons

    # Gate 2: Blocks first edit
    slugs = ["first_editor"]
    if _is_active_or_pending_assignment(rfc, slugs):
        if rfc.actionholder_set.active().exists():
            reasons.add(BlockingReason.ACTION_HOLDER_ACTIVE)
        return reasons

    # Gate 3: Blocks second edit
    slugs = ["second_editor"]
    if _is_active_or_pending_assignment(rfc, slugs):
        if rfc.actionholder_set.active().exists():
            reasons.add(BlockingReason.ACTION_HOLDER_ACTIVE)
        if rfc.labels.filter(slug="iana-hold").exists():
            reasons.add(BlockingReason.LABEL_IANA_HOLD)
        # any document this draft normatively references has not completed first edit
        refqueue_qs = rfc.rpcrelateddocument_set.filter(relationship="refqueue")
        if refqueue_qs.exists():
            for ref in refqueue_qs:
                target = ref.target_rfctobe
                if (
                    # Not in the queue, so not published.
                    target is None
                    or target.incomplete_activities()
                    .filter(slug="first_editor")
                    .exists()
                ):
                    reasons.add(BlockingReason.REFQUEUE_FIRST_EDIT_INCOMPLETE)
        return reasons

    # Gate 4: Blocks final review
    slugs = ["final_review_editor"]
    if _is_active_or_pending_assignment(rfc, slugs):
        if rfc.actionholder_set.active().exists():
            reasons.add(BlockingReason.ACTION_HOLDER_ACTIVE)
        if rfc.finalapproval_set.active().exists():
            reasons.add(BlockingReason.FINAL_APPROVAL_PENDING)
        elif rfc.finalapproval_set.exists():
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
                reasons.add(BlockingReason.REFQUEUE_PUBLISH_INCOMPLETE)
        return reasons

    # Gate 5: Blocks publishing
    slugs = ["publisher"]
    if _is_active_or_pending_assignment(rfc, slugs):
        if rfc.labels.filter(slug="iana-hold").exists():
            reasons.add(BlockingReason.LABEL_IANA_HOLD)
        # any document this draft normatively references is not ready for publication
        refqueue_qs = rfc.rpcrelateddocument_set.filter(relationship="refqueue")
        if refqueue_qs.exists():
            loop = None
            loop_ready = False
            for ref in refqueue_qs:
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
        if rfc.finalapproval_set.active().exists():
            reasons.add(BlockingReason.FINAL_APPROVAL_PENDING)
        if rfc.actionholder_set.active().exists():
            reasons.add(BlockingReason.ACTION_HOLDER_ACTIVE)
        return reasons

    # No active assignments in any gate - return empty set
    return reasons


def _has_active_blocked_assignment(rfc: RfcToBe) -> bool:
    """Return True if there is an active 'blocked' assignment for this rfc."""

    blocked_qs = rfc.assignment_set.filter(role__slug="blocked").active()

    return blocked_qs.exists()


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


def _create_blocked_assignments(rfc: RfcToBe, reasons: set[str] | None = None) -> bool:
    """Create new 'blocked' assignments and store blocking reasons."""

    logger.info("Creating blocked assignment for rfc %s, reasons: %s", rfc.pk, reasons)

    active_assignment_qs = rfc.assignment_set.exclude(role__slug="blocked").active()
    try:
        _sync_block_reasons(rfc, reasons or set())

        role = RpcRole.objects.get(slug="blocked")

        if active_assignment_qs.exists():
            logger.info(
                "Setting active assignments to closed_for_hold for rfc %s", rfc.pk
            )
            for assignment in active_assignment_qs:
                assignment.state = Assignment.State.CLOSED_FOR_HOLD
                assignment.comment = "Closed due to blocked state"
                assignment.save(update_fields=["state", "comment"])

                Assignment.objects.update_or_create(
                    rfc_to_be=rfc,
                    role=role,
                    person=assignment.person,
                    state=Assignment.State.IN_PROGRESS,
                )

        else:
            logger.info("Creating new blocked assignment for rfc %s", rfc.pk)
            Assignment.objects.create(
                rfc_to_be=rfc,
                role=role,
                state=Assignment.State.IN_PROGRESS,
            )

    except Exception as err:
        logger.exception(
            "Failed to create blocked assignment for rfc %s", getattr(rfc, "pk", None)
        )
        raise NotFound("Failed to create blocked assignment for rfc") from err

    return True


def _close_blocked_assignments(rfc: RfcToBe) -> bool:
    """Mark active 'blocked' assignments as done and resolve blocking
    reasons. Re-create any assignments closed_for_hold.
    """

    blocked_qs = (
        rfc.assignment_set.filter(role__slug="blocked").active().order_by("-pk")
    )

    if not blocked_qs.exists():
        return False

    for a in blocked_qs:
        a.state = Assignment.State.DONE
        a.save(update_fields=["state"])

        # For each previously blocked assignment, find the corresponding
        # closed_for_hold and create a new assignment with the same person and role
        closed_for_hold_qs = rfc.assignment_set.filter(
            state=Assignment.State.CLOSED_FOR_HOLD,
            person=a.person,
        )
        if closed_for_hold_qs.exists():
            # Find the closed_for_hold assignment with the most recent history_date
            latest_assignment = None
            latest_history_date = None
            for assignment in closed_for_hold_qs:
                hist = assignment.history.order_by("-history_date").first()
                if hist and (
                    latest_history_date is None
                    or hist.history_date > latest_history_date
                ):
                    latest_assignment = assignment
                    latest_history_date = hist.history_date
            if latest_assignment:
                logger.info(
                    "Creating new assignment for last closed_for_hold for "
                    "rfc %s and person %s",
                    rfc.pk,
                    a.person,
                )
                Assignment.objects.update_or_create(
                    rfc_to_be=rfc,
                    role=latest_assignment.role,
                    person=latest_assignment.person,
                    state=Assignment.State.ASSIGNED,
                    defaults={
                        "comment": "Re-created after blocked state cleared",
                    },
                )

    _sync_block_reasons(rfc, set())

    Notification.emit(
        Notification.EventType.UNBLOCKED,
        f"{rfc.name} was unblocked",
        rfc_to_be=rfc,
    )
    return True


def withdraw_assignments_for_rfc(rfc: RfcToBe) -> None:
    """Withdraw the active assignments of a withdrawn document.

    The 'blocked' assignment is withdrawn with them, so a later re-evaluation
    finds no block to lift and restores no held work.
    """
    with transaction.atomic():
        for assignment in rfc.assignment_set.active():
            assignment.state = Assignment.State.WITHDRAWN
            assignment.save(update_fields=["state"])


def apply_blocked_assignment_for_rfc(rfc: RfcToBe) -> bool:
    """Compute blocked state and apply assignment transitions.

    - If move not-blocked -> blocked: create new 'blocked' assignment.
    - If move blocked -> not-blocked: mark latest 'blocked' assignment done.
    """

    try:
        with transaction.atomic():
            # lock the rfc row to avoid races
            locked = RfcToBe.objects.select_for_update().get(pk=rfc.pk)

            block_reasons = get_block_reasons(locked)
            blocked_now = bool(block_reasons)
            blocked_before = _has_active_blocked_assignment(locked)

            logger.info(
                "Applying blocked assignment for rfc %s: "
                "blocked_now=%s, blocked_before=%s, reasons=%s",
                locked.pk,
                blocked_now,
                blocked_before,
                list(block_reasons),
            )

            if blocked_now and not blocked_before:
                _create_blocked_assignments(locked, reasons=block_reasons)
                logger.info("Created blocked assignment for rfc %s", locked.pk)
                return True
            elif not blocked_now and blocked_before:
                has_manual_hold = RfcToBeBlockingReason.objects.filter(
                    rfc_to_be=locked,
                    reason_id=BlockingReason.MANUAL_HOLD,
                    resolved__isnull=True,
                ).exists()
                if has_manual_hold:
                    _sync_block_reasons(locked, set())
                    logger.info(
                        "Automatic block cleared for rfc %s but manual hold active, "
                        "leaving blocked assignment in place",
                        locked.pk,
                    )
                    return False
                logger.info("Closing blocked assignment for rfc %s", locked.pk)
                _close_blocked_assignments(locked)
                return True
            elif blocked_now and blocked_before:
                return _sync_block_reasons(locked, block_reasons)

            return False
    except Exception as err:
        logger.exception(
            "Failed to apply blocked assignment for rfc %s", getattr(rfc, "pk", None)
        )
        raise RuntimeError("Failed to apply blocked assignment") from err


def apply_manual_block(rfc: RfcToBe, comment: str = "") -> None:
    """Store a manual hold reason and create a blocked assignment if needed.

    If the RFC is not yet blocked: closes active assignments to CLOSED_FOR_HOLD
    and creates a new blocked assignment. If already blocked (e.g. an automatic
    block is active), only the reason record is added — no assignment changes.
    """
    try:
        with transaction.atomic():
            locked = RfcToBe.objects.select_for_update().get(pk=rfc.pk)
            RfcToBeBlockingReason.objects.create(
                rfc_to_be=locked, reason_id=BlockingReason.MANUAL_HOLD, comment=comment
            )
            if _has_active_blocked_assignment(locked):
                logger.info(
                    "RFC %s already blocked; skip assignment creation for manual hold",
                    locked.pk,
                )
                return
            # if not already blocked, create blocked assignment
            # don't pass reasons since the current block reason is being added above
            _create_blocked_assignments(locked)
            logger.info("Created manual-hold blocked assignment for rfc %s", locked.pk)
    except Exception as err:
        logger.exception(
            "Failed to apply manual block for rfc %s", getattr(rfc, "pk", None)
        )
        raise RuntimeError("Failed to apply manual block") from err


def apply_manual_unblock(rfc: RfcToBe) -> None:
    """Resolve the manual hold reason and restore assignments if no other blocks remain.

    Marks the blocked assignment done and re-creates any CLOSED_FOR_HOLD assignments —
    but only if no other blocking reasons remain after the hold is removed.
    """
    try:
        with transaction.atomic():
            locked = RfcToBe.objects.select_for_update().get(pk=rfc.pk)
            now = timezone.now()
            for reason in RfcToBeBlockingReason.objects.filter(
                rfc_to_be=locked,
                reason__slug=BlockingReason.MANUAL_HOLD,
                resolved__isnull=True,
            ):
                reason.resolved = now
                reason.save(update_fields=["resolved"])
            remaining_reasons = get_block_reasons(locked)
            if not remaining_reasons and _has_active_blocked_assignment(locked):
                _close_blocked_assignments(locked)
                logger.info(
                    "Closed manual-hold blocked assignment for rfc %s", locked.pk
                )
            else:
                logger.info(
                    "Manual hold cleared for rfc %s but still blocked (%s), "
                    "leaving assignments unchanged",
                    locked.pk,
                    list(remaining_reasons),
                )
    except Exception as err:
        logger.exception(
            "Failed to apply manual unblock for rfc %s", getattr(rfc, "pk", None)
        )
        raise RuntimeError("Failed to apply manual unblock") from err
