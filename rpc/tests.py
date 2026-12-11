# Copyright The IETF Trust 2023, All Rights Reserved

import json
from datetime import date, timedelta
from unittest.mock import MagicMock, patch

import rpcapi_client
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.exceptions import NotFound

from datatracker.factories import DatatrackerPersonFactory, DocumentFactory
from datatracker.models import Document
from rpc.models import (
    AdditionalEmail,
    ApprovalLogMessage,
    Assignment,
    BlockingReason,
    Cluster,
    ClusterMember,
    ClusterNote,
    DocRelationshipName,
    EditorialNote,
    FinalApproval,
    Notification,
    NotificationReadMarker,
    RfcAuthor,
    RfcToBe,
    RfcToBeBlockingReason,
    RpcDocumentComment,
    RpcPerson,
    RpcProcessingPeriod,
    RpcRelatedDocument,
    RpcRole,
)

from .api import (
    _rfc_list,
    apply_submission_cluster_membership,
    resolve_rfctobe,
)
from .factories import (
    AssignmentFactory,
    ClusterFactory,
    DispositionNameFactory,
    FinalApprovalFactory,
    LabelFactory,
    RfcAuthorFactory,
    RfcToBeActionHolderFactory,
    RfcToBeFactory,
    RpcPersonFactory,
    RpcRoleFactory,
    SourceFormatNameFactory,
    StdLevelNameFactory,
    StreamNameFactory,
    TlpBoilerplateChoiceNameFactory,
    UnusableRfcNumberFactory,
)
from .lifecycle.blocked_assignments import (
    _sync_block_reasons,
    apply_blocked_assignment_for_rfc,
    apply_manual_block,
    apply_manual_unblock,
    get_block_reasons,
)
from .lifecycle.final_approvals import (
    drop_pending_final_approvals_for_author,
    ensure_final_approval_for_author,
)
from .utils import next_rfc_number

# Minimal data that rpcapi_client.FullDraft.from_json() accepts


class GetRfcToBeForDraftNameTests(TestCase):
    def test_returns_match(self):
        rfctobe = RfcToBeFactory()
        result = resolve_rfctobe(rfctobe.draft.name)
        self.assertEqual(result, rfctobe)

    def test_raises_not_found_when_missing(self):
        with self.assertRaises(NotFound):
            resolve_rfctobe("draft-does-not-exist")

    def test_prefers_non_withdrawn_when_multiple(self):
        withdrawn = DispositionNameFactory(slug="withdrawn")
        active = RfcToBeFactory()
        # Create a withdrawn duplicate sharing the same draft
        RfcToBeFactory(draft=active.draft, disposition=withdrawn)
        result = resolve_rfctobe(active.draft.name)
        self.assertEqual(result, active)

    def test_falls_back_to_withdrawn_when_only_option(self):
        withdrawn = DispositionNameFactory(slug="withdrawn")
        rfctobe = RfcToBeFactory(disposition=withdrawn)
        result = resolve_rfctobe(rfctobe.draft.name)
        self.assertEqual(result, rfctobe)


class UtilsTests(TestCase):
    def test_next_rfc_number(self):
        self.assertEqual(next_rfc_number(), [1])
        self.assertEqual(next_rfc_number(2), [1, 2])
        self.assertEqual(next_rfc_number(5), [1, 2, 3, 4, 5])

        UnusableRfcNumberFactory(number=1)
        self.assertEqual(next_rfc_number(), [2])
        self.assertEqual(next_rfc_number(2), [2, 3])
        self.assertEqual(next_rfc_number(5), [2, 3, 4, 5, 6])

        RfcToBeFactory(rfc_number=2)
        self.assertEqual(next_rfc_number(), [3])
        self.assertEqual(next_rfc_number(2), [3, 4])
        self.assertEqual(next_rfc_number(5), [3, 4, 5, 6, 7])

        # Need the equivalent test to avoid collisions woth datatracker RFC numbers
        # DocAliasFactory(name="rfc3")
        # self.assertEqual(next_rfc_number(), [4])
        # self.assertEqual(next_rfc_number(2), [4, 5])
        # self.assertEqual(next_rfc_number(5), [4, 5, 6, 7, 8])

        # next_rfc_number is not done until this one passes!
        # UnusableRfcNumberFactory(number=6)
        # self.assertEqual(next_rfc_number(), [4])
        # self.assertEqual(next_rfc_number(2), [4, 5])
        # self.assertEqual(next_rfc_number(5), [7, 8, 9, 10, 11])


