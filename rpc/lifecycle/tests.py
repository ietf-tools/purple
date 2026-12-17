# Copyright The IETF Trust 2025-2026, All Rights Reserved
import json
from unittest.mock import MagicMock, patch

import jsonschema.exceptions
from django.test import TestCase
from django.utils import timezone
from rest_framework import serializers
from rpcapi_client import ApiException

from datatracker.factories import DatatrackerPersonFactory, DocumentFactory
from datatracker.utils.publication import missing_datatracker_persons
from rpc.factories import (
    AssignmentFactory,
    DispositionNameFactory,
    FinalApprovalFactory,
    LabelFactory,
    PublicationAttemptFactory,
    RfcAuthorFactory,
    RfcToBeActionHolderFactory,
    RfcToBeFactory,
    RpcPersonFactory,
    RpcRoleFactory,
    StreamNameFactory,
)
from rpc.models import (
    Assignment,
    BlockingReason,
    DocRelationshipName,
    Notification,
    PublicationAttempt,
    RfcToBe,
    RfcToBeBlockingReason,
    RpcRelatedDocument,
)

from .activities import (
    ENQUEUER,
    FIRST_EDITOR,
    FORMATTING,
    REF_CHECKER,
    complete_activities,
    pending_activities,
)
from .blocked_assignments import apply_manual_block, get_block_reasons
from .publication import (
    AmbiguousFilesError,
    MissingFilesError,
    PublicationError,
    _do_publish_rfctobe,
    begin_publication_attempt,
    choose_files,
    clear_publication_attempt,
    record_failed_publication_attempt,
    validate_ready_to_publish,
)
from .repo import Repository


class RepoTests(TestCase):
    def test_validate_manifest(self):
        repo = Repository()
        valid_manifest = {
            "publications": [
                {
                    "rfcNumber": 10000,
                    "files": [
                        {"type": "xml", "path": "toPublish/rfc10000.xml"},
                        {"type": "txt", "path": "toPublish/rfc10000.txt"},
                        {"type": "html", "path": "toPublish/rfc10000.html"},
                        {"type": "pdf", "path": "toPublish/rfc10000.pdf"},
                        {
                            "type": "notprepped",
                            "path": "toPublish/rfc10000.notprepped",
                        },
                    ],
                }
            ]
        }
        # Valid examples should not raise an exception
        try:
            repo.validate_manifest({"publications": []})  # empty publications array ok
            repo.validate_manifest(valid_manifest)  # actual valid publications is ok
            repo.validate_manifest(
                # valid publications manifest plus additional data is ok
                valid_manifest | {"someOtherKey": 27}
            )
        except Exception as err:
            # Treat exception as a fail rather than an error
            self.fail(f"Validation failed: {err}")

        # A couple invalid examples
        with self.assertRaises(jsonschema.exceptions.ValidationError):
            repo.validate_manifest({})  # no publications
        with self.assertRaises(jsonschema.exceptions.ValidationError):
            repo.validate_manifest({"someOtherKey": {}})  # still no publications
        with self.assertRaises(jsonschema.exceptions.ValidationError):
            repo.validate_manifest(
                # no files
                {"publications": [{"rfcNumber": 10000}]}
            )


