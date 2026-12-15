# Copyright The IETF Trust 2023-2026, All Rights Reserved

import datetime
import logging
import re
from collections import defaultdict, namedtuple
from dataclasses import dataclass

import django_filters
import rpcapi_client
from django import forms
from django.core.cache import cache
from django.db import transaction
from django.db.models import Max, OuterRef, Prefetch, Q, Subquery
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.template.loader import render_to_string
from django.utils import timezone
from django_filters import rest_framework as filters
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
    extend_schema_view,
    inline_serializer,
)
from rest_framework import filters as drf_filters
from rest_framework import mixins, serializers, status, views, viewsets
from rest_framework.decorators import (
    action,
    api_view,
)
from rest_framework.exceptions import (
    APIException,
    NotAuthenticated,
    NotFound,
    PermissionDenied,
    ValidationError,
)
from rest_framework.generics import ListAPIView
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rules.contrib.rest_framework import AutoPermissionViewSetMixin

from datatracker.models import DatatrackerPerson, Document
from datatracker.rpcapi import datatracker_api, get_rpcapi_client, with_rpcapi
from utils.rest_framework.permissions import HasApiKey

from .dt_v1_api_utils import (
    DatatrackerFetchFailure,
    datatracker_group_list_email,
    datatracker_group_name,
)
from .lifecycle import draft_repo
from .lifecycle.blocked_assignments import (
    apply_manual_block,
    apply_manual_unblock,
)
from .lifecycle.final_approvals import (
    drop_pending_final_approvals_for_author,
    ensure_final_approval_for_author,
)
from .lifecycle.metadata import Metadata, MetadataComparator
from .lifecycle.publication import (
    begin_publication_attempt,
    can_publish,
    clear_failed_publication_attempt,
    validate_ready_to_publish,
)
from .models import (
    ASSIGNMENT_INACTIVE_STATES,
    ActionHolder,
    AdditionalEmail,
    ApprovalLogMessage,
    Assignment,
    BlockingReason,
    Capability,
    Cluster,
    ClusterMember,
    ClusterNote,
    DispositionName,
    DocRelationshipName,
    EditorialNote,
    FinalApproval,
    Label,
    MetadataValidationResults,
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
    SourceFormatName,
    StdLevelName,
    StreamName,
    SubseriesMember,
    SubseriesTypeName,
    TlpBoilerplateChoiceName,
    UnusableRfcNumber,
)
from .pagination import DefaultLimitOffsetPagination
from .permissions import IsManager, is_manager
from .rfcindex import mark_rfcindex_as_dirty
from .serializers import (
    NO_HEAD_SHA_SENTINEL,
    ActionHolderSerializer,
    AdditionalEmailSerializer,
    ApprovalLogMessageSerializer,
    AssignmentSerializer,
    AssignmentTimelineSerializer,
    AuthorOrderSerializer,
    BaseDatatrackerPersonSerializer,
    CapabilitySerializer,
    ClusterAddRemoveDocumentSerializer,
    ClusterMemberHistorySerializer,
    ClusterNoteSerializer,
    ClusterReorderDocumentsSerializer,
    ClusterSerializer,
    CompletedAssignmentSerializer,
    CreateActionHolderSerializer,
    CreateFinalApprovalSerializer,
    CreateRfcAuthorSerializer,
    CreateRfcToBeSerializer,
    CreateRpcPersonSerializer,
    CreateRpcRelatedDocumentSerializer,
    DocumentAssignmentSerializer,
    DocumentCommentSerializer,
    EditorialNoteSerializer,
    FinalApprovalSerializer,
    HistorySerializer,
    IanaStatusSerializer,
    LabelSerializer,
    MailMessageSerializer,
    MailResponseSerializer,
    MailTemplateSerializer,
    MetadataValidationResultsSerializer,
    NameSerializer,
    NestedAssignmentSerializer,
    NotificationSerializer,
    PublicClusterSerializer,
    PublicQueueItemSerializer,
    PublishRfcSerializer,
    PublishRfcStatusSerializer,
    QueueCountsSerializer,
    QueueCountStatsSerializer,
    QueueItemSerializer,
    QueuePublishedStatsSerializer,
    QueueStatsSerializer,
    RfcAuthorSerializer,
    RfcToBeSerializer,
    RpcPersonSerializer,
    RpcRelatedDocumentSerializer,
    RpcRoleSerializer,
    Submission,
    SubmissionListItemSerializer,
    SubmissionSerializer,
    SubseriesDoc,
    SubseriesDocSerializer,
    SubseriesMemberSerializer,
    SubseriesTypeNameSerializer,
    UnusableRfcNumberSerializer,
    VersionInfoSerializer,
    collect_rfctobe_history,
)
from .stats.rollups import (
    queue_counts_rollup,
    queue_published_rollup,
    queue_rollup,
)
from .stats.timeline import build_document_timeline
from .tasks import (
    compute_deep_references_task,
    create_draft_repo_task,
    publish_rfctobe_task,
    send_mail_task,
    set_stream_manager_task,
    validate_metadata_task,
)
from .utils import (
    VersionInfo,
    add_doc_to_cluster,
    create_cluster,
    create_rpc_related_document,
    get_or_create_draft_by_name,
    rpc_person_name_map,
)

logger = logging.getLogger(__name__)


PUB_QUEUE_API_KEY_ENDPOINT = "api.pubq"

# Search keywords (lowercased, with spaces, "-" and "_" removed) that match
# April 1st RFCs.
APRIL_FIRST_SEARCH_KEYWORDS = {"april1", "april1st", "aprilfirst"}


def resolve_rfctobe(identifier: str) -> RfcToBe:
    """Return the RfcToBe for a given identifier.

    Identifiers are resolved in order:
    - Numeric string → direct lookup by RfcToBe.pk (allows linking withdrawn records)
    - 'rfc1234' → lookup by rfc_number; non-withdrawn preferred
    - Draft name → lookup by draft name; non-withdrawn preferred
    """
    if identifier.isdigit():
        return get_object_or_404(RfcToBe, pk=int(identifier))
    if identifier.lower().startswith("rfc") and identifier[3:].strip().isdigit():
        rfc_number = int(identifier[3:].strip())
        qs = RfcToBe.objects.filter(rfc_number=rfc_number)
        obj = qs.exclude(disposition_id="withdrawn").first() or qs.first()
        if obj is None:
            raise NotFound(f"No RfcToBe found for RFC number {rfc_number}")
        return obj
    qs = RfcToBe.objects.filter(draft__name=identifier)
    obj = qs.exclude(disposition_id="withdrawn").first() or qs.first()
    if obj is None:
        raise NotFound(f"No record found for '{identifier}'")
    return obj


def apply_submission_cluster_membership(
    *,
    current_doc: Document,
    reference_docs: list[Document],
    received_reference_ids: set[int],
    has_not_received_refs: bool = False,
) -> Cluster | None:
    """Place imported document into an existing reference cluster or create a new one.

    If either the current document or any of its references is already in a cluster,
    all unclustered documents join that cluster. Otherwise a new cluster is created
    and all documents are added to it. If there are no references (received or not),
    no cluster is created.
    """

    if not reference_docs and not received_reference_ids and not has_not_received_refs:
        return None

    all_docs = {current_doc.pk: current_doc}
    for doc in reference_docs:
        all_docs.setdefault(doc.pk, doc)

    existing_member = (
        ClusterMember.objects.select_related("cluster")
        .filter(doc_id__in=all_docs)
        .first()
    )

    if existing_member is not None:
        for doc in all_docs.values():
            add_doc_to_cluster(existing_member.cluster, doc)
        return existing_member.cluster

    cluster = create_cluster()
    for doc in all_docs.values():
        add_doc_to_cluster(cluster, doc)
    return cluster


@extend_schema(operation_id="version", responses=VersionInfoSerializer)
@api_view(["GET"])
def version(request):
    """Get application version information"""
    return JsonResponse(VersionInfoSerializer(VersionInfo()).data)


@extend_schema(
    operation_id="profile",
    responses=inline_serializer(
        name="Profile",
        fields={
            "authenticated": serializers.BooleanField(),
            "id": serializers.IntegerField(),
            "name": serializers.CharField(),
            "avatar": serializers.CharField(),
            "rpcPersonId": serializers.IntegerField(allow_null=True),
            "isManager": serializers.BooleanField(),
        },
    ),
)
@api_view(["GET"])
def profile(request):
    """Get profile of current user"""
    user = request.user
    if not user.is_authenticated:
        return JsonResponse({"authenticated": False})
    rpcperson = user.rpcperson()

    return JsonResponse(
        {
            "authenticated": True,
            "id": user.pk,
            "name": user.name,
            "avatar": user.avatar,
            "rpcPersonId": rpcperson.id if rpcperson is not None else None,
            "isManager": is_manager(user),
        }
    )


# This is for debugging / demo purposes only!
@extend_schema(operation_id="profile_retrieve_demo_only", responses=OpenApiTypes.OBJECT)
@api_view(["GET"])
def profile_as_person(request, rpc_person_id):
    rpcperson = RpcPerson.objects.filter(pk=rpc_person_id).first()
    if rpcperson is None:
        return Response(status=404)
    return JsonResponse(
        {
            "authenticated": request.user.is_authenticated,
            "id": None,
            "name": rpcperson.datatracker_person.plain_name,
            "avatar": rpcperson.datatracker_person.picture,
            "rpcPersonId": rpcperson.id,
            "isManager": (
                False
                if rpcperson is None
                else rpcperson.can_hold_role.filter(slug="manager").exists()
            ),
        }
    )


def extend_schema_with_draft_name(actions=None):
    if actions is None:
        actions = [
            "list",
            "retrieve",
            "create",
            "update",
            "partial_update",
            "destroy",
        ]
    return extend_schema_view(
        **{
            action: extend_schema(
                parameters=[OpenApiParameter("draft_name", OpenApiTypes.STR, "path")]
            )
            for action in actions
        }
    )


class RpcPersonViewSet(
    mixins.CreateModelMixin, mixins.UpdateModelMixin, viewsets.ReadOnlyModelViewSet
):
    serializer_class = RpcPersonSerializer
    queryset = RpcPerson.objects.select_related("datatracker_person").prefetch_related(
        "capable_of", "can_hold_role"
    )
    filter_backends = (filters.DjangoFilterBackend,)
    filterset_fields = ["is_active"]
    # PATCH only: of a person, only is_active and hours_per_week can be written,
    # so there is no whole person to PUT.
    http_method_names = ["get", "post", "patch", "head", "options"]

    def get_permissions(self):
        if self.action in ("create", "partial_update"):
            return [IsAuthenticated(), IsManager()]
        return super().get_permissions()

    def get_serializer_class(self):
        if self.action == "create":
            return CreateRpcPersonSerializer
        return super().get_serializer_class()

    @with_rpcapi
    def perform_create(self, serializer, rpcapi: rpcapi_client.PurpleApi):
        email = serializer.validated_data["datatracker_email"]
        try:
            with datatracker_api():
                dt_person, _ = DatatrackerPerson.objects.first_or_create_by_email(
                    email, rpcapi=rpcapi
                )
        except DatatrackerPerson.DoesNotExist:
            raise ValidationError(
                {"datatracker_email": "No Datatracker account found for this email."}
            ) from None
        if RpcPerson.objects.filter(datatracker_person=dt_person).exists():
            raise ValidationError(
                {"datatracker_email": "This person is already a team member."}
            )
        serializer.save(datatracker_person=dt_person)

    @with_rpcapi
    def get_serializer_context(self, rpcapi: rpcapi_client.PurpleApi):
        """Add context to the serializer"""
        if self.action not in ("list", "retrieve"):
            return super().get_serializer_context()
        return super().get_serializer_context() | {
            "name_map": rpc_person_name_map(rpcapi)
        }


class RpcPersonAssignmentViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    """Assignments for a specific RPC Person

    URL router must provide the `person_id` kwarg
    """

    queryset = Assignment.objects.exclude(state__in=ASSIGNMENT_INACTIVE_STATES)
    serializer_class = NestedAssignmentSerializer

    def get_queryset(self):
        req_person_id = int(self.kwargs["person_id"])

        HistoricalRfcToBe = RfcToBe.history.model
        enqueued_at_subquery = Subquery(
            HistoricalRfcToBe.objects.filter(
                id=OuterRef("rfc_to_be_id"), history_type="+"
            )
            .order_by("history_date")
            .values("history_date")[:1]
        )

        HistoricalAssignment = Assignment.history.model
        assigned_at_subquery = Subquery(
            HistoricalAssignment.objects.filter(id=OuterRef("id"), history_type="+")
            .order_by("history_date")
            .values("history_date")[:1]
        )

        queryset = (
            super()
            .get_queryset()
            .select_related("rfc_to_be__draft", "person__datatracker_person")
            .filter(person_id=req_person_id)
            .prefetch_related(
                Prefetch(
                    "rfc_to_be__rfctobeblockingreason_set",
                    queryset=RfcToBeBlockingReason.objects.filter(
                        resolved__isnull=True
                    ).select_related("reason"),
                    to_attr="blocking_reasons",
                )
            )
            .annotate(
                enqueued_at=enqueued_at_subquery,
                assigned_at=assigned_at_subquery,
            )
        )

        return queryset

    @extend_schema(
        operation_id="rpc_person_assignments_completed_list",
        parameters=[OpenApiParameter("person_id", int, OpenApiParameter.PATH)],
        responses=CompletedAssignmentSerializer(many=True),
    )
    @action(
        detail=False,
        methods=["get"],
        url_path="completed",
        serializer_class=CompletedAssignmentSerializer,
        pagination_class=None,
    )
    def completed(self, request, person_id):
        """Completed assignments for the person, newest first."""
        HistoricalAssignment = Assignment.history.model
        completed_at = Subquery(
            HistoricalAssignment.objects.filter(
                id=OuterRef("id"), state=Assignment.State.DONE
            )
            .order_by("history_date")
            .values("history_date")[:1]
        )
        # Not get_queryset(): the list excludes done assignments by design.
        queryset = (
            Assignment.objects.filter(
                person_id=int(person_id), state=Assignment.State.DONE
            )
            .exclude(role_id="blocked")
            .select_related("rfc_to_be__draft", "rfc_to_be__disposition")
            .prefetch_related("rfc_to_be__labels")
            .annotate(completed_at=completed_at)
            .order_by("-completed_at", "-pk")
        )
        return Response(self.get_serializer(queryset, many=True).data)


@extend_schema(
    operation_id="submissions_list", responses=SubmissionListItemSerializer(many=True)
)
@api_view(["GET"])
@with_rpcapi
def submissions(request, *, rpcapi: rpcapi_client.PurpleApi):
    """Retrieve submitted docs not yet in the purple queue

    Returns documents in datatracker that have been submitted to the RPC but are
    not yet in the queue

    [
        {
            "id": 123456,
            "name": "draft-foo-bar",
            "stream": "ietf",
            "submitted" : "2023-09-19"
        }
        ...
    ]

    Fed by doing a server->server API query that returns essentially the union of:
    >>> Document.objects.filter(states__type_id="draft-iesg",
    ... states__slug__in=["approved","ann"])
    <QuerySet [
        <Document: draft-ietf-bess-pbb-evpn-isid-cmacflush>,
        <Document: draft-ietf-dnssd-update-lease>,
        ...
    ]>
    and
    >>> Document.objects.filter(states__type_id__in=["draft-stream-iab",
    ... "draft-stream-irtf","draft-stream-ise"],states__slug__in=["rfc-edit"])
    <QuerySet [
        <Document: draft-iab-m-ten-workshop>,
        <Document: draft-irtf-cfrg-spake2>,
        ...
    ]>
    and SOMETHING ABOUT THE EDITORIAL STREAM...

    Those queries overreturn - there may be things, particularly not from the IETF
    stream that are already in the queue.
    This api will filter those out.
    """
    # Get submissions list from Datatracker
    with datatracker_api():
        submitted = rpcapi.submitted_to_rpc()
    # Filter out I-Ds that already have an active (non-withdrawn) RfcToBe
    already_in_queue = (
        RfcToBe.objects.filter(draft__datatracker_id__in=[s.id for s in submitted])
        .exclude(disposition__slug="withdrawn")
        .values_list("draft__datatracker_id", flat=True)
    )
    submitted = [s for s in submitted if s.id not in already_in_queue]
    return Response(SubmissionListItemSerializer(submitted, many=True).data)


@extend_schema(operation_id="submissions_retrieve", responses=SubmissionSerializer)
@api_view(["GET"])
@with_rpcapi
def submission(request, document_id, rpcapi: rpcapi_client.PurpleApi):
    # Create a Document to which the RfcToBe can refer. If it already exists, update
    # its values with whatever the datatracker currently says.
    with datatracker_api():
        draft = rpcapi.get_draft_by_id(document_id)
    if draft is None:
        raise NotFound(f"No draft found with id {document_id}")
    subm = Submission.from_rpcapi_draft(draft)
    # draft.shepherd is a datatracker person id; resolve it to a display name.
    if draft.shepherd is not None:
        with datatracker_api():
            # Catch exception inside datatracker_api(), a missing shepherd must not
            # block the import preview; display a error message instead.
            try:
                shepherd = rpcapi.get_person_by_id(draft.shepherd)
                subm.shepherd = shepherd.plain_name if shepherd is not None else ""
            except rpcapi_client.exceptions.ApiException:
                subm.shepherd = f"#{draft.shepherd} (name unavailable)"
    return Response(SubmissionSerializer(subm).data)


def upgrade_references_to_rfctobe(rfctobe):
    """Adopt references that were waiting on rfctobe's draft as a bare Document.

    not-received 1G refs become refqueue and are re-linked to the new RfcToBe (so
    the blocking gates, which key off target_rfctobe, can see them); not-received
    2G/3G refs are deleted. Returns the upgraded source drafts, their datatracker
    ids, and the source ids whose 2G references need recomputation.
    """
    recompute_source_ids: set[int] = set()
    upgraded_source_docs: list[Document] = []
    upgraded_source_datatracker_ids: set[int] = set()
    refqueue_rel = DocRelationshipName.objects.get(
        slug=DocRelationshipName.REFQUEUE_RELATIONSHIP_SLUG
    )
    existing_references = RpcRelatedDocument.objects.filter(
        target_document__name=rfctobe.draft.name,
        relationship__slug__in=DocRelationshipName.NOT_RECEIVED_RELATIONSHIP_SLUGS,
    ).select_related("source__draft")
    for existing_reference in existing_references:
        if (
            existing_reference.relationship.slug
            == DocRelationshipName.NOT_RECEIVED_RELATIONSHIP_SLUG
        ):
            duplicate = (
                RpcRelatedDocument.objects.filter(
                    source=existing_reference.source,
                    target_rfctobe=rfctobe,
                    relationship=refqueue_rel,
                )
                .exclude(pk=existing_reference.pk)
                .exists()
            )
            if duplicate:
                existing_reference.delete()
                continue
            existing_reference.relationship = refqueue_rel
            existing_reference.target_document = None
            existing_reference.target_rfctobe = rfctobe
            existing_reference.save()
            source_draft = existing_reference.source.draft
            upgraded_source_docs.append(source_draft)
            if source_draft.datatracker_id is not None:
                upgraded_source_datatracker_ids.add(source_draft.datatracker_id)
        else:
            if (
                existing_reference.relationship.slug
                == DocRelationshipName.NOT_RECEIVED_2G_RELATIONSHIP_SLUG
            ):
                # schedule recomputation to clean up deleted 2G references.
                recompute_source_ids.add(existing_reference.source_id)
            existing_reference.delete()
    return upgraded_source_docs, upgraded_source_datatracker_ids, recompute_source_ids


@extend_schema(
    operation_id="submissions_import",
    request=CreateRfcToBeSerializer,
    responses=RfcToBeSerializer,
)
@api_view(["POST"])
@with_rpcapi
def import_submission(request, document_id, rpcapi: rpcapi_client.PurpleApi):
    """View to import a submission and create an RfcToBe"""
    # fetch and create a draft if needed
    draft_info = rpcapi.get_draft_by_id(document_id)
    if draft_info is None:
        return Response(status=404)
    draft, created = Document.objects.update_or_create(
        datatracker_id=document_id,
        defaults={
            "name": draft_info.name,
            "rev": draft_info.rev,
            "title": draft_info.title,
            "group": draft_info.group,
            "stream": draft_info.stream,
            "pages": draft_info.pages,
            "intended_std_level": draft_info.intended_std_level or "",
        },
    )

    # Check whether shepherd / ad exist
    if draft.shepherd is not None:
        shepherd, _ = DatatrackerPerson.objects.get_or_create(
            datatracker_id=draft.shepherd
        )
    else:
        shepherd = None
    if draft.ad is not None and draft.stream == "ietf":
        iesg_contact, _ = DatatrackerPerson.objects.get_or_create(
            datatracker_id=draft.ad
        )
    else:
        iesg_contact = None

    # Create the RfcToBe
    serializer = CreateRfcToBeSerializer(
        data=request.data
        | {
            "draft": draft.pk,
            "title": draft.title,
            "group": draft.group,
            "abstract": draft.abstract,
            "shepherd": shepherd.pk if shepherd is not None else None,
            "iesg_contact": iesg_contact.pk if iesg_contact is not None else None,
            "pages": draft.pages,
            "rev": draft.rev,
            "consensus": draft_info.consensus,
        }
    )
    if serializer.is_valid():
        with transaction.atomic():
            rfctobe = serializer.save()

            # Adopt references that were waiting on this draft as a bare Document.
            (
                upgraded_source_docs,
                upgraded_source_datatracker_ids,
                recompute_source_ids,
            ) = upgrade_references_to_rfctobe(rfctobe)

            if upgraded_source_docs:
                apply_submission_cluster_membership(
                    current_doc=rfctobe.draft,
                    reference_docs=upgraded_source_docs,
                    received_reference_ids=upgraded_source_datatracker_ids,
                )

            for source_id in recompute_source_ids:
                ref_1g = RpcRelatedDocument.objects.filter(
                    source_id=source_id,
                    relationship__slug__in=[
                        DocRelationshipName.NOT_RECEIVED_RELATIONSHIP_SLUG,
                        DocRelationshipName.REFQUEUE_RELATIONSHIP_SLUG,
                    ],
                ).first()
                if ref_1g:
                    transaction.on_commit(
                        lambda pk=ref_1g.pk: compute_deep_references_task.delay(pk)
                    )

            # Find normative references and store them as RelatedDocs
            # Get ref list from Datatracker
            with datatracker_api():
                references = rpcapi.get_draft_references(document_id)
            # Filter out I-Ds that already have an RfcToBe
            reference_ids = [s.id for s in references]
            existing_rfc_to_be = dict(
                RfcToBe.objects.filter(
                    draft__datatracker_id__in=reference_ids
                ).values_list("draft__datatracker_id", "disposition__slug")
            )
            reference_docs: list[Document] = []
            received_reference_ids: set[int] = set()
            has_not_received_refs = False
            for reference in references:
                # Create a RelatedDoc for each normative reference
                if reference.id not in existing_rfc_to_be:
                    # Get the draft for the reference, otherwise create it
                    try:
                        draft = Document.objects.get(datatracker_id=reference.id)
                    except Document.DoesNotExist as err:
                        draft_info_ref = rpcapi.get_draft_by_id(reference.id)
                        if draft_info_ref is None:
                            raise NotFound(
                                "Unable to get draft info for reference"
                            ) from err
                        draft, _ = Document.objects.get_or_create(
                            datatracker_id=reference.id,
                            defaults={
                                "name": draft_info_ref.name,
                                "rev": draft_info_ref.rev,
                                "title": draft_info_ref.title,
                                "group": draft_info_ref.group,
                                "stream": draft_info_ref.stream,
                                "pages": draft_info_ref.pages,
                                "intended_std_level": draft_info_ref.intended_std_level
                                or "",
                            },
                        )
                    create_rpc_related_document("not-received", rfctobe.pk, draft.name)
                    has_not_received_refs = True
                else:
                    disposition = existing_rfc_to_be[reference.id]
                    if disposition in ("created", "in_progress"):
                        create_rpc_related_document(
                            "refqueue", rfctobe.pk, reference.name
                        )
                        received_reference_ids.add(reference.id)
                    elif disposition == "withdrawn":
                        create_rpc_related_document(
                            "withdrawnref", rfctobe.pk, reference.name
                        )
                        received_reference_ids.add(reference.id)
                    elif disposition == "published":
                        received_reference_ids.add(reference.id)
                    else:
                        pass  # ignoring references to already published RfcToBe

                    try:
                        reference_doc = Document.objects.get(
                            datatracker_id=reference.id
                        )
                    except Document.DoesNotExist as err:
                        raise APIException(
                            "Data inconsistency: expected a Document row for "
                            f"reference id {reference.id}"
                        ) from err
                    reference_docs.append(reference_doc)

            apply_submission_cluster_membership(
                current_doc=rfctobe.draft,
                reference_docs=reference_docs,
                received_reference_ids=received_reference_ids,
                has_not_received_refs=has_not_received_refs,
            )

            transaction.on_commit(lambda: set_stream_manager_task.delay(rfctobe.pk))
            if draft_repo.is_enabled():
                importer = request.user.rpcperson()
                importer_id = importer.pk if importer else None
                transaction.on_commit(
                    lambda: create_draft_repo_task.delay(rfctobe.pk, importer_id)
                )

            # create the authors
            if draft_info is None:
                draft_info = rpcapi.get_draft_by_id(document_id)
            author_order = 1
            for author in draft_info.authors:
                datatracker_person, _ = DatatrackerPerson.objects.get_or_create(
                    datatracker_id=author.person
                )
                author_serializer = CreateRfcAuthorSerializer(
                    data={
                        "titlepage_name": author.plain_name,
                        "affiliation": author.affiliation,
                    }
                )
                if author_serializer.is_valid():
                    author = author_serializer.save(
                        datatracker_person=datatracker_person,
                        rfc_to_be=rfctobe,
                        order=author_order,
                    )
                    ensure_final_approval_for_author(author)
                    author_order += 1
                else:
                    return Response(author_serializer.errors, status=400)

            response_data = RfcToBeSerializer(rfctobe).data

        return Response(response_data)
    else:
        return Response(serializer.errors, status=400)


