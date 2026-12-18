# Copyright The IETF Trust 2025-2026, All Rights Reserved
import rpcapi_client
from celery import shared_task
from celery.utils.log import get_task_logger
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from datatracker.models import Document
from datatracker.rpcapi import DataTrackerUnavailable, datatracker_api, with_rpcapi
from purple.crossref import CrossrefError
from purple.crossref import submit as submit_to_crossref
from rpc.lifecycle.blocked_assignments import update_block_reasons
from utils.task_utils import RetryTask

from .lifecycle import draft_repo
from .lifecycle.draft_repo import DraftRepoError, DraftRepoExists, create_draft_repo
from .lifecycle.metadata import Metadata
from .lifecycle.notifications import (
    SkippedChangeNotification,
    notify_datatracker_queue,
    process_rfctobe_changes_for_queue,
)
from .lifecycle.publication import (
    TemporaryPublicationError,
    publish_rfctobe,
    record_failed_publication_attempt,
)
from .lifecycle.repo import GithubRepository
from .models import (
    DispositionName,
    DocRelationshipName,
    MailMessage,
    MetadataValidationResults,
    Notification,
    RfcToBe,
    RpcPerson,
    RpcRelatedDocument,
)
from .rfcindex import mark_rfcindex_as_processed, refresh_rfc_index, rfcindex_is_dirty
from .utils import get_or_create_draft_by_name


@shared_task
def set_stream_manager_task(rfc_to_be_id: int):
    """Resolve and persist the stream_manager FK for a RfcToBe."""
    try:
        rfctobe = RfcToBe.objects.get(pk=rfc_to_be_id)
    except RfcToBe.DoesNotExist:
        logger.warning("set_stream_manager_task: RfcToBe pk=%s not found", rfc_to_be_id)
        return
    if rfctobe.stream_manager_id is not None:
        return
    person = rfctobe.resolve_stream_manager_person()
    rfctobe.stream_manager = person
    rfctobe.save(update_fields=["stream_manager"])


@shared_task
def create_draft_repo_task(rfc_to_be_id: int, notify_person_id: int | None = None):
    """Create the document's repository in the drafts organization.

    Only failures are notified: to the RpcPerson with pk notify_person_id, or to
    everyone if there is none. On success the repository is recorded on the document.
    """
    rfctobe = RfcToBe.objects.get(pk=rfc_to_be_id)
    try:
        create_draft_repo(rfctobe)
    except DraftRepoError as err:
        # Retrying cannot succeed while the repository exists.
        hint = " (needs manual fix)" if isinstance(err, DraftRepoExists) else ""
        Notification.emit(
            Notification.EventType.REPO_NOT_CREATED,
            f"No repo created{hint} for {rfctobe.name}: {err}"[:255],
            rfc_to_be=rfctobe,
            recipient=RpcPerson.objects.filter(pk=notify_person_id).first(),
        )


logger = get_task_logger(__name__)


class EmailTask(RetryTask):
    max_retries = 4 * 24 * 3  # every 15 minutes for 3 days
    # When retries run out, the admins will be emailed. There's a good chance that
    # sending that mail will fail also, but it's what we have for now.


class SendEmailError(Exception):
    pass


@shared_task(base=EmailTask, autoretry_for=(SendEmailError,))
def send_mail_task(message_id):
    message = MailMessage.objects.get(pk=message_id)
    email = message.as_emailmessage()
    try:
        email.send()
    except Exception as err:
        logger.error(
            "Sending with subject '%s' failed: %s",
            message.subject,
            str(err),
        )
        raise SendEmailError from err
    else:
        # Flag that the message was sent in case the task fails before deleting it
        MailMessage.objects.filter(pk=message_id).update(sent=True)
    finally:
        # Always increment this
        MailMessage.objects.filter(pk=message_id).update(attempts=F("attempts") + 1)
    # Get friendly name of msgtype
    message_type = dict(MailMessage.MessageType.choices)[message.msgtype]
    comment = f"Sent {message_type} email with Message-ID={message.message_id}"
    if message.rfctobe is not None:
        message.rfctobe.rpcdocumentcomment_set.create(
            comment=comment,
            by=message.sender,
        )
    if message.draft is not None:
        message.draft.rpcdocumentcomment_set.create(
            comment=comment,
            by=message.sender,
        )
    message.delete()