@patch("rpc.serializers.compute_deep_references_task")
class RelatedDocumentClusterSyncTests(TestCase):
    def setUp(self):
        self.relationship, _ = DocRelationshipName.objects.get_or_create(
            slug="updates",
            defaults={
                "name": "Updates",
                "desc": "",
            },
        )
        self.user = get_user_model().objects.create_user(
            username="test-user",
            password="test-password",
            name="Test User",
        )
        self.client.force_login(self.user)

    def test_create_related_document_creates_new_cluster_for_source_and_target(
        self, mock_task
    ):
        ClusterFactory(number=7)
        source = RfcToBeFactory(draft__name="draft-source-doc")
        target = RfcToBeFactory(draft__name="draft-target-doc")

        response = self.client.post(
            reverse(
                "documents-related-list", kwargs={"draft_name": "draft-source-doc"}
            ),
            data=json.dumps(
                {
                    "source": source.id,
                    "relationship": "refqueue",
                    "target_draft_name": target.draft.name,
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 201, response.content)

        source.refresh_from_db()
        target.refresh_from_db()

        self.assertIsNotNone(source.cluster)
        self.assertEqual(source.cluster.number, 8)  # expect incremented cluster number
        self.assertEqual(target.cluster.number, source.cluster.number)

    def test_create_related_document_adds_target_to_existing_source_cluster(
        self, mock_task
    ):
        source = RfcToBeFactory(draft__name="draft-source-doc")
        target = RfcToBeFactory(draft__name="draft-target-doc")
        cluster = ClusterFactory(number=11)
        cluster.docs.add(source.draft, through_defaults={"order": 1})

        response = self.client.post(
            reverse(
                "documents-related-list", kwargs={"draft_name": "draft-source-doc"}
            ),
            data=json.dumps(
                {
                    "source": source.id,
                    "relationship": "refqueue",
                    "target_draft_name": target.draft.name,
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 201, response.content)

        target.refresh_from_db()
        self.assertEqual(target.cluster.number, cluster.number)

    def test_create_related_document_by_rfc_number_without_draft(self, mock_task):
        DocRelationshipName.objects.get_or_create(
            slug="obs", defaults={"name": "Obsoletes", "desc": ""}
        )
        source = RfcToBeFactory(draft__name="draft-source-doc")
        target = RfcToBeFactory(draft=None, rfc_number=1846)

        response = self.client.post(
            reverse(
                "documents-related-list", kwargs={"draft_name": "draft-source-doc"}
            ),
            data=json.dumps(
                {
                    "source": source.id,
                    "relationship": "obs",
                    "target_rfc_number": 1846,
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 201, response.content)
        related = RpcRelatedDocument.objects.get(source=source)
        self.assertEqual(related.relationship.slug, "obs")
        self.assertEqual(related.target_rfctobe, target)
        self.assertIsNone(related.target_document)

    def test_create_related_document_rejects_bad_target(self, mock_task):
        source = RfcToBeFactory(draft__name="draft-source-doc")
        RfcToBeFactory(draft__name="draft-target-doc", rfc_number=1846)

        for target in [
            {"target_rfc_number": 9999},
            {},
            {"target_rfc_number": 1846, "target_draft_name": "draft-target-doc"},
        ]:
            response = self.client.post(
                reverse(
                    "documents-related-list", kwargs={"draft_name": "draft-source-doc"}
                ),
                data=json.dumps(
                    {"source": source.id, "relationship": "updates", **target}
                ),
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 400, (target, response.content))
        self.assertFalse(RpcRelatedDocument.objects.filter(source=source).exists())


class RelatedDocumentListTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="test-user",
            password="test-password",
            name="Test User",
        )
        self.client.force_login(self.user)

    def test_list_includes_updated_by_and_obsoleted_by(self):
        target = RfcToBeFactory(draft__name="draft-target-doc")
        for slug, name, source_name in [
            ("updates", "Updates", "draft-updating-doc"),
            ("obs", "Obsoletes", "draft-obsoleting-doc"),
        ]:
            relationship, _ = DocRelationshipName.objects.get_or_create(
                slug=slug, defaults={"name": name, "desc": ""}
            )
            RpcRelatedDocument.objects.create(
                source=RfcToBeFactory(draft__name=source_name),
                relationship=relationship,
                target_rfctobe=target,
            )

        response = self.client.get(
            reverse("documents-related-list", kwargs={"draft_name": "draft-target-doc"})
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertCountEqual(
            [
                (
                    rel["relationship"],
                    rel["relationship_name"],
                    rel["target_draft_name"],
                )
                for rel in response.json()
            ],
            [
                ("updated_by", "Updated By", "draft-updating-doc"),
                ("obsoleted_by", "Obsoleted By", "draft-obsoleting-doc"),
            ],
        )

    def test_list_for_rfcs_without_drafts(self):
        relationship, _ = DocRelationshipName.objects.get_or_create(
            slug="obs", defaults={"name": "Obsoletes", "desc": ""}
        )
        source = RfcToBeFactory(draft=None, rfc_number=10)
        target = RfcToBeFactory(draft=None, rfc_number=3)
        RpcRelatedDocument.objects.create(
            source=source, relationship=relationship, target_rfctobe=target
        )

        for identifier, expected in [
            ("rfc10", ("obs", None, None, 3)),
            ("rfc3", ("obsoleted_by", None, None, 10)),
        ]:
            response = self.client.get(
                reverse("documents-related-list", kwargs={"draft_name": identifier})
            )
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(
                [
                    (
                        rel["relationship"],
                        rel["draft_name"],
                        rel["target_draft_name"],
                        rel["target_rfc_number"],
                    )
                    for rel in response.json()
                ],
                [expected],
            )


class ApplySubmissionClusterMembershipTests(TestCase):
    def test_no_refs_creates_no_cluster(self):
        doc = RfcToBeFactory().draft
        result = apply_submission_cluster_membership(
            current_doc=doc,
            reference_docs=[],
            received_reference_ids=set(),
            has_not_received_refs=False,
        )
        self.assertIsNone(result)
        self.assertFalse(doc.clustermember_set.exists())

    def test_not_received_refs_creates_cluster_for_current_doc_only(self):
        """Draft A with only not-received references gets a single-doc cluster."""
        doc_a = RfcToBeFactory().draft
        result = apply_submission_cluster_membership(
            current_doc=doc_a,
            reference_docs=[],
            received_reference_ids=set(),
            has_not_received_refs=True,
        )
        self.assertIsNotNone(result)
        self.assertEqual(list(result.docs.all()), [doc_a])

    def test_later_received_doc_joins_waiting_cluster(self):
        """Draft B, imported after A, joins A's existing cluster."""
        doc_a = RfcToBeFactory().draft
        cluster_a = apply_submission_cluster_membership(
            current_doc=doc_a,
            reference_docs=[],
            received_reference_ids=set(),
            has_not_received_refs=True,
        )

        # B is now imported; A's cluster is found via its datatracker_id
        doc_b = DocumentFactory(pages=1)
        apply_submission_cluster_membership(
            current_doc=doc_b,
            reference_docs=[doc_a],
            received_reference_ids={doc_a.datatracker_id},
        )

        doc_b.refresh_from_db()
        self.assertEqual(doc_b.clustermember_set.get().cluster, cluster_a)

    def test_current_doc_already_clustered_reference_joins_it(self):
        """If current doc is already in a cluster, unclustered references join it."""
        doc_a = RfcToBeFactory().draft
        cluster_a = apply_submission_cluster_membership(
            current_doc=doc_a,
            reference_docs=[],
            received_reference_ids=set(),
            has_not_received_refs=True,
        )

        doc_b = DocumentFactory(pages=1)
        apply_submission_cluster_membership(
            current_doc=doc_a,
            reference_docs=[doc_b],
            received_reference_ids={doc_b.datatracker_id},
        )

        doc_b.refresh_from_db()
        self.assertEqual(doc_b.clustermember_set.get().cluster, cluster_a)

    def test_later_received_doc_creates_cluster_if_source_unclustered(self):
        """If A somehow has no cluster, importing B creates one for both."""
        doc_a = RfcToBeFactory().draft
        doc_b = DocumentFactory(pages=1)

        apply_submission_cluster_membership(
            current_doc=doc_b,
            reference_docs=[doc_a],
            received_reference_ids={doc_a.datatracker_id},
        )

        doc_a.refresh_from_db()
        doc_b.refresh_from_db()
        cluster_a = doc_a.clustermember_set.get().cluster
        cluster_b = doc_b.clustermember_set.get().cluster
        self.assertEqual(cluster_a, cluster_b)

    def test_not_received_upgrade_clusters_b_with_existing_a_cluster(self):
        """Simulates the upgrade path: not-received→refqueue puts B in A's cluster."""
        not_received_rel, _ = DocRelationshipName.objects.get_or_create(
            slug="not-received", defaults={"name": "Not Received", "desc": ""}
        )
        rfctobe_a = RfcToBeFactory()
        doc_b = DocumentFactory(pages=1)

        # A has a cluster (created when A was imported with not-received ref to B)
        cluster_a = apply_submission_cluster_membership(
            current_doc=rfctobe_a.draft,
            reference_docs=[],
            received_reference_ids=set(),
            has_not_received_refs=True,
        )

        # Record the not-received relationship from A → B
        RpcRelatedDocument.objects.create(
            source=rfctobe_a,
            relationship=not_received_rel,
            target_document=doc_b,
        )

        # B is now imported: the upgrade path clusters B with A
        apply_submission_cluster_membership(
            current_doc=doc_b,
            reference_docs=[rfctobe_a.draft],
            received_reference_ids={rfctobe_a.draft.datatracker_id},
        )

        doc_b.refresh_from_db()
        self.assertEqual(doc_b.clustermember_set.get().cluster, cluster_a)


@patch("rpc.serializers.compute_deep_references_task")
@patch("rpc.api.set_stream_manager_task")
class ImportSubmissionClusteringTests(TestCase):
    """Integration tests: import_submission creates/joins clusters correctly."""

    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user(
            username="import-cluster-user",
            password="test-password",
            name="Import Cluster User",
        )
        self.client.force_login(self.user)
        # Import as an RPC team member. The real lookup goes to the datatracker,
        # which these tests mock only for drafts and references.
        self.importer = RpcPersonFactory()
        patcher = patch("rpcauth.models.User.rpcperson", return_value=self.importer)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.fmt = SourceFormatNameFactory(slug="xml-v3")
        self.boilerplate = TlpBoilerplateChoiceNameFactory(slug="trust200902")
        self.std_level = StdLevelNameFactory(slug="ps")
        self.stream = StreamNameFactory(slug="ietf")

    def _make_rpcapi(self, drafts_by_id, refs_by_id=None, std_levels_by_id=None):
        """Return a mock rpcapi configured for the given drafts and references.

        drafts_by_id:     {doc_id: draft_name}
        refs_by_id:       {doc_id: {ref_id: ref_name}} — defaults to no refs
        std_levels_by_id: {doc_id: intended_std_level} — e.g. "ps", "" or None;
                          doc_ids not listed default to ""
        """
        refs_by_id = refs_by_id or {}
        std_levels_by_id = std_levels_by_id or {}
        mock = MagicMock()

        def _draft(doc_id, name):
            return rpcapi_client.FullDraft(
                id=doc_id,
                name=name,
                rev="00",
                title=f"Test: {name}",
                abstract="",
                group="",
                stream="ietf",
                pages=10,
                intended_std_level=std_levels_by_id.get(doc_id, ""),
                consensus=None,
                authors=[],
            )

        draft_map = {
            doc_id: _draft(doc_id, name) for doc_id, name in drafts_by_id.items()
        }
        mock.get_draft_by_id.side_effect = lambda doc_id: draft_map.get(doc_id)

        def _refs(doc_id):
            return [
                rpcapi_client.Reference(id=ref_id, name=ref_name)
                for ref_id, ref_name in refs_by_id.get(doc_id, {}).items()
            ]

        mock.get_draft_references.side_effect = _refs
        return mock

    def _do_import(self, document_id, rpcapi):
        data = {
            "submitted_format": self.fmt.pk,
            "boilerplate": self.boilerplate.pk,
            "std_level": self.std_level.pk,
            "stream": self.stream.pk,
            "external_deadline": (date.today() + timedelta(days=30)).isoformat(),
            "labels": [],
        }
        with patch("datatracker.rpcapi.get_rpcapi_client", return_value=rpcapi):
            return self.client.post(
                f"/api/rpc/submissions/{document_id}/import/",
                data=json.dumps(data),
                content_type="application/json",
            )

    def test_import_a_with_not_received_b_creates_cluster(self, mock_sst, mock_cdr):
        """A imported with an unreceived normative ref to B → A gets its own cluster."""
        A_ID, B_ID = 1001, 1002
        rpcapi = self._make_rpcapi(
            drafts_by_id={A_ID: "draft-cluster-a", B_ID: "draft-cluster-b"},
            refs_by_id={A_ID: {B_ID: "draft-cluster-b"}},
        )
        response = self._do_import(A_ID, rpcapi)
        self.assertEqual(response.status_code, 200, response.content)

        doc_a = Document.objects.get(datatracker_id=A_ID)
        self.assertTrue(
            doc_a.clustermember_set.exists(),
            "A should be placed in a cluster when it has a not-received reference",
        )

    def test_import_b_after_a_joins_same_cluster(self, mock_sst, mock_cdr):
        """B imported after A (which had a not-received ref to B) joins A's cluster."""
        A_ID, B_ID = 2001, 2002

        # Step 1 – import A; B is not yet in the queue
        rpcapi_a = self._make_rpcapi(
            drafts_by_id={A_ID: "draft-join-a", B_ID: "draft-join-b"},
            refs_by_id={A_ID: {B_ID: "draft-join-b"}},
        )
        resp = self._do_import(A_ID, rpcapi_a)
        self.assertEqual(resp.status_code, 200, resp.content)

        # Step 2 – import B; its own normative reference list is empty
        rpcapi_b = self._make_rpcapi(
            drafts_by_id={B_ID: "draft-join-b"},
        )
        resp = self._do_import(B_ID, rpcapi_b)
        self.assertEqual(resp.status_code, 200, resp.content)

        doc_a = Document.objects.get(datatracker_id=A_ID)
        doc_b = Document.objects.get(datatracker_id=B_ID)
        cluster_a = doc_a.clustermember_set.get().cluster
        cluster_b = doc_b.clustermember_set.get().cluster
        self.assertEqual(cluster_a, cluster_b, "A and B must be in the same cluster")

    def test_import_with_ref_having_no_std_level(self, mock_sst, mock_cdr):
        """A normative ref whose intended_std_level is None must not break import.

        Datatracker returns None for documents with no intended std level. The
        Document.intended_std_level column is NOT NULL, so it must be coerced to an
        empty string on import. This test verifies that the coercion happens
        """
        A_ID, B_ID = 3001, 3002
        rpcapi = self._make_rpcapi(
            drafts_by_id={A_ID: "draft-nostd-a", B_ID: "draft-nostd-b"},
            refs_by_id={A_ID: {B_ID: "draft-nostd-b"}},
            std_levels_by_id={B_ID: None},
        )
        response = self._do_import(A_ID, rpcapi)
        self.assertEqual(response.status_code, 200, response.content)

        doc_b = Document.objects.get(datatracker_id=B_ID)
        self.assertEqual(doc_b.intended_std_level, "")

    @override_settings(GITHUB_DRAFTS_WRITE_TOKEN="write-token")
    @patch("rpc.api.create_draft_repo_task")
    def test_import_queues_the_draft_repo_for_the_importer(
        self, mock_repo_task, mock_sst, mock_cdr
    ):
        rpcapi = self._make_rpcapi(drafts_by_id={4001: "draft-repo-a"})
        with self.captureOnCommitCallbacks(execute=True):
            response = self._do_import(4001, rpcapi)
        self.assertEqual(response.status_code, 200, response.content)
        rfc_to_be = RfcToBe.objects.get(draft__name="draft-repo-a")
        mock_repo_task.delay.assert_called_once_with(rfc_to_be.pk, self.importer.pk)

    @override_settings(GITHUB_DRAFTS_WRITE_TOKEN=None)
    @patch("rpc.api.create_draft_repo_task")
    def test_import_without_a_write_token_creates_no_repo(
        self, mock_repo_task, mock_sst, mock_cdr
    ):
        rpcapi = self._make_rpcapi(drafts_by_id={4002: "draft-repo-b"})
        with self.captureOnCommitCallbacks(execute=True):
            response = self._do_import(4002, rpcapi)
        self.assertEqual(response.status_code, 200, response.content)
        mock_repo_task.delay.assert_not_called()


class DocumentSearchTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="search-user",
            password="test-password",
            name="Search User",
        )
        self.client.force_login(self.user)

    def test_search_filters_by_disposition(self):
        DispositionNameFactory(slug="created")
        in_progress = RfcToBeFactory(draft__name="draft-search-target-active")
        RfcToBeFactory(
            draft__name="draft-search-target-created",
            disposition=DispositionNameFactory(slug="created"),
        )

        response = self.client.get(
            reverse("rfctobe-search"),
            {"q": "draft-search-target", "disposition": "in_progress"},
        )

        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        self.assertEqual(payload["count"], 1)
        self.assertEqual(len(payload["results"]), 1)
        self.assertEqual(payload["results"][0]["id"], in_progress.id)
        self.assertEqual(payload["results"][0]["disposition"]["slug"], "in_progress")


class RefqueueBlockingTests(TestCase):
    """Refqueue references: how they block the citing doc, and how import links them.

    A refqueue ref that doesn't resolve to a queued RfcToBe (target_rfctobe is null)
    blocks the citing doc; import links not-received refs to the new RfcToBe.
    """

    def _role(self, slug):
        role, _ = RpcRole.objects.get_or_create(slug=slug, defaults={"name": slug})
        return role

    def _done(self, rfc, slug):
        AssignmentFactory(
            rfc_to_be=rfc, role=self._role(slug), state=Assignment.State.DONE
        )

    def _source_at_second_edit(self):
        """An RfcToBe whose first edit is finished and second edit is pending."""
        source = RfcToBeFactory()
        for slug in ("enqueuer", "formatting", "ref_checker", "first_editor"):
            self._done(source, slug)
        return source

    def _refqueue(self):
        rel, _ = DocRelationshipName.objects.get_or_create(
            slug="refqueue", defaults={"name": "refqueue"}
        )
        return rel

    def test_blocks_when_normref_first_edit_incomplete(self):
        source = self._source_at_second_edit()
        target = RfcToBeFactory()
        AssignmentFactory(
            rfc_to_be=target,
            role=self._role("first_editor"),
            state=Assignment.State.IN_PROGRESS,
        )
        RpcRelatedDocument.objects.create(
            source=source, relationship=self._refqueue(), target_rfctobe=target
        )

        reasons = get_block_reasons(source)

        self.assertIn(BlockingReason.REFQUEUE_FIRST_EDIT_INCOMPLETE, reasons)

    def test_no_block_when_normref_first_edit_done(self):
        source = self._source_at_second_edit()
        target = RfcToBeFactory()
        self._done(target, "first_editor")
        RpcRelatedDocument.objects.create(
            source=source, relationship=self._refqueue(), target_rfctobe=target
        )

        reasons = get_block_reasons(source)

        self.assertNotIn(BlockingReason.REFQUEUE_FIRST_EDIT_INCOMPLETE, reasons)

    def test_unqueued_ref_blocks_second_edit(self):
        source = self._source_at_second_edit()
        unqueued = DocumentFactory(  # a normref not in the queue (no RfcToBe)
            name="draft-unqueued-normref", pages=10
        )
        RpcRelatedDocument.objects.create(
            source=source,
            relationship=self._refqueue(),
            target_document=unqueued,
        )

        reasons = get_block_reasons(source)

        self.assertIn(BlockingReason.REFQUEUE_FIRST_EDIT_INCOMPLETE, reasons)

    def test_unqueued_ref_blocks_publish(self):
        source = RfcToBeFactory()
        for slug in (
            "enqueuer",
            "formatting",
            "ref_checker",
            "first_editor",
            "second_editor",
            "final_review_editor",
        ):
            self._done(source, slug)  # reach the publisher gate
        unqueued = DocumentFactory(name="draft-unqueued-pubref", pages=10)
        RpcRelatedDocument.objects.create(
            source=source, relationship=self._refqueue(), target_document=unqueued
        )

        reasons = get_block_reasons(source)

        self.assertIn(BlockingReason.REFQUEUE_PUBLISH_INCOMPLETE, reasons)

    def _source_in_final_review(self):
        source = RfcToBeFactory()
        for slug in (
            "enqueuer",
            "formatting",
            "ref_checker",
            "first_editor",
            "second_editor",
        ):
            self._done(source, slug)
        AssignmentFactory(
            rfc_to_be=source,
            role=self._role("final_review_editor"),
            state=Assignment.State.IN_PROGRESS,
        )
        return source

    def _approved(self, rfc):
        FinalApprovalFactory(rfc_to_be=rfc, approved=timezone.now())

    def test_approved_doc_blocks_on_normref_pending_approval(self):
        source = self._source_in_final_review()
        self._approved(source)
        target = RfcToBeFactory()
        FinalApprovalFactory(rfc_to_be=target)
        RpcRelatedDocument.objects.create(
            source=source, relationship=self._refqueue(), target_rfctobe=target
        )

        reasons = get_block_reasons(source)

        self.assertEqual(reasons, {BlockingReason.REFQUEUE_PUBLISH_INCOMPLETE})

    def test_approved_doc_blocks_on_normref_before_final_review(self):
        source = self._source_in_final_review()
        self._approved(source)
        target = RfcToBeFactory()
        RpcRelatedDocument.objects.create(
            source=source, relationship=self._refqueue(), target_rfctobe=target
        )

        reasons = get_block_reasons(source)

        self.assertEqual(reasons, {BlockingReason.REFQUEUE_PUBLISH_INCOMPLETE})

    def test_approved_doc_blocks_on_approved_normref_before_final_review(self):
        source = self._source_in_final_review()
        self._approved(source)
        target = RfcToBeFactory()
        self._approved(target)
        RpcRelatedDocument.objects.create(
            source=source, relationship=self._refqueue(), target_rfctobe=target
        )

        reasons = get_block_reasons(source)

        self.assertEqual(reasons, {BlockingReason.REFQUEUE_PUBLISH_INCOMPLETE})

    def test_approved_doc_blocks_on_normref_action_holder(self):
        source = self._source_in_final_review()
        self._approved(source)
        target = self._source_in_final_review()
        self._approved(target)
        holder = RfcToBeActionHolderFactory(target_rfctobe=target)
        RpcRelatedDocument.objects.create(
            source=source, relationship=self._refqueue(), target_rfctobe=target
        )
        apply_blocked_assignment_for_rfc(source)
        open_reasons = source.rfctobeblockingreason_set.filter(resolved__isnull=True)
        self.assertEqual(
            set(open_reasons.values_list("reason_id", flat=True)),
            {BlockingReason.REFQUEUE_PUBLISH_INCOMPLETE},
        )

        with self.captureOnCommitCallbacks(execute=True):
            holder.completed = timezone.now()
            holder.save()

        self.assertFalse(open_reasons.exists())

    def test_approved_docs_referencing_each_other_do_not_block(self):
        source = self._source_in_final_review()
        self._approved(source)
        target = self._source_in_final_review()
        self._approved(target)
        for a, b in ((source, target), (target, source)):
            RpcRelatedDocument.objects.create(
                source=a, relationship=self._refqueue(), target_rfctobe=b
            )

        self.assertEqual(get_block_reasons(source), set())
        self.assertEqual(get_block_reasons(target), set())

    def test_doc_without_approvals_does_not_block_on_normref(self):
        source = self._source_in_final_review()
        target = RfcToBeFactory()
        FinalApprovalFactory(rfc_to_be=target)
        RpcRelatedDocument.objects.create(
            source=source, relationship=self._refqueue(), target_rfctobe=target
        )

        self.assertEqual(get_block_reasons(source), set())

    def test_normref_approval_unblocks_referring_doc(self):
        source = self._source_in_final_review()
        self._approved(source)
        target = self._source_in_final_review()
        approval = FinalApprovalFactory(rfc_to_be=target)
        RpcRelatedDocument.objects.create(
            source=source, relationship=self._refqueue(), target_rfctobe=target
        )
        apply_blocked_assignment_for_rfc(source)
        self.assertTrue(
            source.rfctobeblockingreason_set.filter(resolved__isnull=True).exists()
        )

        with self.captureOnCommitCallbacks(execute=True):
            approval.approved = timezone.now()
            approval.save()

        self.assertFalse(
            source.rfctobeblockingreason_set.filter(resolved__isnull=True).exists()
        )

    def _not_received(self):
        rel, _ = DocRelationshipName.objects.get_or_create(
            slug="not-received", defaults={"name": "not-received"}
        )
        return rel

    def test_upgrade_references_relinks_not_received_to_refqueue(self):
        from rpc.api import upgrade_references_to_rfctobe

        self._refqueue()  # ensure the refqueue relationship exists
        source = RfcToBeFactory()
        target_doc = DocumentFactory(name="draft-becomes-queued", pages=5)
        ref = RpcRelatedDocument.objects.create(
            source=source, relationship=self._not_received(), target_document=target_doc
        )
        target = RfcToBeFactory(draft=target_doc)  # the draft enters the queue

        upgrade_references_to_rfctobe(target)

        ref.refresh_from_db()
        self.assertEqual(ref.relationship_id, "refqueue")
        self.assertEqual(ref.target_rfctobe_id, target.pk)
        self.assertIsNone(ref.target_document_id)

    def test_upgrade_references_drops_duplicate(self):
        from rpc.api import upgrade_references_to_rfctobe

        rel = self._refqueue()
        source = RfcToBeFactory()
        target_doc = DocumentFactory(name="draft-dup-queued", pages=5)
        target = RfcToBeFactory(draft=target_doc)
        RpcRelatedDocument.objects.create(
            source=source, relationship=rel, target_rfctobe=target
        )
        stale = RpcRelatedDocument.objects.create(
            source=source, relationship=self._not_received(), target_document=target_doc
        )

        upgrade_references_to_rfctobe(target)

        self.assertFalse(RpcRelatedDocument.objects.filter(pk=stale.pk).exists())

    def test_backfill_migration_writes_history_snapshot(self):
        """The migration's filler must record its change in simple-history so a
        later edit's diff can't absorb it and misattribute it (migrations bypass
        simple-history's signals)."""
        from importlib import import_module

        mod = import_module("rpc.migrations.0015_backfill_refqueue_target_rfctobe")
        ref = RpcRelatedDocument.objects.create(
            source=RfcToBeFactory(),
            relationship=self._refqueue(),
            target_rfctobe=RfcToBeFactory(),
        )
        historical = RpcRelatedDocument.history.model

        mod._write_history(historical, ref, "~")

        snap = historical.objects.filter(id=ref.pk).order_by("-history_date").first()
        self.assertEqual(snap.history_type, "~")
        self.assertEqual(snap.target_rfctobe_id, ref.target_rfctobe_id)
        self.assertIsNone(snap.history_user_id)
        self.assertEqual(snap.history_change_reason, mod.CHANGE_REASON)


class ReferenceLoopPublishTests(TestCase):
    """Documents referencing each other move on to publishing together."""

    BEFORE_PUBLISHING = (
        "enqueuer",
        "formatting",
        "ref_checker",
        "first_editor",
        "second_editor",
    )

    def setUp(self):
        RpcRole.objects.get_or_create(slug="blocked", defaults={"name": "blocked"})

    def _role(self, slug):
        role, _ = RpcRole.objects.get_or_create(slug=slug, defaults={"name": slug})
        return role

    def _in_final_review(self):
        """Create an RfcToBe in final review; return it and the assignment."""
        rfc = RfcToBeFactory()
        for slug in self.BEFORE_PUBLISHING:
            AssignmentFactory(
                rfc_to_be=rfc, role=self._role(slug), state=Assignment.State.DONE
            )
        final_review = AssignmentFactory(
            rfc_to_be=rfc,
            role=self._role("final_review_editor"),
            state=Assignment.State.IN_PROGRESS,
        )
        return rfc, final_review

    def _at_publishing(self):
        """Create an RfcToBe with final review done and no publisher yet."""
        rfc, final_review = self._in_final_review()
        final_review.state = Assignment.State.DONE
        final_review.save()
        return rfc

    def _ref(self, source, target):
        relationship, _ = DocRelationshipName.objects.get_or_create(
            slug="refqueue", defaults={"name": "refqueue"}
        )
        RpcRelatedDocument.objects.create(
            source=source, relationship=relationship, target_rfctobe=target
        )

    def _waits_on_reference(self, rfc):
        return BlockingReason.REFQUEUE_PUBLISH_INCOMPLETE in get_block_reasons(rfc)

    def _blocked(self, rfc):
        return rfc.assignment_set.filter(role__slug="blocked").active().exists()

    def test_two_documents_referencing_each_other_do_not_wait(self):
        a = self._at_publishing()
        b = self._at_publishing()
        self._ref(a, b)
        self._ref(b, a)

        self.assertFalse(self._waits_on_reference(a))
        self.assertFalse(self._waits_on_reference(b))

    def test_loop_waits_for_its_last_final_review(self):
        a = self._at_publishing()
        b, _ = self._in_final_review()
        self._ref(a, b)
        self._ref(b, a)

        self.assertTrue(self._waits_on_reference(a))

    def test_three_document_loop_does_not_wait(self):
        a = self._at_publishing()
        b = self._at_publishing()
        c = self._at_publishing()
        self._ref(a, b)
        self._ref(b, c)
        self._ref(c, a)

        for rfc in (a, b, c):
            self.assertFalse(self._waits_on_reference(rfc))

    def test_one_way_reference_still_waits_for_its_publisher(self):
        a = self._at_publishing()
        b = self._at_publishing()
        self._ref(a, b)

        self.assertTrue(self._waits_on_reference(a))

    def test_loop_waits_for_reference_leaving_it(self):
        a = self._at_publishing()
        b = self._at_publishing()
        outside, _ = self._in_final_review()
        self._ref(a, b)
        self._ref(b, a)
        self._ref(b, outside)

        # a only references b, but must not be published ahead of it
        self.assertTrue(self._waits_on_reference(a))
        self.assertTrue(self._waits_on_reference(b))

    def test_publisher_on_reference_leaving_loop_unblocks_the_loop(self):
        with self.captureOnCommitCallbacks(execute=True):
            a = self._at_publishing()
            b = self._at_publishing()
            outside = self._at_publishing()
            self._ref(a, b)
            self._ref(b, a)
            self._ref(b, outside)
        self.assertTrue(self._blocked(a))
        self.assertTrue(self._blocked(b))

        with self.captureOnCommitCallbacks(execute=True):
            AssignmentFactory(
                rfc_to_be=outside,
                role=self._role("publisher"),
                state=Assignment.State.IN_PROGRESS,
            )

        self.assertFalse(self._blocked(a))
        self.assertFalse(self._blocked(b))

    def test_removing_a_reference_ends_the_loop(self):
        with self.captureOnCommitCallbacks(execute=True):
            a = self._at_publishing()
            b = self._at_publishing()
            self._ref(a, b)
            self._ref(b, a)
        self.assertFalse(self._blocked(b))

        with self.captureOnCommitCallbacks(execute=True):
            RpcRelatedDocument.objects.get(source=a, target_rfctobe=b).delete()

        # b still references a, which has no publisher
        self.assertTrue(self._blocked(b))
        self.assertFalse(self._blocked(a))

    def test_last_final_review_unblocks_the_whole_loop(self):
        with self.captureOnCommitCallbacks(execute=True):
            a = self._at_publishing()
            b = self._at_publishing()
            c, c_final_review = self._in_final_review()
            self._ref(a, b)
            self._ref(b, c)
            self._ref(c, a)
        self.assertTrue(self._blocked(a))
        self.assertTrue(self._blocked(b))

        with self.captureOnCommitCallbacks(execute=True):
            c_final_review.state = Assignment.State.DONE
            c_final_review.save()

        # a only references b, so it is re-evaluated through the loop
        self.assertFalse(self._blocked(a))
        self.assertFalse(self._blocked(b))


class FinalReviewQuerySetTests(TestCase):
    """in_final_review, final_review_done and final_review_pending."""

    def _in_final_review(self, state=Assignment.State.IN_PROGRESS):
        """Create an RfcToBe with a final review editor assignment in `state`."""
        rfc = RfcToBeFactory()
        role, _ = RpcRole.objects.get_or_create(
            slug="final_review_editor", defaults={"name": "final_review_editor"}
        )
        AssignmentFactory(rfc_to_be=rfc, role=role, state=state)
        return rfc

    def _sets(self):
        return (
            set(RfcToBe.objects.final_review_pending()),
            set(RfcToBe.objects.final_review_done()),
        )

    def test_approved_without_action_holder_is_done(self):
        rfc = self._in_final_review()
        FinalApprovalFactory(rfc_to_be=rfc, approved=timezone.now())

        self.assertEqual(self._sets(), (set(), {rfc}))

    def test_open_approval_is_pending(self):
        rfc = self._in_final_review()
        FinalApprovalFactory(rfc_to_be=rfc)

        self.assertEqual(self._sets(), ({rfc}, set()))

    def test_active_action_holder_is_pending(self):
        rfc = self._in_final_review()
        FinalApprovalFactory(rfc_to_be=rfc, approved=timezone.now())
        RfcToBeActionHolderFactory(target_rfctobe=rfc)

        self.assertEqual(self._sets(), ({rfc}, set()))

    def test_no_approvals_is_pending(self):
        rfc = self._in_final_review()

        self.assertEqual(self._sets(), ({rfc}, set()))

    def test_published_without_approvals_is_done(self):
        rfc = self._in_final_review()
        rfc.disposition = DispositionNameFactory(slug="published")
        rfc.save()

        self.assertEqual(self._sets(), (set(), {rfc}))

    def test_withdrawn_final_review_assignment_is_neither(self):
        rfc = self._in_final_review(state=Assignment.State.WITHDRAWN)
        FinalApprovalFactory(rfc_to_be=rfc, approved=timezone.now())

        self.assertEqual(self._sets(), (set(), set()))


class ClusterIsActiveTests(TestCase):
    """A cluster is active while more than one document is unpublished, or while
    the one left still has a reference not yet received, directly or further down
    the chain."""

    def _add(self, cluster, disposition_slug, order):
        rtb = RfcToBeFactory(disposition=DispositionNameFactory(slug=disposition_slug))
        ClusterMember.objects.create(cluster=cluster, doc=rtb.draft, order=order)
        return rtb

    def _not_received_ref(self, rtb, relationship_slug="not-received"):
        relationship, _ = DocRelationshipName.objects.get_or_create(
            slug=relationship_slug, defaults={"name": relationship_slug, "desc": ""}
        )
        RpcRelatedDocument.objects.create(
            source=rtb,
            relationship=relationship,
            target_document=DocumentFactory(
                name=f"draft-not-received-{relationship_slug}", pages=1
            ),
        )

    def _is_active(self, cluster):
        annotated = Cluster.objects.with_is_active_annotated().get(pk=cluster.pk)
        return annotated.is_active_annotated

    def test_two_unpublished_is_active(self):
        cluster = ClusterFactory()
        self._add(cluster, "in_progress", 1)
        self._add(cluster, "in_progress", 2)
        self.assertTrue(self._is_active(cluster))

    def test_single_unpublished_with_published_is_inactive(self):
        cluster = ClusterFactory()
        self._add(cluster, "in_progress", 1)
        self._add(cluster, "published", 2)
        self.assertFalse(self._is_active(cluster))

    def test_single_unpublished_waiting_on_reference_is_active(self):
        cluster = ClusterFactory()
        rtb = self._add(cluster, "in_progress", 1)
        self._not_received_ref(rtb)
        self.assertTrue(self._is_active(cluster))

    def test_single_unpublished_with_published_waiting_on_reference_is_active(self):
        cluster = ClusterFactory()
        rtb = self._add(cluster, "in_progress", 1)
        self._add(cluster, "published", 2)
        self._not_received_ref(rtb)
        self.assertTrue(self._is_active(cluster))

    def test_single_unpublished_waiting_on_indirect_reference_is_active(self):
        for slug in ("not-received-2g", "not-received-3g"):
            with self.subTest(slug=slug):
                cluster = ClusterFactory()
                rtb = self._add(cluster, "in_progress", 1)
                self._not_received_ref(rtb, slug)
                self.assertTrue(self._is_active(cluster))

    def test_published_waiting_on_reference_is_inactive(self):
        cluster = ClusterFactory()
        rtb = self._add(cluster, "published", 1)
        self._add(cluster, "published", 2)
        self._not_received_ref(rtb)
        self.assertFalse(self._is_active(cluster))

    def test_all_published_is_inactive(self):
        cluster = ClusterFactory()
        self._add(cluster, "published", 1)
        self._add(cluster, "published", 2)
        self.assertFalse(self._is_active(cluster))

    def test_serializer_fallback_matches_annotation(self):
        from rpc.serializers import ClusterSerializer

        cluster = ClusterFactory()
        self._add(cluster, "in_progress", 1)
        self._add(cluster, "published", 2)
        # A plain instance has no annotation, exercising the fallback query.
        self.assertFalse(ClusterSerializer().get_is_active(cluster))

        waiting = ClusterFactory()
        rtb = self._add(waiting, "in_progress", 1)
        self._not_received_ref(rtb)
        self.assertTrue(ClusterSerializer().get_is_active(waiting))


class PublicClusterConsistencyTests(TestCase):
    """pubq: the cluster list advertises only active clusters, but a cluster the
    public queue references is always retrievable (no dangling 404)."""

    def _member(self, cluster, disposition_slug, order):
        rtb = RfcToBeFactory(disposition=DispositionNameFactory(slug=disposition_slug))
        ClusterMember.objects.create(cluster=cluster, doc=rtb.draft, order=order)
        return rtb

    def _active_numbers(self):
        return set(
            Cluster.objects.with_is_active_annotated()
            .filter(is_active_annotated=True)
            .values_list("number", flat=True)
        )

    def test_list_active_only_but_retrieve_resolves_any(self):
        from rpc.api import PublicClusterViewSet

        inactive = ClusterFactory()
        self._member(inactive, "in_progress", 1)  # lone unpublished -> inactive
        active = ClusterFactory()
        self._member(active, "in_progress", 1)
        self._member(active, "in_progress", 2)

        view = PublicClusterViewSet()
        view.action = "list"
        listed = set(view.get_queryset().values_list("number", flat=True))
        self.assertIn(active.number, listed)
        self.assertNotIn(inactive.number, listed)

        view.action = "retrieve"
        self.assertIn(
            inactive.number, set(view.get_queryset().values_list("number", flat=True))
        )

    def test_queue_nulls_inactive_cluster_but_keeps_active(self):
        from rpc.serializers import PublicQueueItemSerializer

        inactive = ClusterFactory()
        lone = self._member(inactive, "in_progress", 1)  # lone unpublished -> inactive
        ser = PublicQueueItemSerializer(
            context={"active_cluster_numbers": self._active_numbers()}
        )
        self.assertIsNone(ser.get_cluster(lone))

        active = ClusterFactory()
        member = self._member(active, "in_progress", 1)
        self._member(active, "in_progress", 2)
        ser = PublicQueueItemSerializer(
            context={"active_cluster_numbers": self._active_numbers()}
        )
        self.assertEqual(ser.get_cluster(member), {"number": active.number})

    def test_queue_is_blocked_only_with_open_reason(self):
        from rpc.api import PublicQueueList
        from rpc.serializers import PublicQueueItemSerializer

        def is_blocked():
            item = PublicQueueList.queryset.all().get(pk=rfc.pk)
            return PublicQueueItemSerializer(item).data["is_blocked"]

        rfc = RfcToBeFactory(disposition=DispositionNameFactory(slug="in_progress"))
        reason, _ = BlockingReason.objects.get_or_create(
            slug="label_author_input_required",
            defaults={"name": "Author Input Required"},
        )
        RfcToBeBlockingReason.objects.create(
            rfc_to_be=rfc, reason=reason, resolved=timezone.now()
        )
        self.assertFalse(is_blocked())

        RfcToBeBlockingReason.objects.create(rfc_to_be=rfc, reason=reason)
        self.assertTrue(is_blocked())

    def test_queue_rev_is_the_rfctobe_revision(self):
        from rpc.api import PublicQueueList
        from rpc.serializers import PublicQueueItemSerializer

        rfc = RfcToBeFactory(
            disposition=DispositionNameFactory(slug="in_progress"),
            draft__rev="22",
            rev="23",
        )
        item = PublicQueueList.queryset.all().get(pk=rfc.pk)
        self.assertEqual(PublicQueueItemSerializer(item).data["rev"], "23")

    def test_queue_shows_cluster_without_context(self):
        from rpc.serializers import PublicQueueItemSerializer

        inactive = ClusterFactory()
        lone = self._member(inactive, "in_progress", 1)
        self.assertEqual(
            PublicQueueItemSerializer().get_cluster(lone), {"number": inactive.number}
        )


class NotificationTests(TestCase):
    def test_only_unblock_emits_broadcast_notification(self):
        RpcRoleFactory(slug="blocked")
        rfc = RfcToBeFactory()

        apply_manual_block(rfc, comment="hold it")
        self.assertFalse(  # blocking a doc does not notify
            Notification.objects.filter(rfc_to_be=rfc).exists()
        )

        apply_manual_unblock(rfc)
        unblocked = Notification.objects.filter(event_type="unblocked", rfc_to_be=rfc)
        self.assertEqual(unblocked.count(), 1)
        n = unblocked.get()
        self.assertIsNone(n.recipient)  # broadcast: everyone sees it
        self.assertEqual(n.rfc_to_be, rfc)
        self.assertIn(rfc.name, n.message)

    def test_endpoints_require_auth(self):
        for method, path in (
            ("get", "/api/rpc/notifications/"),
            ("get", "/api/rpc/notifications/unread_count/"),
            ("post", "/api/rpc/notifications/mark_read/"),
        ):
            resp = getattr(self.client, method)(path)
            self.assertIn(resp.status_code, (401, 403), (path, resp.status_code))


class DefaultPermissionTests(TestCase):
    """Guard against a regression that opens the API to anonymous users.

    Deliberately checks only each rpc_router viewset's -list route, which always
    exists and is cheap to call. Endpoints outside the router, other actions, and
    views with their own permission_classes need their own test next to these.
    """

    def test_default_permission_is_authenticated(self):
        from django.conf import settings

        self.assertEqual(
            settings.REST_FRAMEWORK["DEFAULT_PERMISSION_CLASSES"],
            ["rest_framework.permissions.IsAuthenticated"],
        )

    def test_rpc_api_list_endpoints_reject_anonymous(self):
        # Iterate the router so a new viewset is covered without editing this test.
        from purple.urls import rpc_router

        checked: list[str] = []
        for pattern in rpc_router.urls:
            name = getattr(pattern, "name", None)
            if not name or not name.endswith("-list") or name in checked:
                continue
            kwargs = {
                key: "1" for key in pattern.pattern.regex.groupindex if key != "format"
            }
            url = reverse(name, kwargs=kwargs)
            resp = self.client.get(url)
            self.assertIn(
                resp.status_code, (401, 403), msg=f"{url} -> {resp.status_code}"
            )
            checked.append(name)
        self.assertGreaterEqual(len(checked), 15)  # the router yielded real routes


class NotificationDotTests(TestCase):
    def setUp(self):
        # Map each login user to an RpcPerson without the datatracker round-trip.
        self.people = {}
        patcher = patch("rpcauth.models.User.rpcperson", autospec=True)
        mock = patcher.start()
        self.addCleanup(patcher.stop)
        mock.side_effect = lambda user: self.people.get(user.pk)

        self.person = RpcPersonFactory()
        self.user = self._make_user("notif-user", self.person)
        self.client.force_login(self.user)

    def _make_user(self, username, person):
        user = get_user_model().objects.create_user(
            username=username,
            password="test-password",
            name=username,
            datatracker_subject_id=f"subject-{username}",
        )
        self.people[user.pk] = person
        return user

    def _count(self):
        resp = self.client.get("/api/rpc/notifications/unread_count/")
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()["count"]

    def test_mark_read_clears_the_broadcast_dot_per_person(self):
        Notification.objects.create(
            recipient=None,
            event_type="unblocked",
            message="a document was unblocked",
        )
        # No read marker yet: the broadcast is unread for this person.
        self.assertEqual(self._count(), 1)

        # Marking read stamps this person's watermark; the broadcast is now read.
        resp = self.client.post("/api/rpc/notifications/mark_read/")
        self.assertEqual(resp.status_code, 204, resp.content)
        self.assertEqual(self._count(), 0)

        # A different RpcPerson who never read it still sees it as unread.
        other = self._make_user("other-user", RpcPersonFactory())
        self.client.force_login(other)
        self.assertEqual(self._count(), 1)

    def test_viewer_without_rpcperson_sees_list_but_no_read_tracking(self):
        Notification.objects.create(
            recipient=None,
            event_type="unblocked",
            message="a document was unblocked",
        )
        # No datatracker_subject_id -> no RpcPerson, so no read state is tracked.
        outsider = get_user_model().objects.create_user(
            username="outsider", password="test-password", name="Outsider"
        )
        self.client.force_login(outsider)

        # The broadcast is still visible in the list...
        list_resp = self.client.get("/api/rpc/notifications/")
        self.assertEqual(list_resp.status_code, 200, list_resp.content)
        self.assertEqual(len(list_resp.json()["results"]), 1)

        # ...but there is no bell count and mark_read records nothing.
        self.assertEqual(self._count(), 0)
        resp = self.client.post("/api/rpc/notifications/mark_read/")
        self.assertEqual(resp.status_code, 204, resp.content)
        self.assertFalse(NotificationReadMarker.objects.exists())


class DocumentCommentDeleteTests(TestCase):
    def setUp(self):
        self.people = {}
        patcher = patch("rpcauth.models.User.datatracker_person", autospec=True)
        mock = patcher.start()
        self.addCleanup(patcher.stop)
        mock.side_effect = lambda user: self.people.get(user.pk)

        self.rfc_to_be = RfcToBeFactory(
            draft=DocumentFactory(name="draft-with-comment", pages=5)
        )
        self.author = self._make_user("comment-author")
        self.comment = RpcDocumentComment.objects.create(
            rfc_to_be=self.rfc_to_be,
            comment="obsolete",
            by=self.people[self.author.pk],
        )
        self.url = reverse(
            "documents-comments-detail",
            kwargs={"draft_name": self.rfc_to_be.draft.name, "pk": self.comment.pk},
        )

    def _make_user(self, username):
        user = get_user_model().objects.create_user(
            username=username, password="test-password", name=username
        )
        person = RpcPersonFactory().datatracker_person
        # The factory builds datatracker_id as a string; reload for the stored value.
        person.refresh_from_db()
        self.people[user.pk] = person
        return user

    def test_author_deletes_own_comment(self):
        self.client.force_login(self.author)

        resp = self.client.delete(self.url)

        self.assertEqual(resp.status_code, 204, resp.content)
        self.assertFalse(RpcDocumentComment.objects.filter(pk=self.comment.pk).exists())
        self.assertTrue(
            RpcDocumentComment.history.filter(
                id=self.comment.pk, history_type="-"
            ).exists()
        )

    def test_other_rpc_person_cannot_delete(self):
        self.client.force_login(self._make_user("other-editor"))

        resp = self.client.delete(self.url)

        self.assertEqual(resp.status_code, 403, resp.content)
        self.assertTrue(RpcDocumentComment.objects.filter(pk=self.comment.pk).exists())


class ApprovalLogMessageDeleteTests(TestCase):
    def test_another_user_deletes_log_message(self):
        rfc_to_be = RfcToBeFactory(
            draft=DocumentFactory(name="draft-with-log", pages=5)
        )
        message = ApprovalLogMessage.objects.create(
            rfc_to_be=rfc_to_be, log_message="obsolete", by=DatatrackerPersonFactory()
        )
        user = get_user_model().objects.create_user(
            username="log-user", password="test-password", name="Log User"
        )
        self.client.force_login(user)

        resp = self.client.delete(
            reverse(
                "documents-approval-log-messages-detail",
                kwargs={"draft_name": rfc_to_be.draft.name, "pk": message.pk},
            )
        )

        self.assertEqual(resp.status_code, 204, resp.content)
        self.assertFalse(ApprovalLogMessage.objects.filter(pk=message.pk).exists())


@patch("datatracker.models.DatatrackerPerson._fetch", return_value="Test Person")
class EditorialNoteTests(TestCase):
    def setUp(self):
        self.rfc_to_be = RfcToBeFactory()
        self.person = DatatrackerPersonFactory()
        patcher = patch(
            "rpcauth.models.User.datatracker_person",
            autospec=True,
            return_value=self.person,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.user = get_user_model().objects.create_user(
            username="notes-user", password="test-password", name="Notes User"
        )
        self.client.force_login(self.user)
        self.url = reverse(
            "document-editorial-note", kwargs={"draft_name": self.rfc_to_be.draft.name}
        )

    def _put(self, url, data):
        return self.client.put(url, json.dumps(data), content_type="application/json")

    def test_get_before_anything_saved(self, _fetch):
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(
            resp.json(), {"text": "", "updated_at": None, "updated_by": None}
        )
        self.assertFalse(EditorialNote.objects.exists())

    def test_put_creates_note(self, _fetch):
        resp = self._put(self.url, {"text": "Check https://example.com/x first"})
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual(data["text"], "Check https://example.com/x first")
        self.assertIsNotNone(data["updated_at"])
        self.assertEqual(
            data["updated_by"]["person_id"], int(self.person.datatracker_id)
        )
        note = EditorialNote.objects.get(rfc_to_be=self.rfc_to_be)
        self.assertEqual(note.text, "Check https://example.com/x first")
        self.assertEqual(note.updated_by, self.person)

    def test_timestamp_and_author_only_move_together(self, _fetch):
        self._put(self.url, {"text": "via the API"})
        note = EditorialNote.objects.get(rfc_to_be=self.rfc_to_be)
        stamped = (note.updated_at, note.updated_by)
        self.assertIsNotNone(stamped[0])

        # A save outside the API (admin, shell, a future code path) must not
        # produce a fresh timestamp attributed to the previous editor.
        note.text = "changed some other way"
        note.save()
        note.refresh_from_db()
        self.assertEqual((note.updated_at, note.updated_by), stamped)

    def test_put_replaces_note(self, _fetch):
        EditorialNote.objects.create(rfc_to_be=self.rfc_to_be, text="old")
        resp = self._put(self.url, {"text": "new"})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["text"], "new")
        self.assertEqual(
            EditorialNote.objects.filter(rfc_to_be=self.rfc_to_be).count(), 1
        )
        self.assertEqual(self.client.get(self.url).json()["text"], "new")

    def test_put_can_clear_note(self, _fetch):
        EditorialNote.objects.create(rfc_to_be=self.rfc_to_be, text="old")
        resp = self._put(self.url, {"text": ""})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(EditorialNote.objects.get(rfc_to_be=self.rfc_to_be).text, "")

    def test_put_requires_text(self, _fetch):
        resp = self._put(self.url, {})
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertFalse(EditorialNote.objects.exists())  # nothing left behind
        self.assertIsNone(self.client.get(self.url).json()["updated_at"])

    def test_unknown_document(self, _fetch):
        url = reverse("document-editorial-note", kwargs={"draft_name": "draft-nope-00"})
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_requires_login(self, _fetch):
        self.client.logout()
        self.assertIn(self.client.get(self.url).status_code, (401, 403))
        self.assertIn(self._put(self.url, {"text": "x"}).status_code, (401, 403))
        self.assertFalse(EditorialNote.objects.exists())


@patch("datatracker.models.DatatrackerPerson._fetch", return_value="Test Person")
class ClusterNoteTests(TestCase):
    def setUp(self):
        self.cluster = ClusterFactory()
        self.person = DatatrackerPersonFactory()
        patcher = patch(
            "rpcauth.models.User.datatracker_person",
            autospec=True,
            return_value=self.person,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.user = get_user_model().objects.create_user(
            username="cluster-notes-user", password="test-password", name="Notes User"
        )
        self.client.force_login(self.user)
        self.url = reverse("cluster-note", kwargs={"number": self.cluster.number})

    def _put(self, url, data):
        return self.client.put(url, json.dumps(data), content_type="application/json")

    def test_get_before_anything_saved(self, _fetch):
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(
            resp.json(), {"text": "", "updated_at": None, "updated_by": None}
        )
        self.assertFalse(ClusterNote.objects.exists())

    def test_put_creates_note(self, _fetch):
        resp = self._put(self.url, {"text": "Publish together"})
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual(data["text"], "Publish together")
        self.assertIsNotNone(data["updated_at"])
        self.assertEqual(
            data["updated_by"]["person_id"], int(self.person.datatracker_id)
        )
        note = ClusterNote.objects.get(cluster=self.cluster)
        self.assertEqual(note.text, "Publish together")
        self.assertEqual(note.updated_by, self.person)

    def test_put_replaces_note(self, _fetch):
        ClusterNote.objects.create(cluster=self.cluster, text="old")
        resp = self._put(self.url, {"text": "new"})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["text"], "new")
        self.assertEqual(ClusterNote.objects.filter(cluster=self.cluster).count(), 1)
        self.assertEqual(self.client.get(self.url).json()["text"], "new")

    def test_put_can_clear_note(self, _fetch):
        ClusterNote.objects.create(cluster=self.cluster, text="old")
        resp = self._put(self.url, {"text": ""})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(ClusterNote.objects.get(cluster=self.cluster).text, "")

    def test_put_requires_text(self, _fetch):
        resp = self._put(self.url, {})
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertFalse(ClusterNote.objects.exists())

    def test_unknown_cluster(self, _fetch):
        url = reverse("cluster-note", kwargs={"number": self.cluster.number + 1})
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self._put(url, {"text": "x"}).status_code, 404)

    def test_requires_login(self, _fetch):
        self.client.logout()
        self.assertIn(self.client.get(self.url).status_code, (401, 403))
        self.assertIn(self._put(self.url, {"text": "x"}).status_code, (401, 403))
        self.assertFalse(ClusterNote.objects.exists())

    def test_not_in_cluster_serializers(self, _fetch):
        from rpc.serializers import ClusterSerializer, PublicClusterSerializer

        ClusterNote.objects.create(cluster=self.cluster, text="private")
        self.assertNotIn("note", ClusterSerializer(self.cluster).data)
        self.assertNotIn("note", PublicClusterSerializer(self.cluster).data)


class CreateRpcPersonTests(TestCase):
    """POST /api/rpc/rpc_person/ resolves the datatracker account by email."""

    def setUp(self):
        cache.clear()
        self.superuser = get_user_model().objects.create_superuser(
            username="rpc-admin", password="pw", name="RPC Admin"
        )

    def _rpcapi(self, email=None, person_pk=None):
        mock = MagicMock()
        mock.persons_by_email.return_value = (
            [
                rpcapi_client.EmailPerson(
                    email=email,
                    person_pk=person_pk,
                    name="J",
                    last_name="Doe",
                    initials="J.",
                )
            ]
            if person_pk is not None
            else []
        )
        return mock

    def _post(self, data, rpcapi):
        with patch("datatracker.rpcapi.get_rpcapi_client", return_value=rpcapi):
            return self.client.post(
                "/api/rpc/rpc_person/",
                data=json.dumps(data),
                content_type="application/json",
            )

    def test_creates_person_resolved_by_email(self):
        self.client.force_login(self.superuser)
        resp = self._post(
            {
                "datatracker_email": "jdoe@example.org",
                "hours_per_week": 20,
                "roles": ["first_editor"],
            },
            self._rpcapi("jdoe@example.org", 12345),
        )
        self.assertEqual(resp.status_code, 201, resp.content)
        person = RpcPerson.objects.get(datatracker_person__datatracker_id=12345)
        self.assertEqual(person.hours_per_week, 20)
        self.assertEqual(
            list(person.can_hold_role.values_list("slug", flat=True)), ["first_editor"]
        )

    def test_unknown_email_is_rejected(self):
        self.client.force_login(self.superuser)
        resp = self._post(
            {"datatracker_email": "nobody@example.org", "roles": []}, self._rpcapi()
        )
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("datatracker_email", resp.json())

    def test_existing_team_member_is_rejected(self):
        self.client.force_login(self.superuser)
        existing = RpcPersonFactory()
        resp = self._post(
            {"datatracker_email": "dup@example.org", "roles": []},
            self._rpcapi(
                "dup@example.org", int(existing.datatracker_person.datatracker_id)
            ),
        )
        self.assertEqual(resp.status_code, 400, resp.content)

    def test_non_manager_is_forbidden(self):
        plain = get_user_model().objects.create_user(
            username="plain", password="pw", name="Plain User"
        )
        self.client.force_login(plain)
        rpcapi = self._rpcapi("x@example.org", 999)
        rpcapi.get_subject_person_by_id.side_effect = (
            rpcapi_client.exceptions.NotFoundException()
        )
        resp = self._post({"datatracker_email": "x@example.org", "roles": []}, rpcapi)
        self.assertEqual(resp.status_code, 403, resp.content)
        self.assertFalse(
            RpcPerson.objects.filter(datatracker_person__datatracker_id=999).exists()
        )


class RpcPersonActiveTests(TestCase):
    """PATCH /api/rpc/rpc_person/<id>/ edits a team member (is_active, hours)."""

    def setUp(self):
        self.person = RpcPersonFactory(hours_per_week=40)
        self.people = {}
        patcher = patch("rpcauth.models.User.rpcperson", autospec=True)
        patcher.start().side_effect = lambda user: self.people.get(user.pk)
        self.addCleanup(patcher.stop)
        # The PATCH response is a whole person, whose name and email come from
        # the datatracker; don't call it.
        fetch_patcher = patch(
            "datatracker.models.DatatrackerPerson._fetch", return_value="Test Person"
        )
        fetch_patcher.start()
        self.addCleanup(fetch_patcher.stop)

    def _login(self, rpcperson):
        user = get_user_model().objects.create_user(username=f"user-{rpcperson.pk}")
        self.people[user.pk] = rpcperson
        self.client.force_login(user)

    def _login_manager(self):
        manager = RpcPersonFactory()
        manager.can_hold_role.add(RpcRoleFactory(slug="manager"))
        self._login(manager)

    def _patch(self, data):
        return self.client.patch(
            f"/api/rpc/rpc_person/{self.person.pk}/",
            data=json.dumps(data),
            content_type="application/json",
        )

    def test_manager_marks_inactive_and_active_again(self):
        self._login_manager()
        resp = self._patch({"is_active": False})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.person.refresh_from_db()
        self.assertFalse(self.person.is_active)
        self._patch({"is_active": True})
        self.person.refresh_from_db()
        self.assertTrue(self.person.is_active)

    def test_hours_per_week_can_be_changed(self):
        self._login_manager()
        resp = self._patch({"hours_per_week": 20})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["hours_per_week"], 20)
        self.person.refresh_from_db()
        self.assertEqual(self.person.hours_per_week, 20)

    def test_nested_and_derived_fields_are_read_only(self):
        self._login_manager()
        resp = self._patch({"roles": [{"slug": "manager"}], "name": "Someone else"})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertFalse(self.person.can_hold_role.exists())

    def test_non_manager_is_refused(self):
        self._login(RpcPersonFactory())
        resp = self._patch({"is_active": False})
        self.assertEqual(resp.status_code, 403, resp.content)
        self.person.refresh_from_db()
        self.assertTrue(self.person.is_active)

    def test_put_is_not_allowed(self):
        self._login_manager()
        resp = self.client.put(
            f"/api/rpc/rpc_person/{self.person.pk}/",
            data=json.dumps({"is_active": False}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 405, resp.content)

    def test_non_manager_cannot_add_a_team_member(self):
        self._login(RpcPersonFactory())
        resp = self.client.post(
            "/api/rpc/rpc_person/",
            data=json.dumps({"datatracker_email": "x@example.org", "roles": []}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 403, resp.content)
        self.assertEqual(resp.json()["detail"], "Only managers can do this.")

    def test_signed_out_is_refused(self):
        resp = self._patch({"is_active": False})
        self.assertEqual(resp.status_code, 403, resp.content)


class ProfileIsManagerTests(TestCase):
    """The profile's isManager, which the UI uses to show manager-only actions."""

    def setUp(self):
        self.people = {}
        patcher = patch("rpcauth.models.User.rpcperson", autospec=True)
        patcher.start().side_effect = lambda user: self.people.get(user.pk)
        self.addCleanup(patcher.stop)

    def _is_manager(self, user, rpcperson=None):
        self.people[user.pk] = rpcperson
        self.client.force_login(user)
        return self.client.get("/api/rpc/profile/").json()["isManager"]

    def test_manager_role(self):
        manager = RpcPersonFactory()
        manager.can_hold_role.add(RpcRoleFactory(slug="manager"))
        user = get_user_model().objects.create_user(username="manager")
        self.assertTrue(self._is_manager(user, manager))

    def test_rpc_person_without_the_role(self):
        user = get_user_model().objects.create_user(username="editor")
        self.assertFalse(self._is_manager(user, RpcPersonFactory()))

    def test_superuser_without_rpc_person(self):
        user = get_user_model().objects.create_superuser(username="admin")
        self.assertTrue(self._is_manager(user))


class RpcPersonCompletedAssignmentsTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_user(
            username="viewer", password="pw", name="Viewer"
        )
        self.client.force_login(user)
        self.person = RpcPersonFactory()
        self.active = AssignmentFactory(person=self.person)
        self.done = AssignmentFactory(person=self.person)
        self.done.state = Assignment.State.DONE
        self.done.save()

    def _get(self):
        resp = self.client.get(
            f"/api/rpc/rpc_person/{self.person.pk}/assignments/completed/"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def test_lists_only_completed_assignments(self):
        items = self._get()
        self.assertEqual([item["id"] for item in items], [self.done.pk])
        self.assertIsNotNone(items[0]["completed_at"])
        doc = items[0]["rfc_to_be"]
        self.assertEqual(doc["name"], self.done.rfc_to_be.name)
        self.assertEqual(doc["disposition"], "in_progress")

    def test_active_assignments_endpoint_is_unchanged(self):
        resp = self.client.get(f"/api/rpc/rpc_person/{self.person.pk}/assignments/")
        self.assertEqual([item["id"] for item in resp.json()], [self.active.pk])


@patch("datatracker.models.DatatrackerPerson._fetch", return_value="Test Person")
class FinalApprovalEditorFlagTests(TestCase):
    """The approvers list says which approvers are editors of the document."""

    def setUp(self):
        self.client.force_login(
            get_user_model().objects.create_user(
                username="approvals-user", password="pw", name="Approvals User"
            )
        )
        # The route's draft_name pattern excludes '.', unlike the factory's fake names.
        self.rfc = RfcToBeFactory(draft__name="draft-test-approvers")
        editor = RfcAuthorFactory(rfc_to_be=self.rfc, is_editor=True)
        author = RfcAuthorFactory(rfc_to_be=self.rfc)
        self.by_editor = FinalApprovalFactory(
            rfc_to_be=self.rfc, approver=editor.datatracker_person
        )
        self.by_author = FinalApprovalFactory(
            rfc_to_be=self.rfc, approver=author.datatracker_person
        )
        self.by_outsider = FinalApprovalFactory(rfc_to_be=self.rfc)

    def test_flag_follows_the_author_record(self, _fetch):
        resp = self.client.get(
            f"/api/rpc/documents/{self.rfc.draft.name}/final_approvals/"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        flags = {item["id"]: item["approver_is_editor"] for item in resp.json()}
        self.assertEqual(
            flags,
            {
                self.by_editor.pk: True,
                self.by_author.pk: False,
                self.by_outsider.pk: False,
            },
        )

    def test_editor_of_another_document_does_not_count(self, _fetch):
        other = RfcAuthorFactory(is_editor=True)  # editor, but of a different RfcToBe
        approval = FinalApprovalFactory(
            rfc_to_be=self.rfc, approver=other.datatracker_person
        )
        resp = self.client.get(
            f"/api/rpc/documents/{self.rfc.draft.name}/final_approvals/"
        )
        flags = {item["id"]: item["approver_is_editor"] for item in resp.json()}
        self.assertFalse(flags[approval.pk])


@patch("datatracker.models.DatatrackerPerson._fetch", return_value="Test Person")
class AuthorFinalApprovalSyncTests(TestCase):
    """The author list determines the final approver list, one way."""

    def setUp(self):
        self.client.force_login(
            get_user_model().objects.create_user(
                username="author-sync-user", password="pw", name="Author Sync User"
            )
        )
        self.rfc = RfcToBeFactory(draft__name="draft-test-author-sync")
        self.authors_url = f"/api/rpc/documents/{self.rfc.draft.name}/authors/"

    def approvals(self, person):
        return FinalApproval.objects.filter(rfc_to_be=self.rfc, approver=person)

    def test_adding_an_author_requests_their_approval(self, _fetch):
        person = DatatrackerPersonFactory()
        resp = self.client.post(
            self.authors_url,
            data=json.dumps(
                {"titlepage_name": "A. Author", "person_id": person.datatracker_id}
            ),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 201, resp.content)
        approval = self.approvals(person).get()
        self.assertIsNone(approval.approved)
        self.assertIsNone(approval.overriding_approver)

    def test_adding_an_author_with_a_pending_request_adds_nothing(self, _fetch):
        person = DatatrackerPersonFactory()
        FinalApprovalFactory(rfc_to_be=self.rfc, approver=person)
        resp = self.client.post(
            self.authors_url,
            data=json.dumps(
                {"titlepage_name": "A. Author", "person_id": person.datatracker_id}
            ),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(self.approvals(person).count(), 1)

    def test_adding_an_author_who_approved_before_asks_again(self, _fetch):
        person = DatatrackerPersonFactory()
        FinalApprovalFactory(
            rfc_to_be=self.rfc, approver=person, approved=timezone.now()
        )
        resp = self.client.post(
            self.authors_url,
            data=json.dumps(
                {"titlepage_name": "A. Author", "person_id": person.datatracker_id}
            ),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(self.approvals(person).count(), 2)
        self.assertEqual(self.approvals(person).active().count(), 1)

    def test_an_author_without_a_person_requests_nothing(self, _fetch):
        # Older documents list bodies such as the IAB, with no datatracker person.
        body = RfcAuthorFactory(rfc_to_be=self.rfc, datatracker_person=None)
        ensure_final_approval_for_author(body)
        drop_pending_final_approvals_for_author(body)
        self.assertFalse(FinalApproval.objects.filter(rfc_to_be=self.rfc).exists())

    def test_removing_an_author_withdraws_their_pending_request(self, _fetch):
        author = RfcAuthorFactory(rfc_to_be=self.rfc)
        FinalApprovalFactory(rfc_to_be=self.rfc, approver=author.datatracker_person)
        other = FinalApprovalFactory(rfc_to_be=self.rfc)  # somebody else's, untouched
        resp = self.client.delete(f"{self.authors_url}{author.pk}/")
        self.assertEqual(resp.status_code, 204, resp.content)
        self.assertFalse(RfcAuthor.objects.filter(pk=author.pk).exists())
        self.assertFalse(self.approvals(author.datatracker_person).exists())
        self.assertTrue(FinalApproval.objects.filter(pk=other.pk).exists())

    def test_removing_an_author_keeps_an_approval_they_gave(self, _fetch):
        author = RfcAuthorFactory(rfc_to_be=self.rfc)
        given = FinalApprovalFactory(
            rfc_to_be=self.rfc,
            approver=author.datatracker_person,
            approved=timezone.now(),
        )
        pending = FinalApprovalFactory(
            rfc_to_be=self.rfc, approver=author.datatracker_person
        )
        resp = self.client.delete(f"{self.authors_url}{author.pk}/")
        self.assertEqual(resp.status_code, 204, resp.content)
        self.assertTrue(FinalApproval.objects.filter(pk=given.pk).exists())
        self.assertFalse(FinalApproval.objects.filter(pk=pending.pk).exists())


@patch("datatracker.models.DatatrackerPerson._fetch", return_value="Test Person")
class FinalApprovalRequestedDateTests(TestCase):
    """Approval requests are dated when the document enters Final Review."""

    def setUp(self):
        self.client.force_login(
            get_user_model().objects.create_user(
                username="requested-date-user", password="pw", name="Requested User"
            )
        )
        self.rfc = RfcToBeFactory(draft__name="draft-test-requested-date")
        self.approvals_url = (
            f"/api/rpc/documents/{self.rfc.draft.name}/final_approvals/"
        )

    def start_final_review(self):
        return AssignmentFactory(
            rfc_to_be=self.rfc, role=RpcRoleFactory(slug="final_review_editor")
        )

    def test_author_added_before_final_review_is_undated(self, _fetch):
        author = RfcAuthorFactory(rfc_to_be=self.rfc)
        ensure_final_approval_for_author(author)
        approval = FinalApproval.objects.get(rfc_to_be=self.rfc)
        self.assertIsNone(approval.requested)

    def test_final_review_start_dates_pending_requests(self, _fetch):
        undated = FinalApprovalFactory(rfc_to_be=self.rfc)
        approved = FinalApprovalFactory(rfc_to_be=self.rfc, approved=timezone.now())
        earlier = timezone.now() - timedelta(days=3)
        dated = FinalApprovalFactory(rfc_to_be=self.rfc, requested=earlier)
        self.start_final_review()
        undated.refresh_from_db()
        approved.refresh_from_db()
        dated.refresh_from_db()
        self.assertIsNotNone(undated.requested)
        self.assertIsNone(approved.requested)
        self.assertEqual(dated.requested, earlier)
        self.assertTrue(undated.history.filter(requested__isnull=False).exists())

    def test_another_final_review_editor_keeps_the_date(self, _fetch):
        approval = FinalApprovalFactory(rfc_to_be=self.rfc)
        self.start_final_review()
        approval.refresh_from_db()
        first = approval.requested
        self.start_final_review()
        approval.refresh_from_db()
        self.assertEqual(approval.requested, first)

    def test_author_added_during_final_review_is_dated(self, _fetch):
        self.start_final_review()
        author = RfcAuthorFactory(rfc_to_be=self.rfc)
        ensure_final_approval_for_author(author)
        approval = FinalApproval.objects.get(rfc_to_be=self.rfc)
        self.assertIsNotNone(approval.requested)

    def test_author_added_after_final_review_withdrawn_is_undated(self, _fetch):
        assignment = self.start_final_review()
        assignment.state = Assignment.State.WITHDRAWN
        assignment.save()
        author = RfcAuthorFactory(rfc_to_be=self.rfc)
        ensure_final_approval_for_author(author)
        approval = FinalApproval.objects.get(rfc_to_be=self.rfc)
        self.assertIsNone(approval.requested)

    def test_api_create_follows_final_review_start(self, _fetch):
        for started in (False, True):
            if started:
                self.start_final_review()
            person = DatatrackerPersonFactory()
            resp = self.client.post(
                self.approvals_url,
                data=json.dumps({"approver_person_id": person.datatracker_id}),
                content_type="application/json",
            )
            self.assertEqual(resp.status_code, 201, resp.content)
            with self.subTest(started=started):
                self.assertEqual(resp.json()["requested"] is not None, started)


@patch("datatracker.models.DatatrackerPerson._fetch", return_value="Test Person")
@patch("rpc.serializers.compute_deep_references_task")
@patch("rpc.api.set_stream_manager_task")
class ImportRequestsAuthorApprovalsTests(TestCase):
    """Importing a draft requests final approval from each of its authors."""

    def setUp(self):
        cache.clear()
        self.client.force_login(
            get_user_model().objects.create_user(
                username="import-approvals-user", password="pw", name="Importer"
            )
        )
        # Import as an RPC team member. The real lookup goes to the datatracker,
        # which these tests mock only for drafts and references.
        patcher = patch(
            "rpcauth.models.User.rpcperson", return_value=RpcPersonFactory()
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.fmt = SourceFormatNameFactory(slug="xml-v3")
        self.boilerplate = TlpBoilerplateChoiceNameFactory(slug="trust200902")
        self.std_level = StdLevelNameFactory(slug="ps")
        self.stream = StreamNameFactory(slug="ietf")

    def test_each_author_gets_a_pending_approval(self, *_mocks):
        rpcapi = MagicMock()
        rpcapi.get_draft_by_id.return_value = rpcapi_client.FullDraft(
            id=4242,
            name="draft-test-import-approvals",
            rev="00",
            title="Test: import approvals",
            abstract="",
            group="",
            stream="ietf",
            pages=10,
            intended_std_level="ps",
            consensus=None,
            authors=[
                rpcapi_client.DocumentAuthor(
                    person=101, plain_name="First Author", affiliation=""
                ),
                rpcapi_client.DocumentAuthor(
                    person=102, plain_name="Second Author", affiliation=""
                ),
            ],
        )
        rpcapi.get_draft_references.return_value = []
        data = {
            "submitted_format": self.fmt.pk,
            "boilerplate": self.boilerplate.pk,
            "std_level": self.std_level.pk,
            "stream": self.stream.pk,
            "external_deadline": (date.today() + timedelta(days=30)).isoformat(),
            "labels": [],
        }
        with patch("datatracker.rpcapi.get_rpcapi_client", return_value=rpcapi):
            resp = self.client.post(
                "/api/rpc/submissions/4242/import/",
                data=json.dumps(data),
                content_type="application/json",
            )
        self.assertEqual(resp.status_code, 200, resp.content)
        approvals = FinalApproval.objects.filter(
            rfc_to_be__draft__name="draft-test-import-approvals"
        )
        self.assertEqual(
            sorted(approvals.values_list("approver__datatracker_id", flat=True)),
            [101, 102],
        )
        self.assertFalse(approvals.exclude(approved__isnull=True).exists())


@patch("datatracker.models.Document._fetch", return_value=None)
@patch(
    "datatracker.models.DatatrackerPerson.email",
    new=property(lambda person: f"{person.datatracker_id}@example.org"),
)
class IntakeMailTemplateTests(TestCase):
    def setUp(self):
        patcher = patch(
            "rpcauth.models.User.datatracker_person",
            autospec=True,
            return_value=DatatrackerPersonFactory(),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client.force_login(
            get_user_model().objects.create_user(username="mail-user", name="Mail")
        )
        self.rfc_to_be = RfcToBeFactory(
            rev="03", shepherd=DatatrackerPersonFactory(datatracker_id="200")
        )
        RfcAuthorFactory(
            rfc_to_be=self.rfc_to_be,
            datatracker_person=DatatrackerPersonFactory(datatracker_id="100"),
        )
        AdditionalEmail.objects.create(
            rfc_to_be=self.rfc_to_be, email="extra@example.org"
        )

    def intake(self):
        resp = self.client.get(f"/api/rpc/mailtemplate/{self.rfc_to_be.pk}/")
        self.assertEqual(resp.status_code, 200, resp.content)
        return next(
            t["template"] for t in resp.json() if t["template"]["msgtype"] == "intake"
        )

    def test_subject_names_the_draft_with_its_revision(self, *_):
        self.assertEqual(
            self.intake()["subject"],
            f"Document intake questions about {self.rfc_to_be.draft.name}-03",
        )

    def test_goes_to_authors_and_additional_emails(self, *_):
        self.assertEqual(self.intake()["to"], "100@example.org,extra@example.org")

    def test_copies_the_archive_rfc_editor_and_shepherd(self, *_):
        cc = self.intake()["cc"]
        for address in (
            "auth48archive@rfc-editor.org",
            "rfc-editor@rfc-editor.org",
            "200@example.org",
        ):
            self.assertIn(address, cc)

    def test_body_is_the_intake_text_unescaped(self, *_):
        body = self.intake()["body"]
        self.assertTrue(body.startswith("Author(s),"))
        self.assertIn("<tt/>", body)

    def _relate(self, relationship, rfc_number):
        RpcRelatedDocument.objects.create(
            relationship_id=relationship,
            source=self.rfc_to_be,
            target_rfctobe=RfcToBeFactory(rfc_number=rfc_number),
        )

    def test_cluster_section_names_the_cluster(self, *_):
        cluster = ClusterFactory(number=42)
        ClusterMember.objects.create(cluster=cluster, doc=self.rfc_to_be.draft)
        self.assertIn(
            "This document is part of Cluster 42:\n"
            "https://queue.rfc-editor.org/clusters/42/\n",
            self.intake()["body"],
        )

    def test_errata_section_names_the_obsoleted_and_updated_rfcs(self, *_):
        self._relate("obs", 4646)
        self._relate("updates", 4111)
        self._relate("updates", 4103)
        self.assertIn(
            "Because this document obsoletes RFC 4646 and updates RFCs 4103 and "
            "4111, please review\n"
            "the reported errata and confirm whether they have been addressed in this\n"
            "document or are not relevant:\n\n"
            "* RFC 4103 (https://www.rfc-editor.org/errata/rfc4103)\n\n"
            "* RFC 4111 (https://www.rfc-editor.org/errata/rfc4111)\n\n"
            "* RFC 4646 (https://www.rfc-editor.org/errata/rfc4646)\n\n\n"
            "x)  Would you like",
            self.intake()["body"],
        )

    def test_missing_xml_section_for_a_plaintext_submission(self, *_):
        self.rfc_to_be.submitted_format = SourceFormatNameFactory(slug="txt")
        self.rfc_to_be.save()
        body = self.intake()["body"]
        self.assertIn(
            "edited more carefully?\n\n\n"
            "5) We were unable to obtain an xml file from the Datatracker.\n",
            body,
        )
        self.assertIn("so that we may move forward.\n\n---\n", body)

    def test_sections_that_do_not_apply_are_left_out(self, *_):
        body = self.intake()["body"]
        self.assertNotIn("unable to obtain an xml file", body)
        self.assertIn("edited more carefully?\n\n---\n", body)
        self.assertNotIn("This document is part of Cluster", body)
        self.assertNotIn("reported errata", body)
        # The item before them is followed by the usual two blank lines.
        self.assertIn("related to these comments.\n\n\nx)  Would you like", body)


@patch("datatracker.models.Document._fetch", return_value=None)
@patch(
    "datatracker.models.DatatrackerPerson.email",
    new=property(lambda person: f"{person.datatracker_id}@example.org"),
)
class PublicationMailTemplateTests(TestCase):
    def setUp(self):
        self.client.force_login(
            get_user_model().objects.create_user(username="pub-mail-user", name="Pub")
        )

    def announcement_body(self, rfc_to_be):
        resp = self.client.get(f"/api/rpc/mailtemplate/{rfc_to_be.pk}/")
        self.assertEqual(resp.status_code, 200, resp.content)
        return next(
            t["template"]["body"]
            for t in resp.json()
            if t["template"]["msgtype"] == "publication"
        )

    def test_id_tag_uses_the_rfctobe_revision(self, *_):
        rfc_to_be = RfcToBeFactory(draft__rev="22", rev="23")
        body = self.announcement_body(rfc_to_be)
        self.assertIn(f"I-D Tag:    {rfc_to_be.draft.name}-23", body)


class RfcListTests(SimpleTestCase):
    def test_wording(self):
        self.assertEqual(_rfc_list([1]), "RFC 1")
        self.assertEqual(_rfc_list([1, 2]), "RFCs 1 and 2")
        self.assertEqual(_rfc_list([1, 2, 3]), "RFCs 1, 2, and 3")


class EnqueueTests(TestCase):
    """POST /api/rpc/documents/<name>/enqueue/ is for RPC team members only."""

    def setUp(self):
        self.people = {}
        patcher = patch("rpcauth.models.User.rpcperson", autospec=True)
        patcher.start().side_effect = lambda user: self.people.get(user.pk)
        self.addCleanup(patcher.stop)
        fetch_patcher = patch(
            "datatracker.models.DatatrackerPerson._fetch", return_value="Test Person"
        )
        fetch_patcher.start()
        self.addCleanup(fetch_patcher.stop)
        self.rfctobe = RfcToBeFactory(
            draft__name="draft-test-enqueue",
            disposition=DispositionNameFactory(slug="created"),
        )

    def _enqueue(self):
        return self.client.post(
            f"/api/rpc/documents/{self.rfctobe.draft.name}/enqueue/"
        )

    def test_user_without_rpc_person_is_refused(self):
        superuser = get_user_model().objects.create_superuser(
            username="admin", password="pw"
        )
        self.client.force_login(superuser)
        resp = self._enqueue()
        self.assertEqual(resp.status_code, 403)
        self.rfctobe.refresh_from_db()
        self.assertEqual(self.rfctobe.disposition_id, "created")
        self.assertFalse(Assignment.objects.filter(rfc_to_be=self.rfctobe).exists())

    def test_rpc_person_enqueues_and_is_recorded_as_enqueuer(self):
        person = RpcPersonFactory()
        user = get_user_model().objects.create_user(username="rpc-member")
        self.people[user.pk] = person
        self.client.force_login(user)
        resp = self._enqueue()
        self.assertEqual(resp.status_code, 200, resp.content)
        self.rfctobe.refresh_from_db()
        self.assertEqual(self.rfctobe.disposition_id, "in_progress")
        assignment = Assignment.objects.get(rfc_to_be=self.rfctobe)
        self.assertEqual(
            (assignment.role_id, assignment.person, assignment.state),
            ("enqueuer", person, Assignment.State.DONE),
        )


@patch("datatracker.models.DatatrackerPerson._fetch", return_value="Test Person")
class WithdrawDocumentTests(TestCase):
    """Withdrawing a document withdraws its active assignments."""

    def setUp(self):
        self.client.force_login(
            get_user_model().objects.create_user(
                username="withdraw-user", password="pw", name="Withdraw User"
            )
        )
        self.rfc = RfcToBeFactory(
            draft__name="draft-test-withdraw",
            disposition=DispositionNameFactory(slug="in_progress"),
        )
        DispositionNameFactory(slug="withdrawn")
        self.editor = AssignmentFactory(
            rfc_to_be=self.rfc,
            role=RpcRoleFactory(slug="first_editor"),
            state=Assignment.State.IN_PROGRESS,
        )

    def withdraw(self):
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.client.patch(
                f"/api/rpc/documents/{self.rfc.draft.name}/",
                data=json.dumps({"disposition_slug": "withdrawn"}),
                content_type="application/json",
            )
        self.assertEqual(resp.status_code, 200, resp.content)

    def test_active_assignment_is_withdrawn(self, _fetch):
        self.withdraw()
        self.editor.refresh_from_db()
        self.assertEqual(self.editor.state, Assignment.State.WITHDRAWN)
        self.assertFalse(self.rfc.assignment_set.active().exists())

    def test_blocked_document_keeps_no_active_assignment(self, _fetch):
        RpcRoleFactory(slug="blocked")
        label = LabelFactory(slug="author-input-required")
        with self.captureOnCommitCallbacks(execute=True):
            self.rfc.labels.add(label)
        self.assertTrue(self.rfc.assignment_set.filter(role__slug="blocked").active())

        self.withdraw()
        # A label change re-evaluates the block; it must not restore held work.
        with self.captureOnCommitCallbacks(execute=True):
            self.rfc.labels.remove(label)

        self.assertFalse(self.rfc.assignment_set.active().exists())
        self.assertTrue(
            RfcToBeBlockingReason.objects.filter(
                rfc_to_be=self.rfc, resolved__isnull=True
            ).exists()
        )


class RpcProcessingTests(TestCase):
    def setUp(self):
        self.client.force_login(
            get_user_model().objects.create_user(
                username="rpc-processing-user", password="pw", name="Processing User"
            )
        )
        self.rfc = RfcToBeFactory(draft__name="draft-test-rpc-processing")
        self.url = f"/api/rpc/documents/{self.rfc.draft.name}/rpc_processing/"

    def start_final_review(self):
        AssignmentFactory(
            rfc_to_be=self.rfc, role=RpcRoleFactory(slug="final_review_editor")
        )

    def block(self, slug=BlockingReason.FINAL_APPROVAL_PENDING):
        reason, _ = BlockingReason.objects.get_or_create(
            slug=slug, defaults={"name": slug}
        )
        return RfcToBeBlockingReason.objects.create(rfc_to_be=self.rfc, reason=reason)

    def annotated(self):
        return RfcToBe.objects.with_final_review_state().get(pk=self.rfc.pk)

    def test_start_requires_final_review(self):
        resp = self.client.post(self.url)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertFalse(RpcProcessingPeriod.objects.exists())

    def test_start_requires_block(self):
        self.start_final_review()
        resp = self.client.post(self.url)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertFalse(RpcProcessingPeriod.objects.exists())

    def test_start_requires_final_review_block(self):
        self.start_final_review()
        self.block(BlockingReason.MANUAL_HOLD)
        resp = self.client.post(self.url)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertFalse(RpcProcessingPeriod.objects.exists())

    def test_final_review_reasons_resolved_ends_processing(self):
        self.start_final_review()
        approval = self.block()
        refqueue = self.block(BlockingReason.REFQUEUE_PUBLISH_INCOMPLETE)
        period = RpcProcessingPeriod.objects.create(rfc_to_be=self.rfc)

        _sync_block_reasons(self.rfc, {BlockingReason.REFQUEUE_PUBLISH_INCOMPLETE})

        approval.refresh_from_db()
        refqueue.refresh_from_db()
        period.refresh_from_db()
        self.assertEqual(period.ended, approval.resolved)
        self.assertIsNone(refqueue.resolved)

    def test_final_review_reason_left_keeps_processing(self):
        self.start_final_review()
        self.block()
        self.block(BlockingReason.ACTION_HOLDER_ACTIVE)
        period = RpcProcessingPeriod.objects.create(rfc_to_be=self.rfc)

        _sync_block_reasons(self.rfc, {BlockingReason.ACTION_HOLDER_ACTIVE})

        period.refresh_from_db()
        self.assertIsNone(period.ended)

    def test_start_and_stop(self):
        self.start_final_review()
        self.block()
        self.assertTrue(self.annotated().in_final_review)
        self.assertFalse(self.annotated().rpc_processing)

        resp = self.client.post(self.url)
        self.assertEqual(resp.status_code, 204, resp.content)
        self.assertTrue(self.annotated().rpc_processing)

        resp = self.client.post(self.url)
        self.assertEqual(resp.status_code, 204, resp.content)
        self.assertEqual(
            RpcProcessingPeriod.objects.filter(rfc_to_be=self.rfc).count(), 1
        )

        resp = self.client.delete(self.url)
        self.assertEqual(resp.status_code, 204, resp.content)
        self.assertFalse(self.annotated().rpc_processing)
        period = RpcProcessingPeriod.objects.get(rfc_to_be=self.rfc)
        self.assertIsNotNone(period.ended)

    def test_stop_without_open_period(self):
        resp = self.client.delete(self.url)
        self.assertEqual(resp.status_code, 204, resp.content)
        self.assertFalse(RpcProcessingPeriod.objects.exists())