class QueueFilter(django_filters.FilterSet):
    pending_final_approval = django_filters.BooleanFilter(
        method="filter_pending_final_approval",
        help_text="Filter by pending final approval status, true returns drafts with "
        "at least one pending final approval, false returns drafts where all final "
        "approvals are approved.",
    )
    pending_final_review = django_filters.BooleanFilter(
        method="filter_pending_final_review",
        help_text="Filter by final review status. False returns drafts whose final "
        "review is done: published, or with a final_review_editor assignment that is "
        "not withdrawn, at least one author approval, all approvals approved, and no "
        "uncompleted action holder. True returns drafts with such an assignment whose "
        "final review is not done.",
    )

    def filter_pending_final_approval(self, queryset, name, value):
        if value is True:
            # has at least one FinalApproval with approved=None
            return queryset.filter(
                finalapproval__isnull=False, finalapproval__approved__isnull=True
            ).distinct()
        elif value is False:
            # ALL FinalApprovals are approved (no pending approvals)
            return (
                queryset.filter(finalapproval__isnull=False)
                .exclude(finalapproval__approved__isnull=True)
                .distinct()
            )
        return queryset

    def filter_pending_final_review(self, queryset, name, value):
        if value is True:
            return queryset.final_review_pending()
        elif value is False:
            return queryset.final_review_done()
        return queryset

    class Meta:
        model = RfcToBe
        fields = ["disposition", "pending_final_approval", "pending_final_review"]


@extend_schema_view(
    get=extend_schema(
        operation_id="queue_counts", responses={200: QueueCountsSerializer}
    )
)
class QueueCounts(views.APIView):
    """Item counts for each queue tab"""

    CACHE_KEY = "queue_counts"
    CACHE_TTL = 60  # seconds

    @extend_schema(operation_id="queue_counts", responses={200: QueueCountsSerializer})
    def get(self, request):
        cached = cache.get(self.CACHE_KEY)
        if cached is not None:
            return Response(cached)

        enqueuing = RfcToBe.objects.filter(disposition__slug="created").count()
        queue = RfcToBe.objects.filter(disposition__slug="in_progress").count()
        days_ago = timezone.now() - datetime.timedelta(days=30)
        published = RfcToBe.objects.filter(
            disposition__slug="published", published_at__gte=days_ago
        ).count()
        pending_announcement = (
            RfcToBe.objects.in_queue()
            .filter(finalapproval__isnull=False)
            .exclude(finalapproval__approved__isnull=True)
            .filter(assignment__role__slug="publisher")
            .exclude(assignment__state__in=ASSIGNMENT_INACTIVE_STATES)
            .distinct()
            .count()
        )
        try:
            rpcapi = get_rpcapi_client()
            with datatracker_api():
                submitted = rpcapi.submitted_to_rpc()
            already_in_queue = set(
                RfcToBe.objects.filter(
                    draft__datatracker_id__in=[s.id for s in submitted]
                ).values_list("draft__datatracker_id", flat=True)
            )
            submissions = sum(1 for s in submitted if s.id not in already_in_queue)
        except Exception:
            submissions = None

        data = QueueCountsSerializer(
            {
                "submissions": submissions,
                "enqueuing": enqueuing,
                "queue": queue,
                "pending_announcement": pending_announcement,
                "published": published,
            }
        ).data
        cache.set(self.CACHE_KEY, data, self.CACHE_TTL)
        return Response(data)


def _collect_queue_person_ids(items) -> list[int]:
    """Collect all DatatrackerPerson IDs from action holders and final approvals."""
    ids: set[int] = set()
    for item in items:
        for ah in item.active_actionholders:
            if ah.datatracker_person_id is not None:
                ids.add(ah.datatracker_person.datatracker_id)
        for fa in item.finalapproval_set.all():
            if fa.approver_id is not None:
                ids.add(fa.approver.datatracker_id)
            if fa.overriding_approver_id is not None:
                ids.add(fa.overriding_approver.datatracker_id)
    return list(ids)


class QueueList(ListAPIView):
    """Queue view for purple application"""

    queryset = (
        RfcToBe.objects.in_queue()
        .with_enqueued_at()
        .with_final_review_started_at()
        .select_related("draft")
        .prefetch_related("labels")
        .with_cluster()
        .with_active_assignments()
        .with_activity_assignments()
        .with_active_actionholders()
        .with_blocking_reasons()
        .with_final_approvals()
        .order_by("enqueued_at", "pk")
    )
    serializer_class = QueueItemSerializer
    filter_backends = (filters.DjangoFilterBackend,)
    filterset_class = QueueFilter

    def list(self, request, *args, **kwargs):
        queryset = list(self.filter_queryset(self.get_queryset()))
        DatatrackerPerson.warm_cache(_collect_queue_person_ids(queryset))
        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)


QueueList = extend_schema_view(
    get=extend_schema(
        parameters=[
            OpenApiParameter(
                name="disposition",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                enum=DispositionName.SLUGS,
                description="Filter queue items by disposition slug.",
            )
        ]
    )
)(QueueList)


class PublicQueueList(QueueList):
    """Queue view for the public queue site"""

    permission_classes = [HasApiKey]
    api_key_endpoint = PUB_QUEUE_API_KEY_ENDPOINT
    serializer_class = PublicQueueItemSerializer
    queryset = QueueList.queryset.prefetch_related(
        Prefetch(
            "actionholder_set",
            queryset=ActionHolder.objects.select_related("datatracker_person").order_by(
                "since_when"
            ),
            to_attr="all_actionholders",
        ),
        Prefetch(
            "approvallogmessage_set",
            queryset=ApprovalLogMessage.objects.order_by("-time"),
        ),
    )

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["active_cluster_numbers"] = set(
            Cluster.objects.with_is_active_annotated()
            .filter(is_active_annotated=True)
            .values_list("number", flat=True)
        )
        return context


PublicQueueList = extend_schema_view(
    get=extend_schema(
        parameters=[
            OpenApiParameter(
                name="disposition",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                enum=DispositionName.SLUGS,
                description="Filter queue items by disposition slug.",
            )
        ]
    )
)(PublicQueueList)


class CapabilityViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = Capability.objects.all()
    serializer_class = CapabilitySerializer


class ClusterFilter(django_filters.FilterSet):
    is_active = django_filters.BooleanFilter(
        field_name="is_active_annotated",
        help_text="Filter by active status. A cluster is considered active if more "
        "than one of its documents is not in terminal state (published/withdrawn), "
        "or if the one left still has a reference not yet received, directly or "
        "further down the chain.",
    )

    class Meta:
        model = Cluster
        fields = ["is_active"]


class PublicClusterViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [HasApiKey]
    api_key_endpoint = PUB_QUEUE_API_KEY_ENDPOINT
    queryset = (
        Cluster.objects.with_data_annotated()
        .with_is_active_annotated()
        .order_by("number")
    )
    serializer_class = PublicClusterSerializer
    lookup_field = "number"

    def get_queryset(self):
        # List advertises only active clusters; retrieve resolves any cluster by
        # number so a reference from the public queue never 404s.
        qs = super().get_queryset()
        return qs.filter(is_active_annotated=True) if self.action == "list" else qs


class ClusterViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    queryset = Cluster.objects.with_data_annotated().with_is_active_annotated()
    serializer_class = ClusterSerializer
    filterset_class = ClusterFilter
    filter_backends = (filters.DjangoFilterBackend, drf_filters.OrderingFilter)
    ordering_fields = ["number"]
    ordering = ["number"]
    lookup_field = "number"

    @extend_schema(
        operation_id="clusters_add_document",
        responses=ClusterSerializer,
        examples=[
            OpenApiExample(
                "Add Document to Cluster",
                value={"draft_name": "draft-ietf-example-document"},
                request_only=True,
            ),
        ],
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="add-document",
        serializer_class=ClusterAddRemoveDocumentSerializer,
    )
    @with_rpcapi
    def add_document(self, request, number=None, *, rpcapi):
        """Add a document to a cluster"""
        cluster = self.get_object()

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        draft_name = serializer.validated_data["draft_name"]

        # Get the Document by draft name; if not in DB, try to fetch from datatracker
        try:
            doc = Document.objects.get(name=draft_name)
        except Document.DoesNotExist:
            with datatracker_api():
                doc = get_or_create_draft_by_name(draft_name, rpcapi=rpcapi)
            if doc is None:
                raise serializers.ValidationError(
                    {
                        "draft_name": [
                            f"Draft '{draft_name}' does not exist in the datatracker"
                        ]
                    },
                    code="document_not_found",
                ) from None

        # Check if document is already in any cluster
        existing_member = ClusterMember.objects.filter(doc=doc).first()
        if existing_member:
            raise serializers.ValidationError(
                {
                    "draft_name": (
                        f"Document {draft_name} is already in cluster "
                        f"{existing_member.cluster.number}"
                    )
                },
                code="document_already_in_cluster",
            )

        add_doc_to_cluster(cluster, doc)

        cluster.refresh_from_db()

        response_serializer = ClusterSerializer(cluster)
        return Response(response_serializer.data)

    @extend_schema(
        operation_id="clusters_remove_document",
        responses=ClusterSerializer,
        examples=[
            OpenApiExample(
                "Remove Document from Cluster",
                value={"draft_name": "draft-ietf-example-document"},
                request_only=True,
            ),
        ],
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="remove-document",
        serializer_class=ClusterAddRemoveDocumentSerializer,
    )
    def remove_document(self, request, number=None):
        """Remove a document from a cluster"""
        cluster = self.get_object()

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        draft_name = serializer.validated_data["draft_name"]

        try:
            cluster_member = ClusterMember.objects.get(
                cluster=cluster, doc__name=draft_name
            )
        except ClusterMember.DoesNotExist:
            raise serializers.ValidationError(
                {
                    "draft_name": (
                        f"Document '{draft_name}' is not in cluster {cluster.number}"
                    )
                },
                code="document_not_found_in_cluster",
            ) from None

        cluster_member.delete()

        cluster.refresh_from_db()

        response_serializer = ClusterSerializer(cluster)
        return Response(response_serializer.data)

    @extend_schema(
        operation_id="clusters_reorder_documents",
        responses=ClusterSerializer,
        examples=[
            OpenApiExample(
                "Reorder Documents in Cluster",
                value={
                    "draft_names": [
                        "draft-ietf-example-first",
                        "draft-ietf-example-second",
                        "draft-ietf-example-third",
                    ]
                },
                request_only=True,
            ),
        ],
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="order",
        serializer_class=ClusterReorderDocumentsSerializer,
    )
    def set_order(self, request, number=None):
        """Reorder documents in a cluster"""
        cluster = self.get_object()

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        draft_names = serializer.validated_data["draft_names"]

        # Get all active documents currently in the cluster
        cluster_docs = list(
            ClusterMember.objects.filter(
                cluster=cluster,
                doc__rfctobe__disposition__slug__in=DispositionName.ACTIVE_SLUGS,
            ).select_related("doc")
        )

        # Validate that the provided draft names match cluster documents
        cluster_draft_names = {cluster_doc.doc.name for cluster_doc in cluster_docs}
        provided_draft_names = set(draft_names)

        if cluster_draft_names != provided_draft_names:
            raise serializers.ValidationError(
                {
                    "draft_names": (
                        "The provided draft names must exactly match all documents "
                        "in the cluster"
                    ),
                    "cluster_documents": list(cluster_draft_names),
                    "provided_documents": list(provided_draft_names),
                },
                code="mismatched_documents",
            )

        doc_map = {cluster_doc.doc.name: cluster_doc for cluster_doc in cluster_docs}

        # Update cluster_order for each document
        with transaction.atomic():
            # Null out order for inactive members (published/withdrawn) so they don't
            # collide with the sequential order values assigned to active members.
            ClusterMember.objects.filter(cluster=cluster).exclude(
                doc__rfctobe__disposition__slug__in=DispositionName.ACTIVE_SLUGS
            ).update(order=None)

            for idx, draft_name in enumerate(draft_names, start=1):
                doc = doc_map[draft_name]
                if doc.order != idx:
                    doc.order = idx
                    doc.save()

        cluster = (
            Cluster.objects.with_data_annotated()
            .with_is_active_annotated()
            .get(pk=cluster.pk)
        )

        response_serializer = ClusterSerializer(cluster)
        return Response(response_serializer.data)

    @extend_schema(responses=ClusterMemberHistorySerializer(many=True))
    @action(
        detail=True,
        methods=["get"],
        url_path="history",
        pagination_class=DefaultLimitOffsetPagination,
        filter_backends=[],
    )
    def history(self, request, number=None):
        """List the add/remove/reorder history for a cluster's membership"""
        cluster = self.get_object()
        qs = ClusterMember.history.filter(cluster_id=cluster.pk).order_by(
            "-history_date"
        )
        page = self.paginate_queryset(qs)
        if page is not None:
            serializer = ClusterMemberHistorySerializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = ClusterMemberHistorySerializer(qs, many=True)
        return Response(serializer.data)