@shared_task(bind=True)
def validate_metadata_task(self, rfc_to_be_id):
    """
    Celery task to fetch repo, manifest, parse XML, and store metadata validation
    results.
    """

    def _save_metadata_results(rfc_to_be, head_sha, metadata, status, detail=None):
        """Helper to save metadata validation results"""
        if rfc_to_be is not None:
            mvr = MetadataValidationResults.objects.get(rfc_to_be=rfc_to_be)
            mvr.head_sha = head_sha
            mvr.metadata = metadata
            mvr.status = status
            mvr.detail = detail
            mvr.save()

    head_sha = None
    metadata = None
    rfc_to_be = None

    try:
        rfc_to_be = RfcToBe.objects.get(pk=rfc_to_be_id)
        repo_url = rfc_to_be.repository
        rfc_number = rfc_to_be.rfc_number
        if not repo_url:
            status = MetadataValidationResults.Status.FAILED
            detail = f"No repository URL for RfcToBe {rfc_to_be_id}"
            logger.error(detail)
            _save_metadata_results(rfc_to_be, head_sha, metadata, status, detail)
            return

        repo = GithubRepository(repo_url)
        head_sha = repo.ref  # gets current head + guarantees all files from same ref

        # if sha unchanged and status `success`, skip processing
        existing = MetadataValidationResults.objects.filter(
            rfc_to_be=rfc_to_be,
            head_sha=head_sha,
            status=MetadataValidationResults.Status.SUCCESS,
        ).first()
        if existing:
            logger.info(
                f"Metadata already stored for RfcToBe {rfc_to_be_id} at SHA {head_sha}"
            )
            return

        manifest = repo.get_manifest()
        # Find XML file path
        xml_path = None
        for pub in manifest.get("publications", []):
            if pub.get("rfcNumber") == rfc_number:
                for f in pub.get("files", []):
                    if f.get("type", "").lower() == "xml":
                        xml_path = f.get("path")
                        break

        if not xml_path:
            status = MetadataValidationResults.Status.FAILED
            detail = f"No XML file found in manifest for RFC {rfc_number}"
            logger.error(detail)
            _save_metadata_results(rfc_to_be, head_sha, metadata, status, detail)
            return

        xml_file = repo.get_file(xml_path)
        xml_bytes = b"".join(chunk for chunk in xml_file.chunks())
        xml_string = xml_bytes.decode("utf-8")
        metadata = Metadata.parse_rfc_xml(xml_string)
        status = MetadataValidationResults.Status.SUCCESS
        logger.info(f"Metadata validation complete for RfcToBe {rfc_to_be_id}")
        _save_metadata_results(rfc_to_be, head_sha, metadata, status)

    except Exception as e:
        logger.exception("Error in validate_metadata_task")
        detail = str(e) or repr(e)
        status = MetadataValidationResults.Status.FAILED
        _save_metadata_results(rfc_to_be, head_sha, metadata, status, detail)


class PublishRfcToBeTask(RetryTask):
    def on_failure(self, exc, task_id, args, kwargs, einfo):
        super().on_failure(exc, task_id, args, kwargs, einfo)
        rfctobe_id = args[0] if args else kwargs.get("rfctobe_id")
        if rfctobe_id is None:
            return
        try:
            from .models import RfcToBe

            rfctobe = RfcToBe.objects.get(pk=rfctobe_id)
            record_failed_publication_attempt(rfctobe, str(exc) or repr(exc))
        except Exception:
            logger.exception(
                "Failed to record publication failure for rfctobe_id=%s", rfctobe_id
            )


@shared_task(
    bind=True,
    base=PublishRfcToBeTask,
    throws=(RfcToBe.DoesNotExist,),
    autoretry_for=(TemporaryPublicationError,),
)
def publish_rfctobe_task(self, rfctobe_id, expected_head):
    rfctobe = RfcToBe.objects.get(pk=rfctobe_id)
    publish_rfctobe(rfctobe, expected_head=expected_head)


@shared_task
def create_draft_repos_task():
    """Create repositories for all queued documents that have none yet.

    Documents whose repository already exists on GitHub are skipped. Other failures
    are logged and processing continues. Intended to be run manually from the
    periodic tasks admin.
    """
    if not draft_repo.is_enabled():
        logger.warning("Draft repos not created: PURPLE_GH_DRAFTS_WRITE_TOKEN is unset")
        return "Draft repos not created (no write token)"
    created = skipped = failed = 0
    for rfctobe in RfcToBe.objects.filter(
        disposition_id__in=("created", "in_progress"), repository=""
    ).order_by("pk"):
        try:
            repository = create_draft_repo(rfctobe)
        except DraftRepoExists as err:
            skipped += 1
            logger.info("Skipped %s: %s", rfctobe.name, err)
        except DraftRepoError as err:
            failed += 1
            logger.warning("Failed %s: %s", rfctobe.name, err)
        else:
            created += 1
            logger.info("Created %s", repository)
    summary = f"{created} created, {skipped} skipped (already exist), {failed} failed"
    logger.info("Draft repos: %s", summary)
    return f"Draft repos: {summary}"