class ActivitiesTests(TestCase):
    def assign(self, rfc_to_be, role_slug, state):
        return AssignmentFactory(
            rfc_to_be=rfc_to_be,
            role=RpcRoleFactory(slug=role_slug),
            state=state,
        )

    def test_complete_with_single_done_assignment(self):
        rfc_to_be = RfcToBeFactory()
        self.assign(rfc_to_be, "enqueuer", Assignment.State.DONE)
        self.assertEqual(complete_activities(rfc_to_be), {ENQUEUER})
        self.assertEqual(pending_activities(rfc_to_be), {FORMATTING, REF_CHECKER})

    def test_incomplete_until_all_assignments_done(self):
        rfc_to_be = RfcToBeFactory()
        self.assign(rfc_to_be, "enqueuer", Assignment.State.DONE)
        unfinished = self.assign(rfc_to_be, "enqueuer", Assignment.State.IN_PROGRESS)
        self.assertEqual(complete_activities(rfc_to_be), set())
        # enqueuer has Assignments, so it does not need one either
        self.assertEqual(pending_activities(rfc_to_be), set())

        unfinished.state = Assignment.State.DONE
        unfinished.save()
        self.assertEqual(complete_activities(rfc_to_be), {ENQUEUER})
        self.assertEqual(pending_activities(rfc_to_be), {FORMATTING, REF_CHECKER})

    def test_incomplete_regardless_of_assignment_order(self):
        rfc_to_be = RfcToBeFactory()
        self.assign(rfc_to_be, "enqueuer", Assignment.State.IN_PROGRESS)
        self.assign(rfc_to_be, "enqueuer", Assignment.State.DONE)
        self.assertEqual(complete_activities(rfc_to_be), set())
        self.assertEqual(pending_activities(rfc_to_be), set())

    def test_inactive_assignments_do_not_block_completion(self):
        rfc_to_be = RfcToBeFactory()
        self.assign(rfc_to_be, "enqueuer", Assignment.State.DONE)
        self.assign(rfc_to_be, "enqueuer", Assignment.State.WITHDRAWN)
        self.assign(rfc_to_be, "enqueuer", Assignment.State.CLOSED_FOR_HOLD)
        self.assertEqual(complete_activities(rfc_to_be), {ENQUEUER})
        self.assertEqual(pending_activities(rfc_to_be), {FORMATTING, REF_CHECKER})

    def test_prefetched_assignments_give_same_result(self):
        rfc_to_be = RfcToBeFactory()
        self.assign(rfc_to_be, "enqueuer", Assignment.State.DONE)
        self.assign(rfc_to_be, "formatting", Assignment.State.DONE)
        self.assign(rfc_to_be, "formatting", Assignment.State.ASSIGNED)
        prefetched = RfcToBe.objects.with_activity_assignments().get(pk=rfc_to_be.pk)
        with self.assertNumQueries(0):
            self.assertEqual(complete_activities(prefetched), {ENQUEUER})
            self.assertEqual(pending_activities(prefetched), {REF_CHECKER})

    def test_ref_checker_runs_beside_formatting(self):
        rfc_to_be = RfcToBeFactory()
        self.assign(rfc_to_be, "enqueuer", Assignment.State.DONE)
        # both branches open as soon as enqueuing is done
        self.assertEqual(pending_activities(rfc_to_be), {FORMATTING, REF_CHECKER})

        # formatting alone does not open first edit - ref checking must finish too
        self.assign(rfc_to_be, "formatting", Assignment.State.DONE)
        ref_check = self.assign(rfc_to_be, "ref_checker", Assignment.State.IN_PROGRESS)
        self.assertEqual(pending_activities(rfc_to_be), set())

        ref_check.state = Assignment.State.DONE
        ref_check.save()
        self.assertEqual(pending_activities(rfc_to_be), {FIRST_EDITOR})

    def test_no_pending_activities_in_terminal_disposition(self):
        for slug in ("published", "withdrawn"):
            with self.subTest(disposition=slug):
                rfc_to_be = RfcToBeFactory(
                    disposition=DispositionNameFactory(slug=slug)
                )
                self.assign(rfc_to_be, "enqueuer", Assignment.State.DONE)
                self.assertEqual(pending_activities(rfc_to_be), set())


