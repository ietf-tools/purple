# Copyright The IETF Trust 2026, All Rights Reserved
from unittest.mock import Mock, patch

import rpcapi_client
from celery.exceptions import Retry
from django.test import TestCase

from datatracker.factories import DocumentFactory
from datatracker.rpcapi import DataTrackerUnavailable
from rpc.factories import RfcToBeFactory
from rpc.lifecycle.blocked_assignments import get_block_reasons
from rpc.lifecycle.notifications import SkippedChangeNotification
from rpc.models import BlockingReason, DocRelationshipName, RpcRelatedDocument
from rpc.tasks import (
    _compute_deep_references,
    compute_deep_references_task,
    process_rfctobe_changes_for_queue_task,
    recompute_deep_references_task,
)


class ProcessRfctobeChangesForQueueTaskTests(TestCase):
    def test_reports_skipped_notification(self):
        with patch(
            "rpc.tasks.process_rfctobe_changes_for_queue",
            side_effect=SkippedChangeNotification("mock skip msg"),
        ):
            retval = process_rfctobe_changes_for_queue_task()
        self.assertIn("Queue change processing skipped", retval)
        self.assertIn("mock skip msg", retval)


class ComputeDeepReferencesTests(TestCase):
    def setUp(self):
        self.source = RfcToBeFactory(draft__datatracker_id=1)
        self.queued_1g = RfcToBeFactory(draft__datatracker_id=2)
        self.queued_2g = RfcToBeFactory(draft__datatracker_id=3)
        self.ref_1g = RpcRelatedDocument.objects.create(
            source=self.source,
            relationship_id=DocRelationshipName.REFQUEUE_RELATIONSHIP_SLUG,
            target_rfctobe=self.queued_1g,
        )

    def compute(self, refs_by_id):
        rpcapi = Mock()
        rpcapi.get_draft_references.side_effect = lambda dt_id: [
            rpcapi_client.Reference(id=ref_id, name=f"draft-{ref_id}")
            for ref_id in refs_by_id.get(dt_id, [])
        ]
        _compute_deep_references(self.ref_1g.pk, rpcapi=rpcapi)

    def deep_refs(self):
        return set(
            RpcRelatedDocument.objects.filter(
                source=self.source,
                relationship__slug__in=[
                    DocRelationshipName.NOT_RECEIVED_2G_RELATIONSHIP_SLUG,
                    DocRelationshipName.NOT_RECEIVED_3G_RELATIONSHIP_SLUG,
                ],
            ).values_list("relationship__slug", "target_document__datatracker_id")
        )

    def test_missing_reference_behind_queued_2g_is_3g(self):
        missing = DocumentFactory(datatracker_id=4, name="draft-4", pages=1)

        self.compute({2: [3], 3: [4, 2]})

        self.assertEqual(
            self.deep_refs(),
            {
                (
                    DocRelationshipName.NOT_RECEIVED_3G_RELATIONSHIP_SLUG,
                    missing.datatracker_id,
                )
            },
        )
        self.assertIn(
            BlockingReason.REFERENCE_NOT_RECEIVED_3G, get_block_reasons(self.source)
        )

    def test_missing_2g_is_stored(self):
        missing = DocumentFactory(datatracker_id=5, name="draft-5", pages=1)

        self.compute({2: [5]})

        self.assertEqual(
            self.deep_refs(),
            {
                (
                    DocRelationshipName.NOT_RECEIVED_2G_RELATIONSHIP_SLUG,
                    missing.datatracker_id,
                )
            },
        )

    def test_datatracker_failure_keeps_existing_references(self):
        missing = DocumentFactory(datatracker_id=5, name="draft-5", pages=1)
        RpcRelatedDocument.objects.create(
            source=self.source,
            relationship_id=DocRelationshipName.NOT_RECEIVED_2G_RELATIONSHIP_SLUG,
            target_document=missing,
        )
        rpcapi = Mock()
        rpcapi.get_draft_references.side_effect = rpcapi_client.ApiException(status=503)

        with self.assertRaises(DataTrackerUnavailable):
            _compute_deep_references(self.ref_1g.pk, rpcapi=rpcapi)

        self.assertEqual(
            self.deep_refs(),
            {
                (
                    DocRelationshipName.NOT_RECEIVED_2G_RELATIONSHIP_SLUG,
                    missing.datatracker_id,
                )
            },
        )

    def test_task_retries_when_datatracker_unavailable(self):
        with (
            patch(
                "rpc.tasks._compute_deep_references",
                side_effect=DataTrackerUnavailable,
            ),
            patch.object(
                compute_deep_references_task, "retry", side_effect=Retry
            ) as retry,
        ):
            compute_deep_references_task.apply(args=[self.ref_1g.pk])

        retry.assert_called_once()

    def test_queued_2g_with_received_references_adds_nothing(self):
        self.compute({2: [3], 3: [1, 2]})

        self.assertEqual(self.deep_refs(), set())


class RecomputeDeepReferencesTaskTests(TestCase):
    def test_recomputes_documents_with_1g_references(self):
        source = RfcToBeFactory(draft__datatracker_id=1)
        target = RfcToBeFactory(draft__datatracker_id=2)
        RfcToBeFactory(draft__datatracker_id=3)
        missing = DocumentFactory(datatracker_id=4, name="draft-4", pages=1)
        RpcRelatedDocument.objects.create(
            source=source,
            relationship_id=DocRelationshipName.REFQUEUE_RELATIONSHIP_SLUG,
            target_rfctobe=target,
        )
        refs_by_id = {2: [3], 3: [4]}
        rpcapi = Mock()
        rpcapi.get_draft_references.side_effect = lambda dt_id: [
            rpcapi_client.Reference(id=ref_id, name=f"draft-{ref_id}")
            for ref_id in refs_by_id.get(dt_id, [])
        ]

        with patch("datatracker.rpcapi.get_rpcapi_client", return_value=rpcapi):
            retval = recompute_deep_references_task()

        self.assertEqual(retval, "Deep references recomputed: 1 ok, 0 failed")
        self.assertTrue(
            RpcRelatedDocument.objects.filter(
                source=source,
                relationship_id=DocRelationshipName.NOT_RECEIVED_3G_RELATIONSHIP_SLUG,
                target_document=missing,
            ).exists()
        )
        self.assertTrue(
            source.rfctobeblockingreason_set.filter(
                reason_id=BlockingReason.REFERENCE_NOT_RECEIVED_3G,
                resolved__isnull=True,
            ).exists()
        )