@shared_task
def process_rfctobe_changes_for_queue_task():
    """Check for changes to in-progress RFCs and send notifications"""
    try:
        change_count = process_rfctobe_changes_for_queue()
        logger.info(f"Detected {change_count} RFC changes for queue")
        return f"Queue changes processed ({change_count} RFCs changed)"
    except SkippedChangeNotification as err:
        logger.info("RFC changes notification was skipped: %s", str(err))
        return f"Queue change processing skipped ({str(err)})"
    except Exception:
        logger.exception("Error in process_rfctobe_changes_for_queue_task")


@shared_task
def push_queue_to_datatracker_task():
    """Push the full public queue payload to Datatracker unconditionally."""
    try:
        notify_datatracker_queue()
    except Exception:
        logger.exception("Error in push_queue_to_datatracker_task")


@shared_task
def refresh_rfc_index_task():
    if rfcindex_is_dirty():
        logger.info("RFC index data has updates, refreshing")
        new_processed_time = timezone.now()
        refresh_rfc_index()
        mark_rfcindex_as_processed(new_processed_time)
    else:
        logger.debug("RFC index not updated, skipping")


@shared_task
def update_blocked_assignments_for_in_progress_rfcs_task():
    """Process all in_progress RfcToBe instances to apply blocked assignments"""
    for rfc in RfcToBe.objects.filter(disposition_id="in_progress"):
        update_block_reasons(rfc)


@with_rpcapi
@transaction.atomic
def _compute_deep_references(
    related_doc_id: int,
    *,
    rpcapi: rpcapi_client.PurpleApi,
) -> None:
    """Recompute all 2G and 3G not-received references for an RfcToBe source.

    Called when a 1G (not-received or refqueue) relationship is created or
    updated.  Deletes all existing auto-computed 2G/3G relationships for the
    source and rebuilds them from scratch, in one transaction so a failed
    Datatracker call keeps the previous relationships.
    """
    related_doc = RpcRelatedDocument.objects.select_related("source").get(
        pk=related_doc_id
    )
    source = related_doc.source

    # Delete all previously auto-computed 2G/3G relations — rebuild from scratch.
    RpcRelatedDocument.objects.filter(
        source=source,
        relationship__slug__in=[
            DocRelationshipName.NOT_RECEIVED_2G_RELATIONSHIP_SLUG,
            DocRelationshipName.NOT_RECEIVED_3G_RELATIONSHIP_SLUG,
        ],
    ).delete()

    # Fetch all current 1G relations for this source.
    refs_1g = list(
        RpcRelatedDocument.objects.filter(
            source=source,
            relationship__slug__in=[
                DocRelationshipName.NOT_RECEIVED_RELATIONSHIP_SLUG,
                DocRelationshipName.REFQUEUE_RELATIONSHIP_SLUG,
            ],
        ).select_related("target_document", "target_rfctobe__draft")
    )

    # IDs of drafts that already have an active RfcToBe
    received_dt_ids_list: set[int] = set(
        RfcToBe.objects.exclude(disposition_id="withdrawn")
        .filter(draft__datatracker_id__isnull=False)
        .values_list("draft__datatracker_id", flat=True)
    )

    # Seed received_dt_ids with all 1G target IDs so they are not re-added as 2G/3G.
    first_gen_dt_ids: set[int] = set()
    for ref in refs_1g:
        if (
            ref.target_document is not None
            and ref.target_document.datatracker_id is not None
        ):
            first_gen_dt_ids.add(ref.target_document.datatracker_id)
        elif (
            ref.target_rfctobe is not None
            and ref.target_rfctobe.draft is not None
            and ref.target_rfctobe.draft.datatracker_id is not None
        ):
            first_gen_dt_ids.add(ref.target_rfctobe.draft.datatracker_id)
    received_dt_ids: set[int] = received_dt_ids_list | first_gen_dt_ids

    # A 2G draft in the queue is not stored, but its own references can still be
    # missing, so it is walked for 3G like a stored one.
    walked_2g_ids: set[int] = set(first_gen_dt_ids)
    if source.draft is not None and source.draft.datatracker_id is not None:
        walked_2g_ids.add(source.draft.datatracker_id)

    for ref in refs_1g:
        if ref.target_document is not None:
            target_dt_id = ref.target_document.datatracker_id
        elif ref.target_rfctobe is not None and ref.target_rfctobe.draft is not None:
            target_dt_id = ref.target_rfctobe.draft.datatracker_id
        else:
            logger.warning("1G RpcRelatedDocument %d has no resolvable target", ref.pk)
            continue

        if target_dt_id is None:
            logger.warning(
                "1G RpcRelatedDocument %d target has no datatracker_id", ref.pk
            )
            continue

        with datatracker_api():
            refs_2g = rpcapi.get_draft_references(target_dt_id) or []
        walk_3g_ids: list[int] = []

        for ref_2g in refs_2g:
            # prevent duplicate processing of same 2G
            if ref_2g.id in received_dt_ids:
                if ref_2g.id in received_dt_ids_list and ref_2g.id not in walked_2g_ids:
                    walked_2g_ids.add(ref_2g.id)
                    walk_3g_ids.append(ref_2g.id)
                continue

            draft_2g = Document.objects.filter(
                datatracker_id=ref_2g.id
            ).first() or get_or_create_draft_by_name(ref_2g.name, rpcapi=rpcapi)
            if draft_2g is None:
                logger.warning(
                    "Could not get or create document for 2G reference %s (id=%d)",
                    ref_2g.name,
                    ref_2g.id,
                )
                continue

            RpcRelatedDocument.objects.get_or_create(
                source=source,
                relationship_id=DocRelationshipName.NOT_RECEIVED_2G_RELATIONSHIP_SLUG,
                target_document=draft_2g,
            )
            received_dt_ids.add(ref_2g.id)
            walk_3g_ids.append(ref_2g.id)

        for ref_2g_id in walk_3g_ids:
            with datatracker_api():
                refs_3g = rpcapi.get_draft_references(ref_2g_id) or []
            for ref_3g in refs_3g:
                if ref_3g.id in received_dt_ids:
                    continue

                draft_3g = Document.objects.filter(
                    datatracker_id=ref_3g.id
                ).first() or get_or_create_draft_by_name(ref_3g.name, rpcapi=rpcapi)
                if draft_3g is None:
                    logger.warning(
                        "Could not get or create document for 3G reference %s (id=%d)",
                        ref_3g.name,
                        ref_3g.id,
                    )
                    continue

                RpcRelatedDocument.objects.get_or_create(
                    source=source,
                    relationship_id=DocRelationshipName.NOT_RECEIVED_3G_RELATIONSHIP_SLUG,
                    target_document=draft_3g,
                )
                received_dt_ids.add(ref_3g.id)