class PublicationTests(TestCase):
    def test_begin_publication_attempt(self):
        rfc_to_be = RfcToBeFactory()
        assert isinstance(rfc_to_be, RfcToBe)
        self.assertIsNone(
            PublicationAttempt.objects.filter(rfc_to_be=rfc_to_be).first()
        )

        # nothing happening yet
        already_pending = begin_publication_attempt(rfc_to_be)
        self.assertFalse(already_pending)
        self.assertEqual(
            rfc_to_be.publicationattempt.status,
            PublicationAttempt.Status.PENDING,
        )

        # already pending now
        already_pending = begin_publication_attempt(rfc_to_be)
        self.assertTrue(already_pending)
        self.assertEqual(
            rfc_to_be.publicationattempt.status,
            PublicationAttempt.Status.PENDING,
        )

        # recover from failed attempt
        PublicationAttempt.objects.filter(rfc_to_be=rfc_to_be).update(
            status=PublicationAttempt.Status.FAILED
        )
        already_pending = begin_publication_attempt(rfc_to_be)
        self.assertFalse(already_pending)
        self.assertEqual(
            rfc_to_be.publicationattempt.status,
            PublicationAttempt.Status.PENDING,
        )

    def test_record_failed_publication_attempt(self):
        rfc_to_be = RfcToBeFactory()
        assert isinstance(rfc_to_be, RfcToBe)

        # normally we'd have a PENDING state already, but it should work even if
        # not, so let's test that way - it's easier
        record_failed_publication_attempt(rfc_to_be, "bad mojo")
        self.assertEqual(
            rfc_to_be.publicationattempt.status, PublicationAttempt.Status.FAILED
        )
        self.assertEqual(rfc_to_be.publicationattempt.detail, "bad mojo")

        # it's now FAILED - calling again overwrites the detail
        # (task re-run after worker restart)
        record_failed_publication_attempt(rfc_to_be, "worse mojo")
        rfc_to_be.publicationattempt.refresh_from_db()
        self.assertEqual(
            rfc_to_be.publicationattempt.status, PublicationAttempt.Status.FAILED
        )
        self.assertEqual(rfc_to_be.publicationattempt.detail, "worse mojo")

        # and now try from PENDING
        PublicationAttempt.objects.filter(rfc_to_be=rfc_to_be).update(
            status=PublicationAttempt.Status.PENDING,
            detail="",
        )
        record_failed_publication_attempt(rfc_to_be, "bad mojo")
        rfc_to_be.publicationattempt.refresh_from_db()
        self.assertEqual(
            rfc_to_be.publicationattempt.status, PublicationAttempt.Status.FAILED
        )
        self.assertEqual(rfc_to_be.publicationattempt.detail, "bad mojo")

    def test_clear_failed_publication_attempt(self):
        rfctobes = [pa.rfc_to_be for pa in PublicationAttemptFactory.create_batch(2)]
        self.assertEqual(PublicationAttempt.objects.count(), 2)
        clear_publication_attempt(rfctobes[0])
        self.assertEqual(PublicationAttempt.objects.count(), 1)
        self.assertEqual(PublicationAttempt.objects.first().rfc_to_be, rfctobes[1])


ALL_FILES = [
    {"type": "xml", "path": "rfc10000.xml"},
    {"type": "txt", "path": "rfc10000.txt"},
    {"type": "html", "path": "rfc10000.html"},
    {"type": "pdf", "path": "rfc10000.pdf"},
    {"type": "notprepped", "path": "rfc10000.notprepped.xml"},
]


class ValidateReadyToPublishTests(TestCase):
    def setUp(self):
        self.rfc = RfcToBeFactory(rfc_number=9999, repository="ietf-tools/example")
        AssignmentFactory(
            rfc_to_be=self.rfc,
            role=RpcRoleFactory(slug="publisher"),
            state=Assignment.State.IN_PROGRESS,
        )
        FinalApprovalFactory(rfc_to_be=self.rfc, approved=timezone.now())

    def _block(self):
        return RfcToBeBlockingReason.objects.create(
            rfc_to_be=self.rfc,
            reason=BlockingReason.objects.get(slug=BlockingReason.LABEL_STREAM_HOLD),
        )

    def test_ready_document_passes(self):
        validate_ready_to_publish(self.rfc)

    def test_open_block_reason_refuses(self):
        self._block()
        with self.assertRaises(serializers.ValidationError) as ctx:
            validate_ready_to_publish(self.rfc)
        self.assertEqual(
            ctx.exception.get_codes(), {"non_field_errors": "rfctobe-blocked"}
        )

    def test_resolved_block_reason_passes(self):
        reason = self._block()
        reason.resolved = timezone.now()
        reason.save()
        validate_ready_to_publish(self.rfc)