@extend_schema_with_draft_name(actions=["list"])
class DocumentAssignmentViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    """Assignments for a specific document, including per-assignment history"""

    serializer_class = DocumentAssignmentSerializer

    def get_queryset(self):
        return (
            Assignment.objects.filter(
                rfc_to_be=resolve_rfctobe(self.kwargs["draft_name"])
            )
            .select_related("person__datatracker_person", "role")
            .order_by("-id")
        )


class AssignmentViewSet(viewsets.ModelViewSet):
    queryset = Assignment.objects.all()
    serializer_class = AssignmentSerializer
    filter_backends = (filters.DjangoFilterBackend, drf_filters.OrderingFilter)
    ordering_fields = ["id"]
    ordering = ["-id"]


class NotificationViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    """In-app notifications: broadcasts everyone sees, plus any addressed to the viewer.

    Read state and the unread count are tracked per RpcPerson
    """

    serializer_class = NotificationSerializer
    pagination_class = DefaultLimitOffsetPagination

    def _rpcperson(self):
        # rpcperson() reaches the datatracker by subject id, so skip users without one
        # and memoize it — several methods resolve the person within one request.
        if not hasattr(self, "_rpcperson_cache"):
            user = self.request.user
            self._rpcperson_cache = (
                user.rpcperson()
                if user.is_authenticated and user.datatracker_subject_id
                else None
            )
        return self._rpcperson_cache

    def _seen_at(self, person):
        marker = NotificationReadMarker.objects.filter(person=person).first()
        return marker.seen_at if marker else None

    def get_queryset(self):
        user = self.request.user
        if not user.is_authenticated:
            return Notification.objects.none()
        # Broadcasts are visible to everyone; targeted ones only to their RpcPerson.
        visible = Q(recipient__isnull=True)
        person = self._rpcperson()
        if person is not None:
            visible |= Q(recipient=person)
        return Notification.objects.filter(visible).select_related("rfc_to_be__draft")

    def get_serializer_context(self):
        context = super().get_serializer_context()
        person = self._rpcperson()
        context["seen_at"] = self._seen_at(person) if person is not None else None
        return context

    @extend_schema(
        operation_id="notifications_unread_count",
        responses=inline_serializer(
            "NotificationUnreadCount", fields={"count": serializers.IntegerField()}
        ),
    )
    @action(detail=False, methods=["get"], url_path="unread_count")
    def unread_count(self, request):
        person = self._rpcperson()
        if person is None:
            return Response({"count": 0})
        seen_at = self._seen_at(person)
        notifications = self.get_queryset()
        if seen_at is not None:
            notifications = notifications.filter(created__gt=seen_at)
        return Response({"count": notifications.count()})

    @extend_schema(
        operation_id="notifications_mark_read", request=None, responses={204: None}
    )
    @action(detail=False, methods=["post"], url_path="mark_read")
    def mark_read(self, request):
        person = self._rpcperson()
        if person is not None:
            NotificationReadMarker.objects.update_or_create(
                person=person, defaults={"seen_at": timezone.now()}
            )
        return Response(status=204)


class RfcToBeQueryParamsForm(forms.Form):
    published_within_days = forms.IntegerField(required=False, min_value=0)


def _collect_document_person_ids(items) -> list[int]:
    """Collect all DatatrackerPerson IDs the RfcToBe serializer renders: authors,
    shepherd, IESG contact, stream manager, active action holders, and the publisher.
    """
    ids: set[int] = set()
    for item in items:
        for author in item.authors.all():
            if author.datatracker_person_id is not None:
                ids.add(author.datatracker_person.datatracker_id)
        for person in (item.iesg_contact, item.shepherd, item.stream_manager):
            if person is not None:
                ids.add(person.datatracker_id)
        for holder in getattr(item, "active_actionholders", ()):
            if holder.datatracker_person_id is not None:
                ids.add(holder.datatracker_person.datatracker_id)
        for assignment in getattr(item, "publisher_assignments", ()):
            if assignment.person is not None:
                ids.add(assignment.person.datatracker_person.datatracker_id)
    return list(ids)