@shared_task
def recompute_deep_references_task():
    """Recompute the 2G and 3G references of every active document.

    A document's 2G/3G references are otherwise only recomputed when its own 1G
    references change, not when documents further down the chain do.
    """
    recomputed = 0
    failed = 0
    for rfc in RfcToBe.objects.filter(
        disposition_id__in=DispositionName.ACTIVE_SLUGS
    ).order_by("pk"):
        ref_1g = RpcRelatedDocument.objects.filter(
            source=rfc,
            relationship__slug__in=[
                DocRelationshipName.NOT_RECEIVED_RELATIONSHIP_SLUG,
                DocRelationshipName.REFQUEUE_RELATIONSHIP_SLUG,
            ],
        ).first()
        if ref_1g is None:
            continue
        try:
            _compute_deep_references(ref_1g.pk)
            update_block_reasons(rfc)
        except Exception:
            logger.exception("Error recomputing deep references for rfc %s", rfc.pk)
            failed += 1
        else:
            recomputed += 1
    return f"Deep references recomputed: {recomputed} ok, {failed} failed"


@shared_task(base=RetryTask, autoretry_for=(DataTrackerUnavailable,))
def compute_deep_references_task(related_doc_id: int):
    """Celery task to asynchronously compute 2G and 3G not-received references."""
    try:
        _compute_deep_references(related_doc_id)
    except DataTrackerUnavailable:
        raise  # let autoretry_for retry the task
    except Exception as e:
        logger.error(
            "Error computing deep references for RpcRelatedDocument %d: %s",
            related_doc_id,
            str(e),
        )


class CrossrefSubmissionTask(RetryTask):
    max_retries = 4 * 24 * 3  # every 15 minutes for 3 days


@shared_task(
    bind=True,
    base=CrossrefSubmissionTask,
    throws=(
        RfcToBe.DoesNotExist,
        CrossrefError,
    ),
    autoretry_for=(CrossrefError,),
)
def crossref_submission_task(self, rfctobe_id):
    rfc_number = RfcToBe.objects.get(pk=rfctobe_id).rfc_number
    submit_to_crossref(rfc_number)