class ChooseFilesTests(TestCase):
    def test_valid(self):
        result = choose_files(ALL_FILES)
        self.assertEqual(result["xml"], "rfc10000.xml")
        self.assertEqual(result["txt"], "rfc10000.txt")
        self.assertEqual(result["html"], "rfc10000.html")
        self.assertEqual(result["pdf"], "rfc10000.pdf")
        self.assertEqual(result["notprepped"], "rfc10000.notprepped.xml")

    def test_missing_file_raises(self):
        # Only xml present — all others missing
        with self.assertRaises(MissingFilesError):
            choose_files([{"type": "xml", "path": "rfc10000.xml"}])

    def test_missing_single_file_raises(self):
        # All but pdf
        files = [f for f in ALL_FILES if f["type"] != "pdf"]
        with self.assertRaises(MissingFilesError) as ctx:
            choose_files(files)
        self.assertIn("pdf", str(ctx.exception))

    def test_ambiguous_file_raises(self):
        files = ALL_FILES + [{"type": "xml", "path": "rfc10000-v2.xml"}]
        with self.assertRaises(AmbiguousFilesError) as ctx:
            choose_files(files)
        self.assertIn("xml", str(ctx.exception))


class PublishRfcToBeTests(TestCase):
    RFC_NUMBER = 10000
    EXPECTED_HEAD = "abc1234"

    def _make_rfctobe(self):
        return RfcToBeFactory(rfc_number=self.RFC_NUMBER, repository="org/repo")

    def _make_mock_repo(self, files):
        mock_repo = MagicMock()
        mock_repo.ref = self.EXPECTED_HEAD
        mock_repo.get_manifest.return_value = {
            "publications": [{"rfcNumber": self.RFC_NUMBER, "files": files}]
        }
        return mock_repo

    def test_validation_failure_marks_attempt_failed(self):
        rfctobe = self._make_rfctobe()
        PublicationAttempt.objects.create(
            rfc_to_be=rfctobe, status=PublicationAttempt.Status.PENDING
        )

        with (
            patch(
                "rpc.lifecycle.publication.validate_ready_to_publish",
                side_effect=serializers.ValidationError(
                    {"non_field_errors": "no publisher assigned"},
                    code="rfctobe-no-publisher",
                ),
            ),
            patch("rpc.lifecycle.publication.GithubRepository"),
        ):
            _do_publish_rfctobe(rfctobe, self.EXPECTED_HEAD, rpcapi=MagicMock())

        rfctobe.publicationattempt.refresh_from_db()
        self.assertEqual(
            rfctobe.publicationattempt.status, PublicationAttempt.Status.FAILED
        )
        self.assertIn("no publisher assigned", rfctobe.publicationattempt.detail)

    def test_missing_files_marks_attempt_failed(self):
        rfctobe = self._make_rfctobe()
        PublicationAttempt.objects.create(
            rfc_to_be=rfctobe, status=PublicationAttempt.Status.PENDING
        )
        mock_repo = self._make_mock_repo(
            [
                {"type": "xml", "path": "rfc10000.xml"}
            ]  # missing txt, html, pdf, notprepped
        )
        with (
            patch("rpc.lifecycle.publication.validate_ready_to_publish"),
            patch("rpc.lifecycle.publication.GithubRepository", return_value=mock_repo),
        ):
            _do_publish_rfctobe(rfctobe, self.EXPECTED_HEAD, rpcapi=MagicMock())

        rfctobe.publicationattempt.refresh_from_db()
        self.assertEqual(
            rfctobe.publicationattempt.status, PublicationAttempt.Status.FAILED
        )
        self.assertIn("Missing files", rfctobe.publicationattempt.detail)

    def test_ambiguous_files_marks_attempt_failed(self):
        rfctobe = self._make_rfctobe()
        PublicationAttempt.objects.create(
            rfc_to_be=rfctobe, status=PublicationAttempt.Status.PENDING
        )
        mock_repo = self._make_mock_repo(
            ALL_FILES + [{"type": "xml", "path": "rfc10000-alt.xml"}]
        )
        with (
            patch("rpc.lifecycle.publication.validate_ready_to_publish"),
            patch("rpc.lifecycle.publication.GithubRepository", return_value=mock_repo),
        ):
            _do_publish_rfctobe(rfctobe, self.EXPECTED_HEAD, rpcapi=MagicMock())

        rfctobe.publicationattempt.refresh_from_db()
        self.assertEqual(
            rfctobe.publicationattempt.status, PublicationAttempt.Status.FAILED
        )
        self.assertIn("More than one of", rfctobe.publicationattempt.detail)

    def test_upload_failure_raises_publication_error(self):
        """After publish_rfc_metadata succeeds, upload failure raises
        PublicationError."""
        rfctobe = self._make_rfctobe()
        PublicationAttempt.objects.create(
            rfc_to_be=rfctobe, status=PublicationAttempt.Status.PENDING
        )

        mock_repo = self._make_mock_repo(ALL_FILES)
        mock_repo.get_file.return_value.__enter__ = MagicMock()
        mock_repo.get_file.return_value.__exit__ = MagicMock(return_value=False)
        mock_repo.get_file.return_value.chunks.return_value = [b"data"]

        with (
            patch("rpc.lifecycle.publication.validate_ready_to_publish"),
            patch("rpc.lifecycle.publication.GithubRepository", return_value=mock_repo),
            patch("rpc.lifecycle.publication.publish_rfc_metadata"),
            patch(
                "rpc.lifecycle.publication.upload_rfc_contents",
                side_effect=RuntimeError("upload failed"),
            ),
            self.assertRaises(PublicationError) as ctx,
        ):
            _do_publish_rfctobe(rfctobe, self.EXPECTED_HEAD, rpcapi=MagicMock())

        self.assertIn("uploading its files failed", str(ctx.exception))

    def test_datatracker_rejection_names_the_field(self):
        rfctobe = self._make_rfctobe()
        PublicationAttempt.objects.create(
            rfc_to_be=rfctobe, status=PublicationAttempt.Status.PENDING
        )
        mock_repo = self._make_mock_repo(ALL_FILES)
        mock_repo.get_file.return_value.chunks.return_value = [b"data"]
        rejection = ApiException(
            status=400,
            body=json.dumps(
                {
                    "type": "validation_error",
                    "errors": [
                        {
                            "code": "does_not_exist",
                            "detail": 'Invalid pk "159695" - object does not exist.',
                            "attr": "authors.0.person",
                        }
                    ],
                }
            ),
        )

        with (
            patch("rpc.lifecycle.publication.validate_ready_to_publish"),
            patch("rpc.lifecycle.publication.GithubRepository", return_value=mock_repo),
            patch(
                "rpc.lifecycle.publication.publish_rfc_metadata",
                side_effect=rejection,
            ),
            self.assertRaises(PublicationError) as ctx,
        ):
            _do_publish_rfctobe(rfctobe, self.EXPECTED_HEAD, rpcapi=MagicMock())

        self.assertEqual(
            str(ctx.exception),
            'authors.0.person: Invalid pk "159695" - object does not exist.',
        )