def _rfc_numbers_for_relationship(rfctobe: RfcToBe, relationship_id: str) -> list[int]:
    """Collect RFC numbers for all targets of a given relationship from rfctobe."""
    return list(
        rfctobe.rpcrelateddocument_set.filter(relationship_id=relationship_id)
        .filter(target_rfctobe__disposition__slug="published")
        .exclude(target_rfctobe__rfc_number__isnull=True)
        .values_list("target_rfctobe__rfc_number", flat=True)
    )


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter(
                name="disposition",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                enum=DispositionName.SLUGS,
                description="Filter documents by disposition slug.",
            ),
            OpenApiParameter(
                name="published_within_days",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Show only RFCs published within the last N days.",
            ),
        ]
    ),
)
class RfcToBeViewSet(viewsets.ModelViewSet):
    queryset = (
        RfcToBe.objects.all()
        .select_related(
            "draft",
            "iesg_contact",
            "shepherd",
            "stream_manager",
            "disposition",
            "stream",
            "std_level",
            "publication_std_level",
            "boilerplate",
            "submitted_format",
        )
        .with_blocking_reasons()
        .with_initial_rev()
        .with_authors()
        .with_active_assignments()
        .with_active_actionholders()
        .with_activity_assignments()
        .with_cluster()
        .with_final_review_state()
        .prefetch_related("labels", "subseriesmember_set", "additionalemail_set")
        .prefetch_related(
            Prefetch(
                "assignment_set",
                queryset=Assignment.objects.filter(
                    role__slug="publisher"
                ).select_related("person__datatracker_person"),
                to_attr="publisher_assignments",
            )
        )
    )
    serializer_class = RfcToBeSerializer
    lookup_field = "draft__name"
    filter_backends = (
        filters.DjangoFilterBackend,
        drf_filters.OrderingFilter,
    )
    filterset_fields = ["disposition"]
    ordering_fields = ["id", "published_at", "draft__name"]
    ordering = ["-id"]
    pagination_class = DefaultLimitOffsetPagination

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)
        if page is not None:
            DatatrackerPerson.warm_cache(_collect_document_person_ids(page))
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        items = list(queryset)
        DatatrackerPerson.warm_cache(_collect_document_person_ids(items))
        serializer = self.get_serializer(items, many=True)
        return Response(serializer.data)

    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()
        DatatrackerPerson.warm_cache(_collect_document_person_ids([instance]))
        serializer = self.get_serializer(instance)
        return Response(serializer.data)

    def get_object(self):
        lookup_value = self.kwargs.get(self.lookup_field)
        self.kwargs["pk"] = resolve_rfctobe(lookup_value).pk
        self.lookup_field = "pk"
        return super().get_object()

    def get_queryset(self):
        queryset = super().get_queryset()
        form = RfcToBeQueryParamsForm(self.request.query_params)
        if form.is_valid():
            days = form.cleaned_data.get("published_within_days")
            if days is not None:
                days_ago_limit = timezone.now() - datetime.timedelta(days=int(days))
                queryset = queryset.filter(published_at__gte=days_ago_limit)
        else:
            raise serializers.ValidationError(form.errors)
        return queryset

    @extend_schema(responses=HistorySerializer(many=True))
    @action(detail=True, pagination_class=None, filter_backends=[])
    def history(self, request, draft__name=None):
        rfc_to_be = self.get_object()
        records = collect_rfctobe_history(rfc_to_be)
        return Response([HistorySerializer(r).data for r in records])

    @extend_schema(
        operation_id="documents_publish",
        request=PublishRfcSerializer,
        responses={
            200: None,
            400: OpenApiResponse(
                description="Document is not ready to publish",
                response=inline_serializer(
                    "PublishValidationError",
                    fields={
                        "non_field_errors": serializers.CharField(required=False),
                        "disposition": serializers.CharField(required=False),
                        "rfc_number": serializers.CharField(required=False),
                        "repository": serializers.CharField(required=False),
                    },
                ),
            ),
            403: OpenApiResponse(
                description="User is not permitted to publish this RFC",
                response=inline_serializer(
                    "PublishPermissionDenied",
                    fields={"detail": serializers.CharField()},
                ),
            ),
        },
    )
    @action(detail=True, methods=["post"])
    def publish(self, request, draft__name=None):
        serializer = PublishRfcSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        rfctobe = self.get_object()
        if not can_publish(rfctobe, request.user):
            raise PermissionDenied("User is not permitted to publish this RFC")
        validate_ready_to_publish(rfctobe)  # raises ValidationError
        already_pending = begin_publication_attempt(rfctobe)
        if not already_pending:
            publish_rfctobe_task.delay(
                rfctobe_id=rfctobe.pk,
                expected_head=serializer.validated_data["head_sha"],
            )
        return Response()

    @extend_schema(
        operation_id="documents_enqueue",
        request=None,
        responses={
            200: RfcToBeSerializer,
            403: OpenApiResponse(
                response=inline_serializer(
                    "EnqueuePermissionDenied",
                    fields={"detail": serializers.CharField()},
                ),
            ),
        },
    )
    @action(detail=True, methods=["post"], url_path="enqueue")
    def enqueue(self, request, draft__name=None):
        """Move a draft from 'created' to 'in_progress' and mark its enqueuer
        assignment as DONE."""
        rfctobe = self.get_object()
        rpc_person = request.user.rpcperson()
        if rpc_person is None:
            raise PermissionDenied("Only RPC team members can enqueue documents.")
        if rfctobe.disposition_id != "created":
            raise serializers.ValidationError(
                f"Cannot enqueue: disposition is '{rfctobe.disposition_id}', "
                "expected 'created'."
            )
        rfctobe.disposition_id = DispositionName.IN_PROGRESS
        rfctobe.save()
        enqueuer_role = RpcRole.objects.get(slug="enqueuer")
        Assignment.objects.update_or_create(
            rfc_to_be=rfctobe,
            role=enqueuer_role,
            person=rpc_person,
            defaults={"state": Assignment.State.DONE},
        )
        return Response(RfcToBeSerializer(rfctobe, context={"request": request}).data)

    @extend_schema(
        operation_id="documents_create_repo",
        request=None,
        responses={202: None},
    )
    @action(detail=True, methods=["post"], url_path="create_repo")
    def create_repo(self, request, draft__name=None):
        """Retry creating the document's repository in the background. Only a
        failure is reported, as a notification to the caller."""
        rfctobe = self.get_object()
        if not draft_repo.is_enabled():
            raise serializers.ValidationError("Creating repos is not configured.")
        if rfctobe.repository:
            raise serializers.ValidationError(
                f"{rfctobe.name} already has a repository: {rfctobe.repository}"
            )
        requester = request.user.rpcperson()
        create_draft_repo_task.delay(rfctobe.pk, requester.pk if requester else None)
        return Response(status=status.HTTP_202_ACCEPTED)

    @extend_schema(
        operation_id="documents_pub_status_retrieve",
        request=None,
        responses=PublishRfcStatusSerializer,
    )
    @action(detail=True, methods=["get"], url_path="pub_status")
    def pub_status_retrieve(self, request, draft__name=None):
        StatusTuple = namedtuple("StatusTuple", "status detail")
        rfctobe = self.get_object()
        if rfctobe.disposition_id == "published":
            status = StatusTuple("published", "")
        else:
            try:
                pub_attempt = rfctobe.publicationattempt
            except RfcToBe.publicationattempt.RelatedObjectDoesNotExist:
                status = StatusTuple("none", "")
            else:
                status = pub_attempt
        return Response(PublishRfcStatusSerializer(status).data)

    @extend_schema(
        operation_id="documents_pub_status_clear_failed",
        request=None,
        responses={204: None},
    )
    @action(detail=True, methods=["delete"], url_path="pub_status_reset")
    def pub_status_delete(self, request, draft__name=None):
        rfctobe = self.get_object()
        clear_failed_publication_attempt(rfctobe)
        return Response(status=204)

    @extend_schema(
        methods=["post"],
        operation_id="documents_manual_block",
        request=inline_serializer(
            "ManualBlockRequest",
            fields={"comment": serializers.CharField(required=False, default="")},
        ),
        responses={204: None},
    )
    @extend_schema(
        methods=["delete"],
        operation_id="documents_manual_unblock",
        request=None,
        responses={204: None},
    )
    @action(detail=True, methods=["post", "delete"], url_path="manual_block")
    def manual_block(self, request, draft__name=None):
        rfctobe = self.get_object()
        if request.method == "POST":
            comment = request.data.get("comment", "")
            apply_manual_block(rfctobe, comment=comment)
        else:
            apply_manual_unblock(rfctobe)
        return Response(status=204)

    @extend_schema(
        methods=["post"],
        operation_id="documents_rpc_processing_start",
        request=None,
        responses={204: None},
    )
    @extend_schema(
        methods=["delete"],
        operation_id="documents_rpc_processing_stop",
        request=None,
        responses={204: None},
    )
    @action(detail=True, methods=["post", "delete"], url_path="rpc_processing")
    def rpc_processing(self, request, draft__name=None):
        """Turn RPC processing on (POST) or off (DELETE)."""
        rfctobe = self.get_object()
        if request.method == "POST":
            if not rfctobe.in_final_review:
                raise serializers.ValidationError("Document is not in final review")
            open_slugs = {br.reason_id for br in rfctobe.blocking_reasons}
            if not open_slugs & BlockingReason.FINAL_REVIEW_SLUGS:
                raise serializers.ValidationError(
                    "Document has no pending final approval or action holder"
                )
            RpcProcessingPeriod.objects.get_or_create(rfc_to_be=rfctobe, ended=None)
        else:
            RpcProcessingPeriod.objects.filter(
                rfc_to_be=rfctobe, ended__isnull=True
            ).update(ended=timezone.now())
        return Response(status=204)

    @extend_schema(
        operation_id="documents_sync_metadata",
        request=None,
        responses={200: None},
    )
    @action(detail=True, methods=["post"], url_path="sync_metadata")
    @with_rpcapi
    def sync_metadata(self, request, rpcapi: rpcapi_client.PurpleApi, draft__name=None):
        """Push current RFC metadata to the datatracker via
        rpcapi purple_rfc_partial_update."""
        rfctobe = self.get_object()
        if rfctobe.rfc_number is None:
            raise serializers.ValidationError("No RFC number assigned")
        patched = rpcapi_client.PatchedEditableRfcRequest(
            published=rfctobe.published_at,
            title=rfctobe.title,
            authors=[
                rpcapi_client.RfcAuthorRequest(
                    titlepage_name=author.titlepage_name,
                    is_editor=author.is_editor,
                    person=(
                        author.datatracker_person.datatracker_id
                        if author.datatracker_person is not None
                        else None
                    ),
                    affiliation=author.affiliation or "",
                    country="",  # purple does not model country
                )
                for author in rfctobe.authors.all()
            ],
            stream=rfctobe.stream.slug,
            abstract=rfctobe.abstract,
            pages=rfctobe.pages,
            std_level=rfctobe.std_level.slug,
            subseries=[
                f"{m.type.slug}{m.number}" for m in rfctobe.subseriesmember_set.all()
            ],
            keywords=[kw.strip() for kw in rfctobe.keywords.split(",")],
            obsoletes=_rfc_numbers_for_relationship(rfctobe, "obs"),
            updates=_rfc_numbers_for_relationship(rfctobe, "updates"),
        )
        try:
            rpcapi.purple_rfc_partial_update(
                rfc_number=str(rfctobe.rfc_number),
                patched_editable_rfc_request=patched,
            )
        except rpcapi_client.exceptions.ApiException as err:
            raise APIException(
                f"Failed to sync metadata with datatracker: {err}"
            ) from err

        mark_rfcindex_as_dirty()
        return Response()

    @extend_schema(
        operation_id="documents_search",
        parameters=[
            OpenApiParameter(
                name="disposition",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                enum=DispositionName.SLUGS,
                description="Optional disposition slug to filter matching documents.",
            ),
            OpenApiParameter(
                name="q",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=True,
                description="Search query for draft name, RFC number, or author name "
                "(e.g., 'draft-ietf-example', '9999', 'rfc9999', or 'John Doe')",
            ),
        ],
        responses=RfcToBeSerializer(many=True),
    )
    @action(detail=False, methods=["get"], url_path="search")
    def search(self, request):
        """Search for documents by draft name, RFC number, or author name"""
        query = request.query_params.get("q", "").strip()
        disposition = request.query_params.get("disposition", "").strip()

        if not query:
            return Response({"error": "Search query 'q' is required"}, status=400)

        if not query.isprintable():
            return Response(
                {"error": "Invalid characters in search query."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if len(query) > 200:
            return Response(
                {"error": "Search query too long (max 200 characters)"}, status=400
            )

        # Check if query looks like an RFC number, cluster number, or subseries number
        rfc_number = None
        cluster_number = None
        subseries_type = None
        subseries_number = None
        if query.isdigit():
            rfc_number = int(query)
        elif query.lower().startswith("rfc") and query[3:].strip().isdigit():
            rfc_number = int(query[3:])
        elif query.lower().startswith("c") and query[1:].isdigit():
            cluster_number = int(query[1:])
        else:
            # hardcoded regex for subseries to avoid additional query overhead getting
            # subseries types dynamically; needs update if new subseries types are added
            subseries_match = re.match(r"^(bcp|std|fyi)\s*(\d+)$", query.lower())
            if subseries_match:
                subseries_type = subseries_match.group(1)
                subseries_number = int(subseries_match.group(2))

        q_filter = Q(draft__name__icontains=query) | Q(
            authors__titlepage_name__icontains=query
        )
        if rfc_number:
            q_filter |= Q(rfc_number=rfc_number)
        if cluster_number:
            q_filter |= Q(draft__clustermember__cluster__number=cluster_number)
        if subseries_type and subseries_number:
            q_filter |= Q(
                subseriesmember__type__slug=subseries_type,
                subseriesmember__number=subseries_number,
            )
        if re.sub(r"[\s_-]", "", query.lower()) in APRIL_FIRST_SEARCH_KEYWORDS:
            q_filter |= Q(is_april_first_rfc=True)

        queryset = RfcToBe.objects.filter(q_filter).distinct().order_by("-id")
        if disposition:
            queryset = queryset.filter(disposition_id=disposition)

        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)


@extend_schema_with_draft_name()
class RpcAuthorViewSet(viewsets.ModelViewSet):
    queryset = RfcAuthor.objects.all()

    def get_queryset(self):
        return (
            super()
            .get_queryset()
            .filter(rfc_to_be=resolve_rfctobe(self.kwargs["draft_name"]))
        )

    def perform_create(self, serializer):
        rfc_to_be = resolve_rfctobe(self.kwargs["draft_name"])
        # Find the current highest order for this document
        max_order = (
            RfcAuthor.objects.filter(rfc_to_be=rfc_to_be)
            .aggregate(max_order=Max("order", default=0))
            .get("max_order")
        )
        # Get the person_id - pop it from validated_data since it's not a real
        # field on the DatatrackerPerson model
        person_id = serializer.validated_data.pop("person_id")
        if person_id:
            with transaction.atomic():
                dt_person, _ = DatatrackerPerson.objects.first_or_create(
                    datatracker_id=person_id,
                )
                author = serializer.save(
                    rfc_to_be=rfc_to_be,
                    datatracker_person=dt_person,
                    order=max_order + 1,
                )
                ensure_final_approval_for_author(author)
        else:
            # If no person_id is provided, save the author without it
            serializer.save(rfc_to_be=rfc_to_be, order=max_order + 1)

    def perform_destroy(self, instance: RfcAuthor):
        with transaction.atomic():
            drop_pending_final_approvals_for_author(instance)
            instance.delete()

    def get_serializer_class(self):
        if self.action == "create":
            return CreateRfcAuthorSerializer
        return RfcAuthorSerializer

    @extend_schema(
        parameters=[
            OpenApiParameter("draft_name", OpenApiTypes.STR, OpenApiParameter.PATH)
        ],
        request=AuthorOrderSerializer,
        responses=inline_serializer(
            name="AuthorOrderStatus",
            fields={"status": serializers.CharField(help_text="Status message")},
        ),
        examples=[
            OpenApiExample(
                "Success",
                value={"status": "OK"},
                response_only=True,
            )
        ],
        operation_id="documents_authors_order",
    )
    @action(detail=False, methods=["post"], url_path="order")
    def set_order(self, request, draft_name=None):
        serializer = AuthorOrderSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        order_list = serializer.validated_data["order"]

        authors = list(RfcAuthor.objects.filter(rfc_to_be=resolve_rfctobe(draft_name)))
        # check that the authors passed in list are identical to the ones currently set
        if len(order_list) != len(authors):
            raise serializers.ValidationError(
                "The number of authors in the order list does not match the number of "
                "authors in the database."
            )
        if set(order_list) != set(author.id for author in authors):
            raise serializers.ValidationError(
                "The author IDs in the order list do not match the author IDs in the "
                "database."
            )
        author_dict = {author.id: author for author in authors}

        with transaction.atomic():
            for idx, author_id in enumerate(order_list, start=1):
                author = author_dict[author_id]
                author.order = idx
                author.save()

        return Response({"status": "OK"})


@extend_schema_with_draft_name()
@extend_schema_view(
    list=extend_schema(
        description="Returns only relations for this draft that are pre-publishing "
        "dependencies",
        responses=RpcRelatedDocumentSerializer(many=True),
    )
)
class RpcDocumentReferencesViewSet(viewsets.ModelViewSet):
    queryset = RpcRelatedDocument.objects.all()
    serializer_class = RpcRelatedDocumentSerializer
    filter_backends = (filters.DjangoFilterBackend,)
    filterset_fields = ["relationship"]

    def get_queryset(self):
        return (
            super()
            .get_queryset()
            .filter(
                source=resolve_rfctobe(self.kwargs["draft_name"]),
                relationship__slug__in=DocRelationshipName.REFERENCE_RELATIONSHIP_SLUGS,
            )
        )

    def perform_destroy(self, instance):
        source = instance.source
        instance.delete()
        # Recompute 2G/3G from the remaining 1G relationships whenever one gets removed
        remaining = RpcRelatedDocument.objects.filter(
            source=source,
            relationship__slug__in=[
                DocRelationshipName.NOT_RECEIVED_RELATIONSHIP_SLUG,
                DocRelationshipName.REFQUEUE_RELATIONSHIP_SLUG,
            ],
        ).first()
        if remaining:
            compute_deep_references_task.delay(remaining.pk)
        else:
            # No 1G refs remain — delete all auto-computed 2G/3G directly, because they
            # can't exist without a 1G ref
            RpcRelatedDocument.objects.filter(
                source=source,
                relationship__slug__in=[
                    DocRelationshipName.NOT_RECEIVED_2G_RELATIONSHIP_SLUG,
                    DocRelationshipName.NOT_RECEIVED_3G_RELATIONSHIP_SLUG,
                ],
            ).delete()


@extend_schema_with_draft_name()
@extend_schema_view(
    list=extend_schema(
        description="Returns only related relationships like obsoletes/updates for "
        "this draft and also reverse relationships where this draft is the target "
        "(e.g. updated_by, obsoleted_by)",
        responses=RpcRelatedDocumentSerializer(many=True),
    )
)
class RpcRelatedDocumentViewSet(viewsets.ModelViewSet):
    queryset = RpcRelatedDocument.objects.all()
    serializer_class = RpcRelatedDocumentSerializer
    filter_backends = (filters.DjangoFilterBackend,)
    filterset_fields = ["relationship"]

    def get_queryset(self):
        return (
            super()
            .get_queryset()
            .filter(source=resolve_rfctobe(self.kwargs["draft_name"]))
            .exclude(
                relationship__slug__in=DocRelationshipName.REFERENCE_RELATIONSHIP_SLUGS
            )
        )

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        results = list(queryset)

        draft_name = self.kwargs["draft_name"]
        rfctobe = resolve_rfctobe(draft_name)
        slug_filter = request.query_params.getlist("relationship")

        class _ReverseRelationship:
            def __init__(self, slug, name):
                self.pk = slug
                self.slug = slug
                self.name = name

        class _ReverseRpcRelatedDocument:
            def __init__(self, id, relationship, source, target_rfctobe):
                self.id = id
                self.relationship = relationship
                self.source = source
                self.target_rfctobe = target_rfctobe
                self.target_document = None

        def append_reverse(rel_slug, fake_slug, fake_name):
            if slug_filter and fake_slug not in slug_filter:
                return

            reverse_qs = RpcRelatedDocument.objects.filter(
                target_rfctobe=rfctobe,
                relationship__slug=rel_slug,
            ).select_related(
                "source", "source__draft", "target_rfctobe", "target_rfctobe__draft"
            )

            for rel in reverse_qs:
                results.append(
                    _ReverseRpcRelatedDocument(
                        id=rel.id,
                        relationship=_ReverseRelationship(fake_slug, fake_name),
                        source=rel.target_rfctobe,
                        target_rfctobe=rel.source,
                    )
                )

        append_reverse("updates", "updated_by", "Updated By")
        append_reverse("obs", "obsoleted_by", "Obsoleted By")

        page = self.paginate_queryset(results)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = self.get_serializer(results, many=True)
        return Response(serializer.data)

    @extend_schema(
        request=CreateRpcRelatedDocumentSerializer,
        responses=RpcRelatedDocumentSerializer,
        examples=[
            OpenApiExample(
                "Create Related Document",
                value={
                    "relationship": "not-received",
                    "target_draft_name": "draft-lorem-ipsum-dolor-sit-amet",
                },
                request_only=True,
            ),
            OpenApiExample(
                "Created Related Document Response",
                value={
                    "id": 1,
                    "relationship": "not-received",
                    "draft_name": "draft-source-document",
                    "target_draft_name": "draft-lorem-ipsum-dolor-sit-amet",
                },
                response_only=True,
            ),
        ],
    )
    @with_rpcapi
    def create(self, request, rpcapi, *args, **kwargs):
        draft_name = self.kwargs["draft_name"]
        source = resolve_rfctobe(draft_name)

        data = request.data.copy()
        data["source"] = source.pk

        # Validate input
        serializer = CreateRpcRelatedDocumentSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        relationship = serializer.validated_data["relationship"]
        relationship = get_object_or_404(DocRelationshipName, slug=relationship.slug)
        target_draft_name = serializer.validated_data.get("target_draft_name")

        # Try to find target as Document first
        if target_draft_name is not None:
            target_document = Document.objects.filter(name=target_draft_name).first()
            if target_document is None:
                with datatracker_api():
                    target_document = get_or_create_draft_by_name(
                        target_draft_name, rpcapi=rpcapi
                    )
                if target_document is None:
                    raise NotFound(
                        f"Draft with name {target_draft_name} does not exist"
                    )

        self.perform_create(serializer)
        headers = self.get_success_headers(serializer.data)
        return Response(
            serializer.data, status=status.HTTP_201_CREATED, headers=headers
        )


class LabelViewSet(viewsets.ModelViewSet):
    queryset = Label.objects.all()
    serializer_class = LabelSerializer


@extend_schema_with_draft_name()
class AdditionalEmailViewSet(viewsets.ModelViewSet):
    queryset = AdditionalEmail.objects.all()
    serializer_class = AdditionalEmailSerializer

    def get_queryset(self):
        draft_name = self.kwargs.get("draft_name")
        if draft_name:
            return super().get_queryset().filter(rfc_to_be=resolve_rfctobe(draft_name))
        return super().get_queryset()

    def perform_create(self, serializer):
        draft_name = self.kwargs.get("draft_name")
        if draft_name:
            serializer.save(rfc_to_be=resolve_rfctobe(draft_name))
        else:
            serializer.save()


class RpcRoleViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = RpcRole.objects.all()
    serializer_class = RpcRoleSerializer


class StatsLabels(views.APIView):
    @extend_schema(
        operation_id="stats_labels",
        responses=inline_serializer(
            name="LabelStats",
            fields={
                "label_stats": inline_serializer(
                    name="LabelStat",
                    fields={
                        "document_id": serializers.IntegerField(),
                        "label_id": serializers.IntegerField(),
                        "seconds": serializers.FloatField(),
                    },
                    many=True,
                )
            },
        ),
    )
    def get(self, request):
        results = []
        for rtb in RfcToBe.objects.all():
            for label in Label.objects.all():
                seconds_with_label = sum(
                    [
                        interval.end - interval.start
                        for interval in rtb.time_intervals_with_label(label)
                    ],
                    start=datetime.timedelta(0),
                ).total_seconds()
                if seconds_with_label > 0:
                    results.append(
                        {
                            "document_id": rtb.pk,
                            "label_id": label.pk,
                            "seconds": seconds_with_label,
                        }
                    )
        return Response({"label_stats": results})


class DocumentAssignmentTimeline(views.APIView):
    """Assignment/blocked timeline for a single document over time.

    Combines post-transition Assignment/Blocked history with pre-transition
    label-derived states (see rpc.stats.timeline).
    """

    @extend_schema(
        operation_id="document_assignment_timeline",
        responses=AssignmentTimelineSerializer,
        parameters=[
            OpenApiParameter("draft_name", OpenApiTypes.STR, OpenApiParameter.PATH),
        ],
    )
    def get(self, request, draft_name):
        rfc_to_be = resolve_rfctobe(draft_name)
        payload = build_document_timeline(rfc_to_be)
        return Response(AssignmentTimelineSerializer(payload).data)


_STATS_PERIODS = ("week", "month", "quarter", "year", "ietf")
_STATS_PERIOD_PARAMS = [
    OpenApiParameter(
        "period",
        OpenApiTypes.STR,
        OpenApiParameter.QUERY,
        enum=_STATS_PERIODS,
        description="Length of each past segment.",
    ),
    OpenApiParameter(
        "count",
        OpenApiTypes.INT,
        OpenApiParameter.QUERY,
        description="How many past segments to report (1-52).",
    ),
]


class _StatsPeriodView(views.APIView):
    """Shared period/count parsing and brief caching for the stats endpoints.

    The rollups scan document history and can be expensive, so results are
    cached per (period, count, current UTC date) — the date keeps the "up to
    now" windows rolling over daily. ``period=ietf`` needs the datatracker; an
    outage surfaces as a retryable 503 rather than a 500.
    """

    PERIODS = _STATS_PERIODS
    MAX_COUNT = 52
    CACHE_TTL = 300  # seconds; read-only and tolerant of staleness

    def _period_count(self, request):
        period = request.query_params.get("period", "month")
        if period not in self.PERIODS:
            raise ValidationError(
                {"period": f"Must be one of {', '.join(self.PERIODS)}"}
            )
        try:
            count = int(request.query_params.get("count", 6))
        except (TypeError, ValueError):
            raise ValidationError({"count": "Must be an integer"}) from None
        return period, max(1, min(count, self.MAX_COUNT))

    def _cached_rollup(self, prefix, period, count, rollup):
        cache_key = f"{prefix}:{period}:{count}:{timezone.now().date().isoformat()}"
        data = cache.get(cache_key)
        if data is None:
            data = rollup(period, count)  # may raise DatatrackerFetchFailure
            cache.set(cache_key, data, self.CACHE_TTL)
        return data

    @staticmethod
    def _datatracker_503():
        return Response(
            {"detail": "Could not reach the datatracker for IETF meetings."},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )


class StatsQueue(_StatsPeriodView):
    """Queue-wide time-in-assignment summary, split blocked vs not-blocked,
    grouped into selectable past periods."""

    @extend_schema(
        operation_id="stats_queue",
        responses=QueueStatsSerializer,
        parameters=_STATS_PERIOD_PARAMS,
    )
    def get(self, request):
        period, count = self._period_count(request)
        try:
            periods = self._cached_rollup("stats_queue", period, count, queue_rollup)
        except DatatrackerFetchFailure:
            return self._datatracker_503()
        return Response(QueueStatsSerializer({"periods": periods}).data)


class StatsQueueCounts(_StatsPeriodView):
    """Queue-wide document/page counts, grouped into selectable past periods."""

    @extend_schema(
        operation_id="stats_queue_counts",
        responses=QueueCountStatsSerializer,
        parameters=_STATS_PERIOD_PARAMS,
    )
    def get(self, request):
        period, count = self._period_count(request)
        try:
            periods = self._cached_rollup(
                "stats_queue_counts", period, count, queue_counts_rollup
            )
        except DatatrackerFetchFailure:
            return self._datatracker_503()
        return Response(QueueCountStatsSerializer({"periods": periods}).data)


class StatsQueuePublished(_StatsPeriodView):
    """RFCs published by stream and status, grouped into selectable periods."""

    @extend_schema(
        operation_id="stats_queue_published",
        responses=QueuePublishedStatsSerializer,
        parameters=_STATS_PERIOD_PARAMS,
    )
    def get(self, request):
        period, count = self._period_count(request)
        try:
            data = self._cached_rollup(
                "stats_queue_published", period, count, queue_published_rollup
            )
        except DatatrackerFetchFailure:
            return self._datatracker_503()
        return Response(QueuePublishedStatsSerializer(data).data)


class UnusableRfcNumberViewSet(viewsets.ModelViewSet):
    queryset = UnusableRfcNumber.objects.all()
    serializer_class = UnusableRfcNumberSerializer
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def partial_update(self, request, *args, **kwargs):
        """Allow PATCH operations only for the comment field"""
        allowed_fields = {"comment"}
        provided_fields = set(request.data.keys())

        if not provided_fields.issubset(allowed_fields):
            return Response(
                {"detail": "Only 'comment' field can be updated."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return super().partial_update(request, *args, **kwargs)

    def perform_create(self, serializer):
        super().perform_create(serializer)
        mark_rfcindex_as_dirty()

    def perform_update(self, serializer):
        super().perform_update(serializer)
        mark_rfcindex_as_dirty()


@extend_schema(
    parameters=[
        OpenApiParameter(
            name="refs",
            type=OpenApiTypes.BOOL,
            location=OpenApiParameter.QUERY,
            description="Return only reference relationships",
        )
    ]
)
class DocRelationshipNameViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = DocRelationshipName.objects.all()
    serializer_class = NameSerializer

    def get_queryset(self):
        qs = super().get_queryset()
        if self.request.query_params.get("refs") == "true":
            return qs.filter(slug__in=DocRelationshipName.REFERENCE_RELATIONSHIP_SLUGS)
        return qs


class SourceFormatNameViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = SourceFormatName.objects.all()
    serializer_class = NameSerializer


class StdLevelNameViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = StdLevelName.objects.all()
    serializer_class = NameSerializer


class StreamNameViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = StreamName.objects.all()
    serializer_class = NameSerializer


class TlpBoilerplateChoiceNameViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = TlpBoilerplateChoiceName.objects.all()
    serializer_class = NameSerializer


@extend_schema_with_draft_name(
    actions=["list", "create", "update", "partial_update", "destroy"]
)
class DocumentCommentViewSet(
    AutoPermissionViewSetMixin,
    mixins.ListModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    """ViewSet for comments on an RfcToBe or datatracker Document"""

    queryset = RpcDocumentComment.objects.all()
    serializer_class = DocumentCommentSerializer
    pagination_class = DefaultLimitOffsetPagination

    def get_queryset(self):
        """Get queryset consisting of all comments for a given draft-name

        Includes comments both on the RfcToBe and on the draft it came from.
        """
        draft_name = self.kwargs["draft_name"]
        rfctobe = resolve_rfctobe(draft_name)
        q = Q(rfc_to_be=rfctobe)
        if rfctobe.draft is not None:
            q |= Q(document__name=rfctobe.draft.name)
        return super().get_queryset().filter(q).order_by("-time")

    @with_rpcapi
    def perform_create(self, serializer, rpcapi):
        """Create a new instance

        The serializer instances has already been set up with validated input data in
        the POST request. This performs additional checks and fills in implicit data
        that are not part of the request body.
        """
        user = self.request.user
        if not user.is_authenticated:
            raise NotAuthenticated
        dt_person = user.datatracker_person()
        if dt_person is None:
            raise PermissionDenied

        # Get ready to save...
        save_kwargs = {"by": dt_person}

        # First, see if we have an RfcToBe for the draft
        draft_name = self.kwargs["draft_name"]
        try:
            rfc_to_be = resolve_rfctobe(draft_name)
            save_kwargs["rfc_to_be"] = rfc_to_be
        except NotFound:
            # No RfcToBe exists - see if datatracker knows about the draft
            with datatracker_api():
                draft = get_or_create_draft_by_name(draft_name, rpcapi=rpcapi)
            if draft is not None:
                save_kwargs["document"] = draft
            else:
                raise NotFound from None  # neither RfcToBe nor draft existed
        # todo permissions check
        serializer.save(**save_kwargs)


class PaginationPassthroughWrapper:
    """Helper class to make a paginated upstream result work like a queryset for DRF

    Works with a LimitOffsetPagination result the default structure but only cares that
    it contains a .count member with the total number of results available and a
    .results member with the current page of results. The limit and offset that were
    used for the upstream pagination _must_ be the same as the limit and offset used
    for the downstream pagination or this will give nonsense results.

    Exposes the .count as a `.count()` method and passes indexing operations through
    to the .results list, adjusting the indexes to compensate for the offset that was
    already applied.
    """

    def __init__(self, data, total_count, offset):
        self._data = data
        self._total_count = total_count
        self._offset = offset

    def count(self):
        return self._total_count

    def __getitem__(self, item):
        # Pass item lookups through to the results from upstream.
        # Because this was already
        # paginated, remove the offset. LimitOffsetPagination only ever uses
        # queryset[offset:offset+limit],
        # so we don't need to implement esoteric corner cases. Offset and limit
        # are always non-negative.
        if isinstance(item, slice):
            # A slice represents `results[start:stop:step]` - subtract offset from
            # start and stop
            if (item.start is not None and item.start < 0) or (
                item.stop is not None and item.stop < 0
            ):
                raise NotImplementedError("Negative indexing not supported")
            adjusted_item = slice(
                None if item.start is None else item.start - self._offset,
                None if item.stop is None else item.stop - self._offset,
                item.step,
            )
        else:
            # Other than a slice is a single index lookup.  Don't need to support
            # this, but it's easy enough.
            if item < 0:
                raise NotImplementedError("Negative indexing not supported")
            adjusted_item = item - self._offset
        return self._data[adjusted_item]


class SearchDatatrackerPersonsPagination(LimitOffsetPagination):
    default_limit = 10
    max_limit = 100


@dataclass
class DatatrackerPersonModelShim:
    """Stand-in for a DatatrackerPerson using results from the search_person() API"""

    datatracker_id: int
    plain_name: str
    email: str
    picture: str

    @classmethod
    def from_rpcapi_person(cls, obj: rpcapi_client.models.person.Person):
        return cls(
            datatracker_id=obj.id,
            plain_name=obj.plain_name,
            email=obj.email,
            picture=obj.picture,
        )


@extend_schema_view(
    get=extend_schema(
        operation_id="search_datatrackerpersons",
        parameters=[
            OpenApiParameter(
                name="search",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description="Name/email fragment for the search",
            ),
        ],
    ),
)
class SearchDatatrackerPersons(ListAPIView):
    """Datatracker person search API

    Search for a datatracker person by name/email fragment.
    """

    # Warning: this is a tricky view!
    #
    # Rather than querying the database, the `get_queryset()` method makes a datatracker
    # API call to perform the Person search. It uses the same pagination limit/offset on
    # the API call as the downstream request being handled. The paginated results from
    # the API call are packaged in the PaginationPassthroughWrapper. This acts as a shim
    # to let DRF's pagination internals work with the already-paginated results as
    # though they came from a local database lookup.# Note that despite the naming, DRF
    # APIViews and pagination explicitly support using a list rather than a Django
    # queryset. We need the shim because the list we get from the API only contains a
    # single page of results.

    serializer_class = BaseDatatrackerPersonSerializer
    pagination_class = SearchDatatrackerPersonsPagination

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            # Be sure we don't make an API call during schema generation
            return DatatrackerPerson.objects.none()
        offset = self.paginator.get_offset(self.request)
        upstream_results = self.upstream_search(
            search=self.request.GET.get("search", ""),
            limit=self.paginator.get_limit(self.request),
            offset=offset,
        )
        return PaginationPassthroughWrapper(
            data=[
                DatatrackerPersonModelShim.from_rpcapi_person(r)
                for r in upstream_results.results
            ],
            total_count=upstream_results.count,
            offset=offset,
        )

    @with_rpcapi
    def upstream_search(
        self, search, limit, offset, *, rpcapi: rpcapi_client.PurpleApi
    ):
        with datatracker_api():
            return rpcapi.search_person(search=search, limit=limit, offset=offset)


class SubseriesMemberViewSet(viewsets.ModelViewSet):
    """ViewSet to track which RfcToBes have been assigned to which subseries"""

    queryset = SubseriesMember.objects.select_related("type").order_by(
        "type", "number", "id"
    )
    serializer_class = SubseriesMemberSerializer
    filter_backends = (filters.DjangoFilterBackend,)
    filterset_fields = ["number", "type", "rfc_to_be"]

    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def partial_update(self, request, *args, **kwargs):
        allowed_fields = {"type", "number"}
        provided_fields = set(request.data.keys())

        if not provided_fields.issubset(allowed_fields):
            return Response(
                {"detail": "Only 'type' and 'number' fields can be updated."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return super().partial_update(request, *args, **kwargs)


class SubseriesViewSet(
    mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet
):
    """ViewSet for listing subseries and contained RFCs"""

    serializer_class = SubseriesDocSerializer

    lookup_field = "subseries_slug"
    lookup_value_regex = r"[a-z]+\d+"  # Matches patterns like bcp123

    def get_queryset(self):
        return SubseriesMember.objects.select_related(
            "type", "rfc_to_be", "rfc_to_be__draft"
        ).all()

    def retrieve(self, request, subseries_slug=None):
        """Get all RfcToBe items in a specific subseries"""

        # Parse subseries slug (e.g., "bcp123" -> type="bcp", number=123)
        match = re.match(r"^([a-z]+)(\d+)$", subseries_slug.lower())

        if match is None:
            return Response(
                {
                    "error": "Invalid subseries format. Use format like 'bcp123', "
                    "'std123', 'fyi123'"
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        type_slug = match.group(1)
        number = int(match.group(2))
        subseries = SubseriesDoc(type=type_slug, number=number)
        serializer = SubseriesDocSerializer(subseries)

        return Response(serializer.data)

    def list(self, request):
        """List all subseries"""

        # Group subseries by type and number
        subseries_groups = defaultdict(lambda: {"rfcs": []})

        members = self.get_queryset()
        for member in members:
            key = f"{member.type.slug}{member.number}"

            if not subseries_groups[key]["rfcs"]:
                subseries_groups[key]["type"] = member.type.slug
                subseries_groups[key]["number"] = member.number

        result = []
        for _, subseries_data in subseries_groups.items():
            subseries = SubseriesDoc(
                type=subseries_data["type"], number=subseries_data["number"]
            )
            serializer = SubseriesDocSerializer(subseries)
            result.append(serializer.data)

        return Response(sorted(result, key=lambda x: (x["type"], x["number"])))


@extend_schema_with_draft_name()
class FinalApprovalViewSet(viewsets.ModelViewSet):
    queryset = FinalApproval.objects.all()
    serializer_class = FinalApprovalSerializer
    filter_backends = (filters.DjangoFilterBackend,)
    filterset_fields = ["rfc_to_be__rfc_number", "approver__datatracker_id"]

    def get_queryset(self):
        return (
            super()
            .get_queryset()
            .filter(rfc_to_be=resolve_rfctobe(self.kwargs["draft_name"]))
            .with_approver_is_editor()
            .order_by("-requested")
        )

    def perform_create(self, serializer):
        serializer.save(rfc_to_be=resolve_rfctobe(self.kwargs["draft_name"]))

    def get_serializer_class(self):
        if self.action == "create":
            return CreateFinalApprovalSerializer
        return FinalApprovalSerializer


@extend_schema_with_draft_name()
class ActionHolderViewSet(
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.ListModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    """ViewSet for ActionHolder entries related to a draft"""

    queryset = ActionHolder.objects.all()
    serializer_class = ActionHolderSerializer
    filter_backends = (filters.DjangoFilterBackend,)

    def get_queryset(self):
        draft_name = self.kwargs["draft_name"]
        rfctobe = resolve_rfctobe(draft_name)
        q = Q(target_rfctobe=rfctobe)
        if rfctobe.draft is not None:
            q |= Q(target_document__name=rfctobe.draft.name)
        return super().get_queryset().filter(q).order_by("since_when")

    def perform_create(self, serializer):
        serializer.save(target_rfctobe=resolve_rfctobe(self.kwargs["draft_name"]))

    def get_serializer_class(self):
        if self.action == "create":
            return CreateActionHolderSerializer
        return ActionHolderSerializer


@extend_schema_with_draft_name()
class ApprovalLogMessageViewSet(viewsets.ModelViewSet):
    queryset = ApprovalLogMessage.objects.all()
    serializer_class = ApprovalLogMessageSerializer
    filter_backends = (filters.DjangoFilterBackend,)

    def get_queryset(self):
        return (
            super()
            .get_queryset()
            .filter(rfc_to_be=resolve_rfctobe(self.kwargs["draft_name"]))
            .order_by("-time")
        )

    def perform_create(self, serializer):
        serializer.save(rfc_to_be=resolve_rfctobe(self.kwargs["draft_name"]))


class Mail(views.APIView):
    @extend_schema(
        operation_id="mail_send",
        request=MailMessageSerializer,
        responses=MailResponseSerializer,
    )
    def post(self, request, format=None):
        serializer = MailMessageSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        logger.info(
            "Queuing mail: subject '%s', to: '%s'",
            serializer.validated_data["subject"],
            ",".join(serializer.validated_data["to"]),
        )
        message = serializer.save(sender=request.user.datatracker_person())
        send_mail_task.delay(message.pk)
        logger.info(
            "Queued message-id: %s",
            message.message_id,
        )
        return Response(
            MailResponseSerializer(
                {
                    "type": "success",
                    "message": "Message accepted",
                }
            ).data
        )


class EditorialNoteView(views.APIView):
    """Read or replace the editorial notes for an RfcToBe

    A document has at most one note. GET answers with an empty, unsaved note until
    something has been saved, so the client never has to create it explicitly.
    """

    @extend_schema(
        operation_id="documents_editorial_note_retrieve",
        responses=EditorialNoteSerializer,
        parameters=[OpenApiParameter("draft_name", OpenApiTypes.STR, "path")],
    )
    def get(self, request, draft_name: str):
        rfc_to_be = resolve_rfctobe(draft_name)
        note = EditorialNote.objects.filter(rfc_to_be=rfc_to_be).first()
        if note is None:
            note = EditorialNote(rfc_to_be=rfc_to_be)
        return Response(EditorialNoteSerializer(note).data)

    @extend_schema(
        operation_id="documents_editorial_note_update",
        request=EditorialNoteSerializer,
        responses=EditorialNoteSerializer,
        parameters=[OpenApiParameter("draft_name", OpenApiTypes.STR, "path")],
    )
    def put(self, request, draft_name: str):
        rfc_to_be = resolve_rfctobe(draft_name)
        note = EditorialNote.objects.filter(rfc_to_be=rfc_to_be).first()
        if note is None:
            note = EditorialNote(rfc_to_be=rfc_to_be)
        serializer = EditorialNoteSerializer(note, data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save(
            updated_by=request.user.datatracker_person(), updated_at=timezone.now()
        )
        return Response(serializer.data)


class ClusterNoteView(views.APIView):
    """Read or replace the note for a Cluster.

    A cluster has at most one note. GET returns an empty, unsaved note until one
    has been saved. PUT creates the note or replaces it.
    """

    @extend_schema(
        operation_id="clusters_note_retrieve",
        responses=ClusterNoteSerializer,
        parameters=[OpenApiParameter("number", OpenApiTypes.INT, "path")],
    )
    def get(self, request, number: int):
        cluster = get_object_or_404(Cluster, number=number)
        note = ClusterNote.objects.filter(cluster=cluster).first()
        if note is None:
            note = ClusterNote(cluster=cluster)
        return Response(ClusterNoteSerializer(note).data)

    @extend_schema(
        operation_id="clusters_note_update",
        request=ClusterNoteSerializer,
        responses=ClusterNoteSerializer,
        parameters=[OpenApiParameter("number", OpenApiTypes.INT, "path")],
    )
    def put(self, request, number: int):
        cluster = get_object_or_404(Cluster, number=number)
        note = ClusterNote.objects.filter(cluster=cluster).first()
        if note is None:
            note = ClusterNote(cluster=cluster)
        serializer = ClusterNoteSerializer(note, data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save(
            updated_by=request.user.datatracker_person(), updated_at=timezone.now()
        )
        return Response(serializer.data)


class DocumentMail(views.APIView):
    @extend_schema(
        operation_id="document_mail_send",
        request=MailMessageSerializer,
        responses=MailResponseSerializer,
        parameters=[
            OpenApiParameter(
                name="draft_name",
                type=OpenApiTypes.STR,
                location="path",
            ),
        ],
    )
    def post(self, request, draft_name: str, format=None):
        try:
            rfctobe = resolve_rfctobe(draft_name)
            draft = None
        except NotFound:
            rfctobe = None
            draft = Document.objects.filter(name=draft_name).first()
        if rfctobe is None and draft is None:
            raise NotFound()
        serializer = MailMessageSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        message = serializer.save(
            sender=request.user.datatracker_person(),
            rfctobe=rfctobe,
            draft=draft,
        )
        send_mail_task.delay(message.pk)
        logger.info(
            "Queued message-id: %s",
            message.message_id,
        )
        return Response(
            MailResponseSerializer(
                {
                    "type": "success",
                    "message": "Message accepted",
                }
            ).data
        )


def _rfc_list(numbers) -> str:
    """RFC numbers as prose: "RFC 1", "RFCs 1 and 2", "RFCs 1, 2, and 3"."""
    names = [str(n) for n in numbers]
    if len(names) == 1:
        return f"RFC {names[0]}"
    if len(names) == 2:
        return f"RFCs {names[0]} and {names[1]}"
    return f"RFCs {', '.join(names[:-1])}, and {names[-1]}"


class RfcMailTemplatesList(views.APIView):
    @extend_schema(
        responses=MailTemplateSerializer(many=True),
        parameters=[
            OpenApiParameter(
                name="rfctobe_id",
                type=OpenApiTypes.INT,
                location="path",
            ),
        ],
    )
    def get(self, request, rfctobe_id, format=None):
        try:
            rfc_to_be = RfcToBe.objects.get(pk=rfctobe_id)
        except RfcToBe.DoesNotExist:
            raise NotFound("Unknown rfctobe_id") from None

        draft_name = rfc_to_be.name
        draft_name_with_rev = (
            f"{draft_name}-{rfc_to_be.rev}" if rfc_to_be.rev else draft_name
        )
        rfc_number = rfc_to_be.rfc_number or "XXXX"

        # Pick the final review template and subject based on the draft's labels.
        label_slugs = {
            slug.lower() for slug in rfc_to_be.labels.values_list("slug", flat=True)
        }
        has_markdown = "markdown" in label_slugs
        has_github = "github" in label_slugs
        if has_markdown and has_github:
            finalreview_template = "rpc/mail/finalreview-markdown-github.txt"
            finalreview_subject = (
                f"Final Review: RFC-to-be {rfc_number} ({draft_name}) "
                "in markdown/GitHub"
            )
        elif has_github:
            finalreview_template = "rpc/mail/finalreview-github.txt"
            finalreview_subject = (
                f"Final Review: RFC-to-be {rfc_number} ({draft_name}) in XML/GitHub"
            )
        elif has_markdown:
            finalreview_template = "rpc/mail/finalreview-markdown.txt"
            finalreview_subject = (
                f"Final Review: RFC-to-be {rfc_number} ({draft_name}) in markdown"
            )
        else:
            finalreview_template = "rpc/mail/finalreview.txt"
            finalreview_subject = (
                f"Final Review: RFC-to-be {rfc_number} ({draft_name}) in XML"
            )

        message_templates = (
            ("blank", "rpc/mail/blank.txt", "Blank Message"),
            ("enqueuing", "rpc/mail/enqueuing.txt", "Enqueuing Notice"),
            ("intake", "rpc/mail/intake.txt", "Intake Form"),
            ("finalreview", finalreview_template, "Final Review"),
            ("publication", "rpc/mail/publication.txt", "Announce Publication"),
        )

        author_emails = [
            author.datatracker_person.email
            for author in rfc_to_be.authors.select_related("datatracker_person").all()
            if author.datatracker_person is not None
        ]
        additional_emails = list(
            rfc_to_be.additionalemail_set.values_list("email", flat=True)
        )

        interested_parties = {"rfc-editor@rfc-editor.org"}
        publication_cc = {"rfc-editor@rfc-editor.org", "drafts-update-ref@iana.org"}

        if rfc_to_be.shepherd and rfc_to_be.shepherd.email:
            interested_parties.add(rfc_to_be.shepherd.email)

        stream_slug = rfc_to_be.stream_id
        if stream_slug == "iab":
            interested_parties.add("iab@iab.org")
        elif stream_slug == "ise":
            interested_parties.add("rfc-ise@rfc-editor.org")
        elif stream_slug == "editorial":
            interested_parties |= {"rswg-chairs@ietf.org", "rsab@rfc-editor.org"}
            publication_cc.add("rswg@rfc-editor.org")
        elif stream_slug == "ietf":
            if rfc_to_be.area:
                interested_parties.add(f"{rfc_to_be.area}-ads@ietf.org")
            if rfc_to_be.group:
                interested_parties.add(f"{rfc_to_be.group}-chairs@ietf.org")
                if rfc_to_be.iesg_contact and rfc_to_be.iesg_contact.email:
                    interested_parties.add(rfc_to_be.iesg_contact.email)
                if list_email := datatracker_group_list_email(rfc_to_be.group):
                    publication_cc.add(list_email)
            else:
                contacts = {
                    p.email
                    for p in (rfc_to_be.iesg_contact, rfc_to_be.stream_manager)
                    if p is not None and p.email
                }
                interested_parties |= contacts
                publication_cc |= contacts
        elif stream_slug == "irtf":
            for chair in rfc_to_be.wg_chairs:
                if chair.email:
                    interested_parties.add(chair.email)
            interested_parties.add("irsg@irtf.org")
            if rfc_to_be.group:
                if list_email := datatracker_group_list_email(rfc_to_be.group):
                    publication_cc.add(list_email)

        for ad in rfc_to_be.area_directors:
            if ad.email:
                interested_parties.add(ad.email)

        subseries_prefix = "".join(
            f"{m.type.slug.upper()} {m.number}, "
            for m in rfc_to_be.subseriesmember_set.select_related("type").all()
        )

        template_overrides = {
            "blank": {
                "subject": f"{draft_name} update",
                "to": author_emails,
                "cc": interested_parties,
            },
            "enqueuing": {
                "subject": f"{draft_name} has been added to the RFC Editor queue",
                "to": author_emails,
                "cc": list(interested_parties),
            },
            "intake": {
                "subject": f"Document intake questions about {draft_name_with_rev}",
                "to": author_emails,
                "cc": ["auth48archive@rfc-editor.org"] + list(interested_parties),
            },
            "finalreview": {
                "subject": finalreview_subject,
                "to": author_emails,
                "cc": ["auth48archive@rfc-editor.org"] + list(interested_parties),
            },
            "publication": {
                "subject": f"{subseries_prefix}RFC {rfc_number} on {rfc_to_be.title}",
                "to": ["ietf-announce@ietf.org", "rfc-dist@rfc-editor.org"],
                "cc": list(publication_cc),
            },
        }

        # Every template also sends to the document's additional emails.
        for override in template_overrides.values():
            override["to"] = list(dict.fromkeys([*override["to"], *additional_emails]))

        # For the intake form's errata question: the published RFCs this
        # document obsoletes or updates.
        obsoleted_rfcs = sorted(
            rfc_to_be.obsoletes.exclude(rfc_number=None).values_list(
                "rfc_number", flat=True
            )
        )
        updated_rfcs = sorted(
            rfc_to_be.updates.exclude(rfc_number=None).values_list(
                "rfc_number", flat=True
            )
        )
        errata_relation = " and ".join(
            f"{verb} {_rfc_list(numbers)}"
            for verb, numbers in (
                ("obsoletes", obsoleted_rfcs),
                ("updates", updated_rfcs),
            )
            if numbers
        )

        serializer = MailTemplateSerializer(
            [
                {
                    "label": label,
                    "template": {
                        "msgtype": msgtype,
                        **template_overrides[msgtype],
                        "body": render_to_string(
                            template_filename,
                            context={
                                "rfc_to_be": rfc_to_be,
                                "rfc_number": rfc_number,
                                "draft_name": draft_name,
                                "group_name": datatracker_group_name(rfc_to_be.group)
                                if rfc_to_be.group
                                else None,
                                "cluster": rfc_to_be.cluster,
                                "errata_relation": errata_relation,
                                "errata_rfcs": sorted({*obsoleted_rfcs, *updated_rfcs}),
                            },
                        ),
                    },
                }
                for msgtype, template_filename, label in message_templates
            ],
            many=True,
        )
        return Response(serializer.data)


class IanaStatusViewSet(viewsets.ViewSet):
    """List all possible IANA status choices."""

    @extend_schema(responses=IanaStatusSerializer(many=True))
    def list(self, request):
        serializer = IanaStatusSerializer(RfcToBe.IanaStatus.values, many=True)
        return Response(serializer.data)


class SubseriesTypeNameViewSet(viewsets.ReadOnlyModelViewSet):
    """ViewSet for SubseriesTypeName entries (read-only)"""

    queryset = SubseriesTypeName.objects.all()
    serializer_class = SubseriesTypeNameSerializer


@extend_schema_with_draft_name()
class MetadataValidationResultsViewSet(viewsets.ModelViewSet):
    queryset = MetadataValidationResults.objects.all()
    serializer_class = MetadataValidationResultsSerializer
    http_method_names = ["get", "post", "delete"]
    lookup_field = "head_sha"

    def get_object(self):
        if self.kwargs.get(self.lookup_field) == NO_HEAD_SHA_SENTINEL:
            queryset = self.filter_queryset(self.get_queryset())
            obj = get_object_or_404(queryset, head_sha__isnull=True)
            self.check_object_permissions(self.request, obj)
            return obj
        return super().get_object()

    def get_queryset(self):
        return (
            super()
            .get_queryset()
            .filter(rfc_to_be=resolve_rfctobe(self.kwargs["draft_name"]))
        )

    @extend_schema(
        operation_id="metadata_validation_results_create",
        parameters=[
            OpenApiParameter(
                name="draft_name",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.PATH,
                description="Draft name",
            ),
        ],
        request=None,
        responses={
            status.HTTP_201_CREATED: MetadataValidationResultsSerializer,
            status.HTTP_200_OK: MetadataValidationResultsSerializer,
            status.HTTP_404_NOT_FOUND: inline_serializer(
                name="RfcToBeNotFoundResponse",
                fields={"error": serializers.CharField()},
            ),
        },
    )
    def create(self, request, *args, **kwargs):
        """Create a pending metadata validation result and enqueue task"""
        draft_name = kwargs.get("draft_name")
        rfc_to_be = resolve_rfctobe(draft_name)
        if rfc_to_be.repository is None:
            return Response(
                {"error": "RfcToBe has no associated repository."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        mvr, created = MetadataValidationResults.objects.get_or_create(
            rfc_to_be=rfc_to_be,
            defaults={"status": MetadataValidationResults.Status.PENDING},
        )

        if created:
            # Enqueue Celery task
            validate_metadata_task.delay(rfc_to_be.id)

        return Response(
            MetadataValidationResultsSerializer(mvr).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    @extend_schema(
        operation_id="metadata_validation_results_delete",
        parameters=[
            OpenApiParameter(
                name="draft_name",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.PATH,
                description="Draft name",
            ),
            OpenApiParameter(
                name="head_sha",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.PATH,
                description="Head SHA of the git commit the validation was run against",
            ),
        ],
        responses={
            204: None,
            400: inline_serializer(
                name="DeleteMetadataBadRequestResponse",
                fields={"detail": serializers.CharField()},
            ),
            404: inline_serializer(
                name="DeleteMetadataNotFoundResponse",
                fields={"detail": serializers.CharField()},
            ),
        },
    )
    def destroy(self, request, *args, **kwargs):
        """
        Delete metadata validation results for a given RfcToBe, identified by head_sha.
        Pass the sentinel value "no_head_sha" to delete a record whose head_sha is NULL
        (i.e. the validation task failed before a git commit was fetched).
        """
        metadata_result = self.get_object()

        if metadata_result.status == MetadataValidationResults.Status.PENDING:
            return Response(
                {"detail": "Cannot delete pending metadata validation results."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        metadata_result.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        operation_id="metadata_validation_results_sync",
        description="Sync metadata validation results - update DB fields from XML. "
        "Requires head_sha in request body to make sure the right metadata is synced.",
        parameters=[
            OpenApiParameter(
                name="draft_name",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.PATH,
                description="Draft name",
            ),
        ],
        request=inline_serializer(
            name="SyncMetadataRequest",
            fields={
                "head_sha": serializers.CharField(
                    help_text="Git commit SHA identifying the metadata result"
                )
            },
        ),
        responses={
            200: MetadataValidationResultsSerializer,
            404: inline_serializer(
                name="SyncMetadataNotFoundResponse",
                fields={"error": serializers.CharField()},
            ),
            400: inline_serializer(
                name="SyncMetadataBadRequestResponse",
                fields={"error": serializers.CharField()},
            ),
        },
    )
    @action(detail=False, methods=["post"], url_path="sync")
    def sync(self, request, *args, **kwargs):
        """
        Sync metadata validation results - update all fields from payload.
        Requires head_sha in request body to make sure the right metadata is synced.
        """
        draft_name = kwargs.get("draft_name")
        head_sha = request.data.get("head_sha")

        if not head_sha:
            return Response(
                {"error": "Missing required parameter: head_sha"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Find RfcToBe by draft name
        rfc_to_be = resolve_rfctobe(draft_name)

        # Find or create metadata validation result
        metadata_result = MetadataValidationResults.objects.filter(
            rfc_to_be=rfc_to_be,
            head_sha=head_sha,
        ).first()

        if metadata_result is None:
            return Response(
                {"error": "MetadataValidationResults with given head_sha not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        comparator = MetadataComparator(
            xml_metadata=metadata_result.metadata,
            rfc_to_be=rfc_to_be,
        )
        if not comparator.can_fix():
            return Response(
                {"error": "Metadata is not auto-fixable."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            Metadata.update_metadata(rfc_to_be, metadata_result.metadata)
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        metadata_result.refresh_from_db()
        serializer = self.get_serializer(metadata_result)
        return Response(serializer.data, status=status.HTTP_200_OK)