class MissingDatatrackerPersonsTests(TestCase):
    def _rpcapi(self, existing_ids):
        rpcapi = MagicMock()
        rpcapi.get_persons.side_effect = lambda ids: [
            MagicMock(id=pid) for pid in ids if pid in existing_ids
        ]
        return rpcapi

    def test_reports_deleted_author_and_iesg_contact(self):
        rfctobe = RfcToBeFactory(
            iesg_contact=DatatrackerPersonFactory(datatracker_id=900003)
        )
        RfcAuthorFactory(
            rfc_to_be=rfctobe,
            order=1,
            titlepage_name="A. Present",
            datatracker_person=DatatrackerPersonFactory(datatracker_id=900001),
        )
        RfcAuthorFactory(
            rfc_to_be=rfctobe,
            order=2,
            titlepage_name="B. Deleted",
            datatracker_person=DatatrackerPersonFactory(datatracker_id=900002),
        )

        self.assertEqual(
            missing_datatracker_persons(rfctobe, rpcapi=self._rpcapi({900001})),
            [
                "Author 2 (B. Deleted): datatracker person 900002 no longer exists",
                "IESG contact: datatracker person 900003 no longer exists",
            ],
        )

    def test_iesg_contact_outside_ietf_stream_is_not_checked(self):
        rfctobe = RfcToBeFactory(
            stream=StreamNameFactory(slug="iab"),
            iesg_contact=DatatrackerPersonFactory(datatracker_id=900003),
        )
        rpcapi = self._rpcapi(set())

        self.assertEqual(missing_datatracker_persons(rfctobe, rpcapi=rpcapi), [])
        rpcapi.get_persons.assert_not_called()


class BlockedDispositionTests(TestCase):
    """A document is only blocked while there is still work to block."""

    def _rfc_that_would_block(self, disposition_slug):
        rfc = RfcToBeFactory(
            disposition=DispositionNameFactory(slug=disposition_slug),
        )
        # An active formatting assignment, and somebody still holding an action.
        AssignmentFactory(
            rfc_to_be=rfc,
            role=RpcRoleFactory(slug="formatting"),
            state=Assignment.State.IN_PROGRESS,
        )
        RfcToBeActionHolderFactory(target_rfctobe=rfc, completed=None)
        return rfc

    def test_in_progress_document_blocks(self):
        rfc = self._rfc_that_would_block("in_progress")
        self.assertTrue(get_block_reasons(rfc), "an in-flight document should block")

    def test_published_document_never_blocks(self):
        rfc = self._rfc_that_would_block("published")
        self.assertEqual(
            get_block_reasons(rfc),
            set(),
            "a published document has no work left to block",
        )

    def test_withdrawn_document_never_blocks(self):
        rfc = self._rfc_that_would_block("withdrawn")
        self.assertEqual(get_block_reasons(rfc), set())

    def test_created_document_blocks(self):
        """created is an active disposition, so the rule must not catch it."""
        rfc = self._rfc_that_would_block("created")
        self.assertTrue(get_block_reasons(rfc))


class BlockReasonSyncTests(TestCase):
    """While a document stays blocked, its stored reasons follow the current ones."""

    def setUp(self):
        self.rfc = RfcToBeFactory(
            disposition=DispositionNameFactory(slug="in_progress")
        )
        self.author_input = LabelFactory(slug="author-input-required")
        self.stream_hold = LabelFactory(slug="stream-hold")

    def change_labels(self, add=(), remove=()):
        with self.captureOnCommitCallbacks(execute=True):
            for label in add:
                self.rfc.labels.add(label)
            for label in remove:
                self.rfc.labels.remove(label)

    def active_reasons(self):
        return set(
            RfcToBeBlockingReason.objects.filter(
                rfc_to_be=self.rfc, resolved__isnull=True
            ).values_list("reason_id", flat=True)
        )

    def test_one_label_block_replaced_by_another(self):
        self.change_labels(add=[self.author_input])
        self.assertEqual(
            self.active_reasons(), {BlockingReason.LABEL_AUTHOR_INPUT_REQUIRED}
        )
        self.change_labels(add=[self.stream_hold])
        self.change_labels(remove=[self.author_input])

        self.assertEqual(self.active_reasons(), {BlockingReason.LABEL_STREAM_HOLD})
        self.assertTrue(
            RfcToBeBlockingReason.objects.filter(
                rfc_to_be=self.rfc,
                reason_id=BlockingReason.LABEL_AUTHOR_INPUT_REQUIRED,
                resolved__isnull=False,
            ).exists()
        )

    def test_replaced_reason_ends_when_the_new_one_starts(self):
        self.change_labels(add=[self.author_input])

        self.change_labels(add=[self.stream_hold], remove=[self.author_input])

        reasons = RfcToBeBlockingReason.objects.filter(rfc_to_be=self.rfc)
        resolved = reasons.get(reason_id=BlockingReason.LABEL_AUTHOR_INPUT_REQUIRED)
        started = reasons.get(reason_id=BlockingReason.LABEL_STREAM_HOLD)
        self.assertEqual(resolved.resolved, started.since_when)

    def test_manual_hold_outlasts_automatic_reasons(self):
        apply_manual_block(self.rfc, comment="waiting")
        self.change_labels(add=[self.author_input])
        self.assertEqual(
            self.active_reasons(),
            {BlockingReason.MANUAL_HOLD, BlockingReason.LABEL_AUTHOR_INPUT_REQUIRED},
        )

        self.change_labels(remove=[self.author_input])

        self.assertEqual(self.active_reasons(), {BlockingReason.MANUAL_HOLD})

    def test_block_starts_with_its_reason_already_stored(self):
        RfcToBeBlockingReason.objects.create(
            rfc_to_be=self.rfc, reason_id=BlockingReason.LABEL_AUTHOR_INPUT_REQUIRED
        )

        self.change_labels(add=[self.author_input])

        self.assertEqual(
            RfcToBeBlockingReason.objects.filter(
                rfc_to_be=self.rfc, resolved__isnull=True
            ).count(),
            1,
        )
        self.assertEqual(
            self.active_reasons(), {BlockingReason.LABEL_AUTHOR_INPUT_REQUIRED}
        )


class IanaHoldTests(TestCase):
    """IANA actions not completed hold the document once first edit is done."""

    def setUp(self):
        self.rfc = RfcToBeFactory(
            disposition=DispositionNameFactory(slug="in_progress"),
            iana_status=RfcToBe.IanaStatus.NOT_COMPLETED,
        )
        for slug in ("formatting", "ref_checker"):
            AssignmentFactory(
                rfc_to_be=self.rfc,
                role=RpcRoleFactory(slug=slug),
                state=Assignment.State.DONE,
            )

    def test_not_completed_does_not_block_first_edit(self):
        AssignmentFactory(
            rfc_to_be=self.rfc,
            role=RpcRoleFactory(slug="first_editor"),
            state=Assignment.State.IN_PROGRESS,
        )

        self.assertEqual(get_block_reasons(self.rfc), set())

    def test_not_completed_blocks_after_first_edit(self):
        AssignmentFactory(
            rfc_to_be=self.rfc,
            role=RpcRoleFactory(slug="first_editor"),
            state=Assignment.State.DONE,
        )

        self.assertEqual(get_block_reasons(self.rfc), {BlockingReason.LABEL_IANA_HOLD})


class FinalReviewBlockingTests(TestCase):
    """Unfinished final approvals block the final review stage."""

    def setUp(self):
        self.rfc = RfcToBeFactory(
            disposition=DispositionNameFactory(slug="in_progress")
        )
        for slug in (
            "enqueuer",
            "formatting",
            "ref_checker",
            "first_editor",
            "second_editor",
        ):
            AssignmentFactory(
                rfc_to_be=self.rfc,
                role=RpcRoleFactory(slug=slug),
                state=Assignment.State.DONE,
            )
        self.final_review = AssignmentFactory(
            rfc_to_be=self.rfc,
            role=RpcRoleFactory(slug="final_review_editor"),
            person=RpcPersonFactory(),
            state=Assignment.State.IN_PROGRESS,
        )

    def test_unfinished_final_approval_blocks(self):
        FinalApprovalFactory(rfc_to_be=self.rfc)

        self.assertEqual(
            get_block_reasons(self.rfc), {BlockingReason.FINAL_APPROVAL_PENDING}
        )

    def test_label_reason_listed_with_final_review_reasons(self):
        FinalApprovalFactory(rfc_to_be=self.rfc)
        RfcToBeActionHolderFactory(target_rfctobe=self.rfc, completed=None)
        self.rfc.labels.add(LabelFactory(slug="tools-issue"))

        self.assertEqual(
            get_block_reasons(self.rfc),
            {
                BlockingReason.FINAL_APPROVAL_PENDING,
                BlockingReason.ACTION_HOLDER_ACTIVE,
                BlockingReason.TOOLS_ISSUE,
            },
        )

    def test_extref_hold_and_missing_2g_reference_block_after_formatting(self):
        self.rfc.labels.add(LabelFactory(slug="extref-hold"))
        relationship, _ = DocRelationshipName.objects.get_or_create(
            slug=DocRelationshipName.NOT_RECEIVED_2G_RELATIONSHIP_SLUG,
            defaults={"name": "not received 2g", "desc": ""},
        )
        RpcRelatedDocument.objects.create(
            source=self.rfc,
            relationship=relationship,
            target_document=DocumentFactory(pages=1),
        )

        self.assertEqual(
            get_block_reasons(self.rfc),
            {
                BlockingReason.LABEL_EXTREF_HOLD,
                BlockingReason.REFERENCE_NOT_RECEIVED_2G,
            },
        )

    def test_new_version_pending_label_blocks(self):
        self.rfc.labels.add(LabelFactory(slug="new-version-pending"))

        self.assertEqual(
            get_block_reasons(self.rfc), {BlockingReason.LABEL_NEW_VERSION_PENDING}
        )

    def test_finished_final_approval_does_not_block(self):
        FinalApprovalFactory(rfc_to_be=self.rfc, approved=timezone.now())

        self.assertEqual(get_block_reasons(self.rfc), set())

    def open_reasons(self):
        return set(
            RfcToBeBlockingReason.objects.filter(
                rfc_to_be=self.rfc, resolved__isnull=True
            ).values_list("reason_id", flat=True)
        )

    def test_block_lasts_until_approved(self):
        with self.captureOnCommitCallbacks(execute=True):
            approval = FinalApprovalFactory(rfc_to_be=self.rfc)

        self.assertEqual(self.open_reasons(), {BlockingReason.FINAL_APPROVAL_PENDING})

        with self.captureOnCommitCallbacks(execute=True):
            approval.approved = timezone.now()
            approval.save()

        self.assertEqual(self.open_reasons(), set())
        self.assertTrue(
            Notification.objects.filter(
                event_type=Notification.EventType.UNBLOCKED, rfc_to_be=self.rfc
            ).exists()
        )

    def test_block_leaves_assignments_unchanged(self):
        with self.captureOnCommitCallbacks(execute=True):
            FinalApprovalFactory(rfc_to_be=self.rfc)

        self.final_review.refresh_from_db()
        self.assertEqual(self.final_review.state, Assignment.State.IN_PROGRESS)
        self.assertFalse(self.rfc.assignment_set.filter(role__slug="blocked").exists())

    def test_assignment_can_finish_while_blocked(self):
        with self.captureOnCommitCallbacks(execute=True):
            FinalApprovalFactory(rfc_to_be=self.rfc)

        with self.captureOnCommitCallbacks(execute=True):
            self.final_review.state = Assignment.State.DONE
            self.final_review.save()

        self.final_review.refresh_from_db()
        self.assertEqual(self.final_review.state, Assignment.State.DONE)

    def test_manual_hold_keeps_document_blocked(self):
        apply_manual_block(self.rfc, comment="waiting")
        with self.captureOnCommitCallbacks(execute=True):
            approval = FinalApprovalFactory(rfc_to_be=self.rfc)
        with self.captureOnCommitCallbacks(execute=True):
            approval.approved = timezone.now()
            approval.save()

        self.assertEqual(self.open_reasons(), {BlockingReason.MANUAL_HOLD})
        self.assertFalse(
            Notification.objects.filter(
                event_type=Notification.EventType.UNBLOCKED, rfc_to_be=self.rfc
            ).exists()
        )
        self.final_review.refresh_from_db()
        self.assertEqual(self.final_review.state, Assignment.State.IN_PROGRESS)
