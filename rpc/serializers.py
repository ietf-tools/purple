# Copyright The IETF Trust 2023-2026, All Rights Reserved

import datetime
import warnings
from collections.abc import Sequence
from dataclasses import dataclass
from email.policy import EmailPolicy
from itertools import pairwise

import rpcapi_client
from django.db import IntegrityError, transaction
from django.db.models import Q, QuerySet
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from rest_framework.fields import empty
from simple_history.models import ModelDelta
from simple_history.utils import update_change_reason

from datatracker.models import DatatrackerPerson, Document
from datatracker.rpcapi import datatracker_api, with_rpcapi
from datatracker.utils import build_datatracker_url
from rpc.lifecycle.activities import pending_activities
from rpc.lifecycle.blocked_assignments import (
    has_open_blocking_reason,
    withdraw_assignments_for_rfc,
)
from rpc.lifecycle.final_approvals import requested_date_for
from rpc.lifecycle.metadata import MetadataComparator
from rpc.lifecycle.repo import normalize_github_repo
from rpc.stats.rollups import PUBLISHED_STATUS_ORDER, PUBLISHED_STREAMS
from rpc.stats.timeline import KIND_CHOICES

from .dt_v1_api_utils import datatracker_group_name
from .models import (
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
    MailMessage,
    MetadataValidationResults,
    Notification,
    RfcAuthor,
    RfcToBe,
    RfcToBeBlockingReason,
    RpcDocumentComment,
    RpcPerson,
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
from .tasks import compute_deep_references_task
from .utils import add_doc_to_cluster, create_cluster


class VersionInfoSerializer(serializers.Serializer):
    """Serialize version information"""

    version = serializers.CharField(read_only=True)
    dump_timestamp = serializers.DateTimeField(required=False, read_only=True)


class QueueCountsSerializer(serializers.Serializer):
    """Counts of items for each queue tab"""

    submissions = serializers.IntegerField(allow_null=True)
    enqueuing = serializers.IntegerField()
    queue = serializers.IntegerField()
    pending_announcement = serializers.IntegerField()
    published = serializers.IntegerField()


class NameSerializer(serializers.Serializer):
    """Serialize any Name subclass"""

    slug = serializers.CharField(max_length=32)
    name = serializers.CharField(max_length=255)
    desc = serializers.CharField(allow_blank=True)
    used = serializers.BooleanField(default=True)


class BaseDatatrackerPersonSerializer(serializers.ModelSerializer):
    """Serialize a minimal DatatrackerPerson

    This is the serializer to use if you may be working with non-persisted
    DatatrackerPerson instances.
    """

    person_id = serializers.IntegerField(source="datatracker_id")
    name = serializers.CharField(source="plain_name", read_only=True)
    email = serializers.EmailField(read_only=True)
    picture = serializers.URLField(read_only=True)
    datatracker_url = serializers.URLField(source="url", read_only=True)

    class Meta:
        model = DatatrackerPerson
        fields = ["person_id", "name", "email", "picture", "datatracker_url"]


class DatatrackerPersonSerializer(BaseDatatrackerPersonSerializer):
    """Serializer a DatatrackerPerson, including all the bells and whistles"""

    class Meta(BaseDatatrackerPersonSerializer.Meta):
        fields = BaseDatatrackerPersonSerializer.Meta.fields + ["rpcperson"]
        read_only_fields = ["rpcperson"]


@dataclass
class HistoryRecord:
    id: int
    date: datetime.datetime
    by: DatatrackerPerson | None
    desc: str
    model: str | None = None
    field: str | None = None

    @classmethod
    def from_simple_history(cls, sh, desc, *, model=None, field=None):
        dt_person = (
            None if sh.history_user is None else sh.history_user.datatracker_person()
        )
        return cls(
            id=sh.history_id,
            date=sh.history_date,
            by=dt_person,
            desc=desc,
            model=model,
            field=field,
        )


class HistoryListSerializer(serializers.ListSerializer):
    @staticmethod
    def _default_model_change_description(delta):
        return (
            f"{change.field.capitalize()} ({change.old} → {change.new}): Changed"
            for change in delta.changes
        )

    def describe_model_delta(self, delta: ModelDelta):
        method_name = "describe_model_delta"
        if hasattr(self.parent, method_name):
            method = getattr(self.parent, method_name)
        elif hasattr(self.child, method_name):
            method = getattr(self.child, method_name)
        else:
            return self._default_model_change_description(delta)
        return method(delta)

    def to_representation(self, data):
        records = []
        model_histories = list(data.all())
        if len(model_histories) > 0:
            for newer, older in pairwise(model_histories):
                delta = newer.diff_against(older)
                if len(delta.changes) > 0:
                    parts = list(self.describe_model_delta(delta))
                elif newer.history_change_reason:
                    parts = [newer.history_change_reason]
                else:
                    parts = []
                if len(parts) > 0:
                    records.append(
                        HistoryRecord.from_simple_history(newer, "; ".join(parts))
                    )
            # Always include first history
            first = model_histories[-1]
            records.append(
                HistoryRecord.from_simple_history(
                    first, first.history_change_reason or "Record created"
                )
            )
        return super().to_representation(records)


class HistorySerializer(serializers.Serializer):
    """Serialize a HistoricalRecord"""

    id = serializers.IntegerField()
    time = serializers.DateTimeField(source="date")
    by = DatatrackerPersonSerializer()
    desc = serializers.CharField()
    model = serializers.CharField(allow_null=True)
    field = serializers.CharField(allow_null=True)

    class Meta:
        list_serializer_class = HistoryListSerializer

    def __init__(self, instance=None, data=empty, **kwargs):
        if not kwargs.get("read_only", True):
            warnings.warn(
                RuntimeWarning(
                    f"{self.__class__} initialized with read_only=False, which is not "
                    "supported. Ignoring."
                ),
                stacklevel=2,
            )
        kwargs["read_only"] = True
        super().__init__(instance, data, **kwargs)


class HistoryLastEditSerializer(serializers.Serializer):
    """Serialize the most recent change in a HistoricalRecord"""

    by = DatatrackerPersonSerializer(
        source="history_user.datatracker_person", read_only=True
    )
    time = serializers.DateTimeField(source="history_date", read_only=True)

    def __init__(self, instance=None, data=empty, **kwargs):
        if not kwargs.get("read_only", True):
            warnings.warn(
                RuntimeWarning(
                    f"{self.__class__} initialized with read_only=False, which is not "
                    "supported. Ignoring."
                ),
                stacklevel=2,
            )
        kwargs["read_only"] = True
        super().__init__(instance, data, **kwargs)


class ActionHolderSerializer(serializers.ModelSerializer):
    """Serialize an ActionHolder with person name"""

    person = BaseDatatrackerPersonSerializer(
        source="datatracker_person", read_only=True
    )
    display_name = serializers.SerializerMethodField()

    def get_display_name(self, obj) -> str:
        if obj.body:
            return obj.body
        return obj.datatracker_person.plain_name or ""

    class Meta:
        model = ActionHolder
        fields = [
            "id",
            "person",
            "display_name",
            "deadline",
            "since_when",
            "completed",
            "comment",
            "body",
        ]
        read_only_fields = ["since_when"]
        extra_kwargs = {
            "completed": {
                "help_text": "The action is considered done when the completed field "
                "is set with a datetime."
            }
        }


class CreateActionHolderSerializer(ActionHolderSerializer):
    """Serializer for creating ActionHolder instances"""

    person_id = serializers.IntegerField(
        write_only=True,
        required=False,
        allow_null=True,
        help_text="Datatracker ID of the person to add as action holder. If omitted, "
        "body must be provided and the system person is used as default.",
    )

    class Meta(ActionHolderSerializer.Meta):
        fields = ActionHolderSerializer.Meta.fields + ["person_id"]

    def validate(self, attrs):
        if not attrs.get("person_id") and not attrs.get("body"):
            raise serializers.ValidationError(
                "Either person_id or body must be provided."
            )
        return attrs

    def create(self, validated_data):
        from django.conf import settings

        person_id = validated_data.pop("person_id", None)
        if person_id is None:
            person_id = settings.SYSTEM_DATATRACKER_PERSON_ID
        dt_person, _ = DatatrackerPerson.objects.first_or_create(
            datatracker_id=person_id
        )
        return ActionHolder.objects.create(
            datatracker_person=dt_person, **validated_data
        )


class AssignmentSerializer(serializers.ModelSerializer):
    """Assignment serializer with PK reference to RfcToBe"""

    class Meta:
        model = Assignment
        fields = [
            "id",
            "rfc_to_be",
            "person",
            "role",
            "state",
            "comment",
            "time_spent",
        ]

    def to_internal_value(self, data):
        # For partial updates, add "state" field to avoid constraint violations
        if getattr(self, "partial", False) and self.instance:
            if "state" not in data:
                data["state"] = self.instance.state

        return super().to_internal_value(data)


class NotificationSerializer(serializers.ModelSerializer):
    """In-app notification, with a per-request unread flag from the read watermark."""

    draft_name = serializers.SerializerMethodField()
    unread = serializers.SerializerMethodField()

    class Meta:
        model = Notification
        fields = [
            "id",
            "event_type",
            "draft_name",
            "message",
            "created",
            "unread",
        ]

    def get_draft_name(self, obj) -> str:
        return obj.rfc_to_be.name if obj.rfc_to_be_id else ""

    def get_unread(self, obj) -> bool:
        seen_at = self.context.get("seen_at")
        return seen_at is None or obj.created > seen_at


class AssignmentHistorySerializer(HistorySerializer):
    """History serializer for Assignment"""


class DocumentAssignmentSerializer(serializers.ModelSerializer):
    """Assignment serializer for document-scoped endpoint,
    with person name and history"""

    person_name = serializers.CharField(
        source="person.datatracker_person.plain_name",
        read_only=True,
        allow_null=True,
    )
    role = serializers.SlugRelatedField(slug_field="slug", read_only=True)
    history = AssignmentHistorySerializer(many=True, read_only=True)

    class Meta:
        model = Assignment
        fields = ["id", "person_name", "role", "state", "comment", "history"]


class TimelineSegmentSerializer(serializers.Serializer):
    """One span of time in a single state (see rpc.stats.timeline)."""

    start = serializers.DateTimeField()
    end = serializers.DateTimeField(allow_null=True)
    kind = serializers.ChoiceField(choices=KIND_CHOICES)
    role = serializers.CharField(allow_null=True, required=False)
    label = serializers.CharField(allow_null=True, required=False)
    person_id = serializers.IntegerField(allow_null=True, required=False)
    person_name = serializers.CharField(allow_null=True, required=False)
    state = serializers.CharField(allow_null=True, required=False)


class TimelineTrackSerializer(serializers.Serializer):
    """All active spans of a single assignment (one Gantt row)."""

    assignment_id = serializers.IntegerField()
    role = serializers.CharField()
    person_id = serializers.IntegerField(allow_null=True)
    person_name = serializers.CharField(allow_null=True)
    is_blocked = serializers.BooleanField()
    segments = TimelineSegmentSerializer(many=True)


class TimelineBandSerializer(serializers.Serializer):
    """An aggregate lane: blocked/working summary or one legacy label."""

    kind = serializers.ChoiceField(choices=KIND_CHOICES)
    label = serializers.CharField(allow_null=True, required=False)
    segments = TimelineSegmentSerializer(many=True)


class AssignmentTimelineSerializer(serializers.Serializer):
    """Per-document assignment timeline payload."""

    transition_date = serializers.DateTimeField()
    tracks = TimelineTrackSerializer(many=True)
    summary = TimelineBandSerializer(many=True)
    blocked_reasons = TimelineBandSerializer(many=True)
    legacy = TimelineBandSerializer(many=True)


class QueueRoleTimeSerializer(serializers.Serializer):
    """Time spent in one assignment role (or legacy state) within a period."""

    role = serializers.CharField()
    is_blocked = serializers.BooleanField()
    seconds = serializers.FloatField()


class QueuePeriodStatSerializer(serializers.Serializer):
    """Per-role assignment-time breakdown and blocked/not-blocked totals for
    one period (bin)."""

    label = serializers.CharField()
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()
    doc_count = serializers.IntegerField()
    total_blocked_seconds = serializers.FloatField()
    total_working_seconds = serializers.FloatField()
    by_role = QueueRoleTimeSerializer(many=True)
    legacy_included = serializers.BooleanField()


class QueueStatsSerializer(serializers.Serializer):
    """Queue time-in-assignment summary across selectable past periods."""

    periods = QueuePeriodStatSerializer(many=True)


class LabelCountSerializer(serializers.Serializer):
    """Number of docs carrying one label in a period."""

    slug = serializers.CharField()
    count = serializers.IntegerField()


class QueueCountStatPeriodSerializer(serializers.Serializer):
    """Document/page counts for one period (bin)."""

    label = serializers.CharField()
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()
    docs_at_start = serializers.IntegerField()
    docs_entered = serializers.IntegerField()
    pages_at_start = serializers.IntegerField()
    pages_entered = serializers.IntegerField()
    rfcs_published = serializers.IntegerField()
    pages_published = serializers.IntegerField()
    pages_to_edit = serializers.IntegerField()
    pages_blocked_end = serializers.IntegerField()
    pages_in_progress_end = serializers.IntegerField()
    docs_blocked_entire = serializers.IntegerField()
    docs_entered_missing_ref = serializers.IntegerField()
    avg_pct_blocked = serializers.FloatField()
    avg_pct_blocked_all = serializers.FloatField()
    avg_weeks_to_final_review = serializers.FloatField(allow_null=True)
    avg_weeks_in_queue = serializers.FloatField(allow_null=True)
    docs_in_queue_end = serializers.IntegerField()
    docs_in_cluster = serializers.IntegerField()
    label_counts = LabelCountSerializer(many=True)
    legacy_included = serializers.BooleanField()


class QueueCountStatsSerializer(serializers.Serializer):
    """Queue document/page counts across selectable past periods."""

    periods = QueueCountStatPeriodSerializer(many=True)


class PersonStatsRoleSerializer(serializers.Serializer):
    """Documents and pages a person completed in one role."""

    key = serializers.CharField()
    name = serializers.CharField()
    documents = serializers.IntegerField()
    pages = serializers.IntegerField()


class PersonStatsLabelSerializer(serializers.Serializer):
    """Number of a person's documents carrying one label."""

    slug = serializers.CharField()
    text = serializers.CharField()
    color = serializers.CharField()
    documents = serializers.IntegerField()


class PersonEditorShareSerializer(serializers.Serializer):
    """A person's editor documents and pages against all published ones."""

    total_documents = serializers.IntegerField()
    total_pages = serializers.IntegerField()
    parts = PersonStatsRoleSerializer(many=True)


class PersonRoleShareSerializer(serializers.Serializer):
    """A person's documents and pages in one role against all in that role."""

    key = serializers.CharField()
    name = serializers.CharField()
    total_documents = serializers.IntegerField()
    total_pages = serializers.IntegerField()
    documents = serializers.IntegerField()
    pages = serializers.IntegerField()


class PersonStatsSerializer(serializers.Serializer):
    """Work statistics for one RPC person within a period."""

    start = serializers.DateField(allow_null=True)
    end = serializers.DateField(allow_null=True)
    roles = PersonStatsRoleSerializer(many=True)
    unique_documents = serializers.IntegerField()
    unique_published = serializers.IntegerField()
    unique_enqueued = serializers.IntegerField()
    labels = PersonStatsLabelSerializer(many=True)
    clustered_documents = serializers.IntegerField()
    editor_share = PersonEditorShareSerializer()
    role_shares = PersonRoleShareSerializer(many=True)


class PersonStatsQuerySerializer(serializers.Serializer):
    """Optional inclusive date range for person statistics."""

    start = serializers.DateField(required=False)
    end = serializers.DateField(required=False)

    def validate(self, attrs):
        start = attrs.get("start")
        end = attrs.get("end")
        if start and end and start > end:
            raise serializers.ValidationError("start must not be after end.")
        return attrs


class PublishedStreamStatusCountSerializer(serializers.Serializer):
    """Count of RFCs published for one (stream, status) cell of a period."""

    stream = serializers.ChoiceField(choices=PUBLISHED_STREAMS)
    status = serializers.ChoiceField(choices=PUBLISHED_STATUS_ORDER)
    count = serializers.IntegerField()


class QueuePublishedStatPeriodSerializer(serializers.Serializer):
    """Published-RFC counts by stream and status for one period (bin)."""

    label = serializers.CharField()
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()
    counts = PublishedStreamStatusCountSerializer(many=True)


class QueuePublishedStatsSerializer(serializers.Serializer):
    """RFCs published by stream and status across selectable past periods.

    ``streams`` and ``statuses`` are the non-empty ones in display order (the
    axes to render); each period's ``counts`` holds only its non-zero cells.
    """

    streams = serializers.ListField(
        child=serializers.ChoiceField(choices=PUBLISHED_STREAMS)
    )
    statuses = serializers.ListField(
        child=serializers.ChoiceField(choices=PUBLISHED_STATUS_ORDER)
    )
    periods = QueuePublishedStatPeriodSerializer(many=True)


class LabelSerializer(serializers.ModelSerializer):
    class Meta:
        model = Label
        fields = [
            "id",
            "slug",
            "text",
            "description",
            "is_exception",
            "is_complexity",
            "color",
            "used",
            "is_public",
        ]
        extra_kwargs = {"text": {"required": True}}

    def get_fields(self):
        fields = super().get_fields()
        # slug (the stable machine key) and text (what the label reads as) are set
        # once at creation and read-only afterward here; the admin interface can still
        # change them since it doesn't go through this serializer.
        if self.instance is not None:
            fields["slug"].read_only = True
            fields["text"].read_only = True
        return fields


class AdditionalEmailSerializer(serializers.ModelSerializer):
    class Meta:
        model = AdditionalEmail
        fields = [
            "id",
            "email",
            "rfc_to_be",
        ]
        read_only_fields = ["rfc_to_be"]


class RfcAuthorSerializer(serializers.ModelSerializer):
    name = serializers.CharField(source="datatracker_person.plain_name", read_only=True)
    email = serializers.EmailField(source="datatracker_person.email", read_only=True)
    picture = serializers.URLField(source="datatracker_person.picture", read_only=True)
    datatracker_url = serializers.URLField(
        source="datatracker_person.url", read_only=True
    )

    class Meta:
        model = RfcAuthor
        fields = [
            "id",
            "name",
            "email",
            "titlepage_name",
            "is_editor",
            "picture",
            "datatracker_url",
            "affiliation",
        ]

    def update(self, instance, validated_data):
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()
        return instance


class CreateRfcAuthorSerializer(RfcAuthorSerializer):
    # person_id is not a field on the model - remove it from validated_data
    # before saving!
    person_id = serializers.IntegerField(
        write_only=True,
        help_text="datatracker ID of a Person",
        required=False,
        allow_null=True,
    )
    affiliation = serializers.CharField(
        write_only=True,
        help_text="Affiliation of the person",
        required=False,
        allow_blank=True,
    )

    class Meta(RfcAuthorSerializer.Meta):
        fields = RfcAuthorSerializer.Meta.fields + ["person_id", "affiliation"]


class AuthorOrderSerializer(serializers.Serializer):
    order = serializers.ListField(
        child=serializers.IntegerField(),
        help_text="List of RfcAuthor IDs in the desired order",
    )


class RpcRoleSerializer(serializers.ModelSerializer):
    class Meta:
        model = RpcRole
        fields = ["slug", "name", "desc"]


class DraftSerializer(serializers.ModelSerializer):
    intended_std_level = serializers.SerializerMethodField()

    class Meta:
        model = Document
        fields = [
            "name",
            "rev",
            "title",
            "pages",
            "intended_std_level",
        ]
        read_only_fields = ["name", "rev", "title", "pages"]

    @extend_schema_field(NameSerializer(allow_null=True))
    def get_intended_std_level(self, obj):
        slug = obj.intended_std_level
        if not slug:
            return None
        # Fall back to a transient name if the slug isn't a known StdLevelName.
        std_level = StdLevelName.objects.filter(slug=slug).first() or StdLevelName(
            slug=slug, name=slug
        )
        return NameSerializer(std_level).data


class SimpleClusterSerializer(serializers.ModelSerializer):
    """Serialize a cluster without its contents"""

    class Meta:
        model = Cluster
        fields = ["number"]


class ClusterAddRemoveDocumentSerializer(serializers.Serializer):
    """Serializer for adding or removing a document in a cluster"""

    draft_name = serializers.CharField(
        help_text="Name of the draft to add/remove in the cluster"
    )


class ClusterReorderDocumentsSerializer(serializers.Serializer):
    """Serializer for reordering documents in a cluster"""

    draft_names = serializers.ListField(
        child=serializers.CharField(),
        help_text="List of draft names in the desired order",
    )


class MinimalRfcToBeSerializer(serializers.ModelSerializer):
    disposition = serializers.CharField(source="disposition_id", read_only=True)

    class Meta:
        model = RfcToBe
        fields = ["name", "rfc_number", "disposition"]


class FinalApprovalSerializer(serializers.Serializer):
    """Serialize final approval information for an RfcToBe"""

    id = serializers.IntegerField(read_only=True)
    rfc_to_be = MinimalRfcToBeSerializer(read_only=True)
    requested = serializers.DateTimeField(read_only=True, allow_null=True)
    approver = BaseDatatrackerPersonSerializer(read_only=True)
    approver_is_editor = serializers.SerializerMethodField()
    approved = serializers.DateTimeField(required=False, allow_null=True)
    overriding_approver = BaseDatatrackerPersonSerializer(
        allow_null=True, read_only=True
    )
    approver_person_id = serializers.IntegerField(write_only=True, required=False)
    overriding_approver_person_id = serializers.IntegerField(
        write_only=True, required=False
    )
    comment = serializers.CharField(allow_blank=True, required=False)

    @extend_schema_field(serializers.BooleanField())
    def get_approver_is_editor(self, obj) -> bool:
        # Annotated by FinalApprovalQuerySet.with_approver_is_editor() on list
        # views; a freshly saved instance is not, so fall back to a query.
        if hasattr(obj, "approver_is_editor"):
            return obj.approver_is_editor
        return RfcAuthor.objects.filter(
            rfc_to_be_id=obj.rfc_to_be_id,
            datatracker_person_id=obj.approver_id,
            is_editor=True,
        ).exists()

    def update(self, instance, validated_data):
        approver_person_id = validated_data.pop("approver_person_id", None)
        approver_dt_person = None
        if approver_person_id:
            approver_dt_person = DatatrackerPerson.objects.get(
                datatracker_id=approver_person_id
            )

        overriding_approver_person_id = validated_data.pop(
            "overriding_approver_person_id", None
        )
        overriding_approver_dt_person = None
        if overriding_approver_person_id:
            overriding_approver_dt_person = DatatrackerPerson.objects.get(
                datatracker_id=overriding_approver_person_id
            )

        instance.approver = approver_dt_person
        instance.overriding_approver = overriding_approver_dt_person
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()
        return instance


class IanaStatusSerializer(NameSerializer):
    """Serialize IANA status with slug and display text"""

    def to_representation(self, instance):
        """Convert the stored slug value to an object with slug and desc"""
        choices_dict = dict(RfcToBe.IanaStatus.choices)
        return {
            "slug": instance,
            "name": instance,
            "desc": choices_dict.get(instance, instance),
        }


class BlockingReasonSerializer(NameSerializer):
    """Serialize BlockingReason model"""

    class Meta:
        model = BlockingReason
        fields = ["slug", "name", "desc"]


class RfcToBeBlockingReasonSerializer(serializers.Serializer):
    """Serialize RfcToBeBlockingReason with reason details"""

    reason = BlockingReasonSerializer(read_only=True)
    since_when = serializers.DateTimeField(read_only=True)
    resolved = serializers.DateTimeField(read_only=True)
    comment = serializers.CharField(read_only=True)


class QueueItemSerializer(serializers.ModelSerializer):
    """RfcToBe serializer suitable for displaying a queue of many"""

    draft_url = serializers.URLField(
        source="draft.datatracker_url",
        allow_null=True,  # might be null for an April 1 RFC
    )
    pages = serializers.IntegerField(read_only=True)
    cluster = SimpleClusterSerializer(read_only=True, allow_null=True)
    labels = LabelSerializer(many=True, read_only=True)
    assignment_set = AssignmentSerializer(
        source="active_assignments", many=True, read_only=True
    )
    actionholder_set = ActionHolderSerializer(
        source="active_actionholders", many=True, read_only=True
    )
    pending_activities = serializers.SerializerMethodField()
    enqueued_at = serializers.SerializerMethodField()
    final_review_started_at = serializers.DateTimeField(read_only=True, allow_null=True)
    final_approval = FinalApprovalSerializer(
        source="finalapproval_set", many=True, read_only=True
    )
    iana_status = IanaStatusSerializer(read_only=True)
    blocking_reasons = RfcToBeBlockingReasonSerializer(many=True, read_only=True)
    is_blocked = serializers.SerializerMethodField()

    class Meta:
        model = RfcToBe
        fields = [
            "id",
            "name",
            "title",
            "draft_url",
            "disposition",
            "external_deadline",
            "internal_goal",
            "labels",
            "cluster",
            "assignment_set",
            "actionholder_set",
            "pending_activities",
            "rfc_number",
            "pages",
            "enqueued_at",
            "final_review_started_at",
            "final_approval",
            "iana_status",
            "blocking_reasons",
            "is_blocked",
        ]

    def get_is_blocked(self, obj: RfcToBe) -> bool:
        return _rfctobe_is_blocked(obj)

    @extend_schema_field(RpcRoleSerializer(many=True))
    def get_pending_activities(self, obj):
        """Serialize the RpcRoles with pending activities for this RfcToBe

        Batches the RpcRole lookup across the whole queue instead of querying
        per item (the serializer instance is shared when many=True).
        """
        roles = getattr(self, "_rpc_roles", None)
        if roles is None:
            roles = self._rpc_roles = list(RpcRole.objects.all())
        pending_slugs = {activity.role_slug for activity in pending_activities(obj)}
        return RpcRoleSerializer(
            [role for role in roles if role.slug in pending_slugs], many=True
        ).data

    @extend_schema_field(serializers.DateField())
    def get_enqueued_at(self, obj):
        """Get the date when the RFC was added to the queue"""
        # Use annotated value if present to avoid per-row history queries
        annotated = getattr(obj, "enqueued_at", None)
        if annotated is not None:
            return annotated
        try:
            create_history = obj.history.filter(history_type="+").earliest(
                "history_date"
            )
            return create_history.history_date
        except obj.history.model.DoesNotExist:
            # Fallback if no history exists
            return None


class ApprovalLogMessageSerializer(serializers.Serializer):
    id = serializers.IntegerField(read_only=True)
    by = DatatrackerPersonSerializer(read_only=True)
    rfc_to_be = MinimalRfcToBeSerializer(read_only=True)
    log_message = serializers.CharField()
    time = serializers.DateTimeField(read_only=True)

    def create(self, validated_data):
        # Set the 'by' field to the current user
        request = self.context.get("request")
        validated_data["by"] = request.user.datatracker_person()

        return ApprovalLogMessage.objects.create(**validated_data)

    def update(self, instance, validated_data):
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()
        return instance


class PublicQueueAuthorSerializer(RfcAuthorSerializer):
    class Meta:
        model = RfcAuthorSerializer.Meta.model
        fields = ["titlepage_name", "is_editor"]


class PublicAssignmentSerializer(AssignmentSerializer):
    """Assignment serializer for the public queue view"""

    role_name = serializers.SlugRelatedField(
        source="role", slug_field="name", read_only=True
    )

    class Meta:
        model = AssignmentSerializer.Meta.model
        fields = [
            "id",
            "rfc_to_be",
            "role",
            "role_name",
            "state",
        ]


class SubseriesMemberSerializer(serializers.ModelSerializer):
    """Serialize a SubseriesMember"""

    display_name = serializers.SerializerMethodField()
    slug = serializers.SerializerMethodField()

    class Meta:
        model = SubseriesMember
        fields = ["id", "rfc_to_be", "type", "number", "display_name", "slug"]

    def get_display_name(self, obj) -> str:
        if not obj:
            return None
        return f"{obj.type.slug.upper()} {obj.number}"

    def get_slug(self, obj) -> str:
        if not obj:
            return None
        return f"{obj.type.slug.lower()}{obj.number}"


@dataclass
class SubseriesDoc:
    """Representation of a single Subseries Doc (e.g. BCP 123) and its containing
    RFCs"""

    type: str
    number: int

    @property
    def documents(self) -> QuerySet[RfcToBe]:
        return RfcToBe.objects.filter(
            subseriesmember__type__slug=self.type,
            subseriesmember__number=self.number,
        ).prefetch_related("subseriesmember_set")

    @property
    def rfc_count(self) -> int:
        return len(self.documents)

    @property
    def slug(self) -> str:
        return f"{self.type.lower()}{self.number}"

    @property
    def display_name(self) -> str:
        return f"{self.type.upper()} {self.number}"


class SubseriesDocSerializer(serializers.Serializer):
    type = serializers.CharField()
    number = serializers.IntegerField()
    documents = MinimalRfcToBeSerializer(many=True)
    rfc_count = serializers.IntegerField(read_only=True)
    slug = serializers.CharField(read_only=True)
    display_name = serializers.CharField(read_only=True)


class RfcToBeSerializer(serializers.ModelSerializer):
    """RfcToBeSerializer suitable for displaying full details of a single instance"""

    draft = DraftSerializer(read_only=True)
    cluster = SimpleClusterSerializer(read_only=True, allow_null=True)
    # Need to explicitly specify labels as a PK because it uses a through model
    labels = serializers.PrimaryKeyRelatedField(many=True, queryset=Label.objects.all())
    authors = RfcAuthorSerializer(many=True)
    assignment_set = serializers.SerializerMethodField()
    actionholder_set = serializers.SerializerMethodField()
    pending_activities = RpcRoleSerializer(many=True, read_only=True)

    subseries = SubseriesMemberSerializer(
        source="subseriesmember_set", many=True, read_only=True
    )
    iana_status = IanaStatusSerializer(read_only=True)

    iana_status_slug = serializers.ChoiceField(
        source="iana_status",
        choices=RfcToBe.IanaStatus.choices,
        write_only=True,
        required=False,
        help_text=("Set the IANA status by providing the slug identifier."),
    )

    iesg_contact = BaseDatatrackerPersonSerializer(read_only=True)
    iesg_contact_id = serializers.IntegerField(
        write_only=True,
        allow_null=True,
        required=False,
        help_text=(
            "Set the IESG contact by providing their datatracker person ID. "
            "The DatatrackerPerson record will be created if it does not exist."
        ),
    )
    shepherd = BaseDatatrackerPersonSerializer(read_only=True)
    shepherd_id = serializers.IntegerField(
        write_only=True,
        allow_null=True,
        required=False,
        help_text=(
            "Set the document shepherd by providing their datatracker person ID. "
            "The DatatrackerPerson record will be created if it does not exist."
        ),
    )
    stream_manager = BaseDatatrackerPersonSerializer(read_only=True)
    stream_manager_id = serializers.IntegerField(
        write_only=True,
        allow_null=True,
        required=False,
        help_text=(
            "Set the stream manager by providing their datatracker person ID. "
            "The DatatrackerPerson record will be created if it does not exist."
        ),
    )
    additional_emails = AdditionalEmailSerializer(
        source="additionalemail_set", many=True, read_only=True
    )
    blocking_reasons = RfcToBeBlockingReasonSerializer(many=True, read_only=True)
    is_blocked = serializers.SerializerMethodField()
    disposition = NameSerializer(read_only=True)
    stream = NameSerializer(read_only=True, help_text="Current stream")
    std_level = NameSerializer(read_only=True, help_text="Current StdLevel")
    publication_std_level = NameSerializer(
        read_only=True, help_text="StdLevel at publication (blank until published)"
    )
    boilerplate = NameSerializer(read_only=True, help_text="TLP IPR boilerplate option")
    submitted_format = NameSerializer(read_only=True)

    disposition_slug = serializers.SlugRelatedField(
        source="disposition",
        slug_field="slug",
        queryset=DispositionName.objects.all(),
        write_only=True,
        required=False,
    )
    stream_slug = serializers.SlugRelatedField(
        source="stream",
        slug_field="slug",
        queryset=StreamName.objects.all(),
        write_only=True,
        required=False,
    )
    std_level_slug = serializers.SlugRelatedField(
        source="std_level",
        slug_field="slug",
        queryset=StdLevelName.objects.all(),
        write_only=True,
        required=False,
    )
    boilerplate_slug = serializers.SlugRelatedField(
        source="boilerplate",
        slug_field="slug",
        queryset=TlpBoilerplateChoiceName.objects.all(),
        write_only=True,
        required=False,
    )
    submitted_format_slug = serializers.SlugRelatedField(
        source="submitted_format",
        slug_field="slug",
        queryset=SourceFormatName.objects.all(),
        write_only=True,
        required=False,
    )
    pub_owner = serializers.SerializerMethodField()
    initial_rev = serializers.SerializerMethodField(
        help_text="Revision of the draft when the document was added to the queue."
    )

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_initial_rev(self, obj: RfcToBe) -> str | None:
        if hasattr(obj, "initial_rev"):
            return obj.initial_rev
        return (
            RfcToBe.objects.with_initial_rev()
            .values_list("initial_rev", flat=True)
            .get(pk=obj.pk)
        )

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_pub_owner(self, obj: RfcToBe) -> str | None:
        assignments = getattr(obj, "publisher_assignments", None)
        if assignments is None:
            assignments = list(
                obj.assignment_set.filter(role__slug="publisher").select_related(
                    "person__datatracker_person"
                )
            )
        if not assignments:
            return None
        person = assignments[0].person
        return person.datatracker_person.plain_name if person else None

    @extend_schema_field(AssignmentSerializer(many=True))
    def get_assignment_set(self, obj: RfcToBe):
        # Prefer the prefetched active set (with_active_assignments) to avoid a query
        # per row in list views; fall back to a query for un-prefetched instances.
        assignments = getattr(obj, "active_assignments", None)
        if assignments is None:
            assignments = obj.assignment_set.active()
        return AssignmentSerializer(assignments, many=True, context=self.context).data

    @extend_schema_field(ActionHolderSerializer(many=True))
    def get_actionholder_set(self, obj: RfcToBe):
        holders = getattr(obj, "active_actionholders", None)
        if holders is None:
            holders = obj.actionholder_set.active()
        return ActionHolderSerializer(holders, many=True, context=self.context).data

    def get_is_blocked(self, obj: RfcToBe) -> bool:
        return _rfctobe_is_blocked(obj)

    class Meta:
        model = RfcToBe
        fields = [
            "id",
            "name",
            "title",
            "abstract",
            "group",
            "draft",
            "disposition",
            "disposition_slug",
            "external_deadline",
            "internal_goal",
            "labels",
            "cluster",
            "submitted_format",
            "submitted_format_slug",
            "pages",
            "keywords",
            "boilerplate",
            "boilerplate_slug",
            "std_level",
            "std_level_slug",
            "publication_std_level",
            "stream",
            "stream_slug",
            "authors",
            "shepherd",
            "shepherd_id",
            "iesg_contact",
            "iesg_contact_id",
            "assignment_set",
            "actionholder_set",
            "pending_activities",
            "rfc_number",
            "published_at",
            "pub_owner",
            "consensus",
            "subseries",
            "iana_status",
            "iana_status_slug",
            "additional_emails",
            "repository",
            "blocking_reasons",
            "is_blocked",
            "stream_manager",
            "stream_manager_id",
            "is_april_first_rfc",
            "rev",
            "initial_rev",
        ]
        read_only_fields = ["id", "draft", "published_at"]

    def validate_repository(self, value):
        try:
            return normalize_github_repo(value)
        except ValueError as err:
            raise serializers.ValidationError(str(err)) from err

    def update(self, instance, validated_data):
        _UNSET = object()

        def _resolve_person_field(field_name, fk_name):
            person_id = validated_data.pop(field_name, _UNSET)
            if person_id is not _UNSET:
                if person_id is None:
                    validated_data[fk_name] = None
                else:
                    person, _ = DatatrackerPerson.objects.get_or_create(
                        datatracker_id=person_id
                    )
                    validated_data[fk_name] = person

        _resolve_person_field("stream_manager_id", "stream_manager")
        _resolve_person_field("shepherd_id", "shepherd")
        _resolve_person_field("iesg_contact_id", "iesg_contact")
        was_withdrawn = instance.disposition_id == DispositionName.WITHDRAWN
        with transaction.atomic():
            instance = super().update(instance, validated_data)
            if (
                instance.disposition_id == DispositionName.WITHDRAWN
                and not was_withdrawn
            ):
                withdraw_assignments_for_rfc(instance)
        return instance


def _person_label(pk) -> str:
    """Resolve a DatatrackerPerson pk to 'Name (#datatracker_id)'."""
    if pk is None:
        return "none"
    try:
        person = DatatrackerPerson.objects.get(pk=int(pk))
        return f"{person.plain_name} (#{person.datatracker_id})"
    except (DatatrackerPerson.DoesNotExist, ValueError, TypeError):
        return f"#{pk}"


_PERSON_FK_FIELDS = {
    "stream_manager",
    "stream_manager_id",
    "iesg_contact",
    "iesg_contact_id",
    "shepherd",
    "shepherd_id",
}


def _process_history_qs(qs, describe_delta=None, *, model=None) -> list[HistoryRecord]:
    """Convert a simple-history queryset to HistoryRecord objects."""
    records = []
    model_histories = list(qs.all())
    if not model_histories:
        return records
    for newer, older in pairwise(model_histories):
        delta = newer.diff_against(older)
        if delta.changes:
            if describe_delta:
                parts = list(describe_delta(delta))
            else:
                parts = [
                    f"{c.field.capitalize()} ({c.old} → {c.new}): Changed"
                    for c in delta.changes
                ]
            field = (
                delta.changes[0].field.removesuffix("_id")
                if len(delta.changes) == 1
                else None
            )
        elif newer.history_change_reason:
            parts = [newer.history_change_reason]
            field = None
        else:
            parts = []
            field = None
        if parts:
            records.append(
                HistoryRecord.from_simple_history(
                    newer, "; ".join(parts), model=model, field=field
                )
            )
    first = model_histories[-1]
    records.append(
        HistoryRecord.from_simple_history(
            first,
            first.history_change_reason or "Record created",
            model=model,
            field=None,
        )
    )
    return records


def _instance_history_records(
    histories: list, prefix: str, *, model=None, field=None
) -> list[HistoryRecord]:
    """Convert per-instance history records (newest-first) to HistoryRecord objects."""
    records = []
    if histories[0].history_type == "-":
        h = histories[0]
        desc = h.history_change_reason or "Removed"
        records.append(
            HistoryRecord.from_simple_history(
                h, f"{prefix}: {desc}", model=model, field=field
            )
        )
        histories = histories[1:]
    if not histories:
        return records
    for newer, older in pairwise(histories):
        delta = newer.diff_against(older)
        if delta.changes:
            parts = [
                f"{c.field.capitalize()} ({c.old} → {c.new}): Changed"
                for c in delta.changes
            ]
            inferred_field = (
                delta.changes[0].field.removesuffix("_id")
                if len(delta.changes) == 1
                else None
            )
        elif newer.history_change_reason:
            parts = [newer.history_change_reason]
            inferred_field = None
        else:
            parts = []
            inferred_field = None
        if parts:
            records.append(
                HistoryRecord.from_simple_history(
                    newer,
                    f"{prefix}: {'; '.join(parts)}",
                    model=model,
                    field=field or inferred_field,
                )
            )
    first = histories[-1]
    desc = first.history_change_reason or "Added"
    records.append(
        HistoryRecord.from_simple_history(
            first, f"{prefix}: {desc}", model=model, field=field
        )
    )
    return records


def _related_history(
    history_qs, make_prefix, *, model=None, field=None
) -> list[HistoryRecord]:
    """Collect HistoryRecord objects from a related model's history queryset.

    Processes each instance's history with _instance_history_records.
    make_prefix(newest_history_record) -> str prefix for descriptions.
    """
    by_pk: dict[int, list] = {}
    for h in history_qs.order_by("id", "-history_date"):
        by_pk.setdefault(h.id, []).append(h)
    records = []
    for _pk, histories in by_pk.items():
        records.extend(
            _instance_history_records(
                histories, make_prefix(histories[0]), model=model, field=field
            )
        )
    return records


def _rfctobe_describe_delta(delta: ModelDelta):
    for change in delta.changes:
        if change.field == "labels":
            old = set(delta.old_record.labels.values_list("label__pk", flat=True))
            new = set(delta.new_record.labels.values_list("label__pk", flat=True))
            added = new - old
            removed = old - new
            ids = added | removed
            display = {lbl.id: str(lbl) for lbl in Label.objects.filter(id__in=ids)}
            # Labels deleted since aren't in the live table; recover their last name.
            for label_id in ids - display.keys():
                snapshot = Label.history.filter(id=label_id).first()
                display[label_id] = (
                    (snapshot.text or snapshot.slug) if snapshot else f"#{label_id}"
                )
            for label_id in added:
                yield f"Label ({display[label_id]}): Added"
            for label_id in removed:
                yield f"Label ({display[label_id]}): Removed"
        elif change.field in _PERSON_FK_FIELDS:
            display_field = change.field.removesuffix("_id")
            old_label = _person_label(change.old)
            new_label = _person_label(change.new)
            yield f"{display_field.capitalize()} ({old_label} → {new_label}): Changed"
        else:
            yield f"{change.field.capitalize()} ({change.old} → {change.new}): Changed"


def collect_rfctobe_history(rfc_to_be: RfcToBe) -> list[HistoryRecord]:
    """Collect and merge all history for an RfcToBe and its related models."""
    records = _process_history_qs(
        rfc_to_be.history, _rfctobe_describe_delta, model="rfctobe"
    )

    def _assignment_prefix(h):
        try:
            role_slug = RpcRole.objects.get(pk=h.role_id).slug
        except (RpcRole.DoesNotExist, AttributeError):
            role_slug = str(h.role_id) if h.role_id else "unknown"
        try:
            person_name = RpcPerson.objects.get(
                pk=h.person_id
            ).datatracker_person.plain_name
        except Exception:
            person_name = None
        person_part = f", {person_name}" if person_name else ""
        return f"Assignment ({role_slug}{person_part})"

    records.extend(
        _related_history(
            Assignment.history.filter(rfc_to_be=rfc_to_be.pk),
            _assignment_prefix,
            model="assignment",
        )
    )

    def _subseries_prefix(h):
        try:
            type_slug = SubseriesTypeName.objects.get(pk=h.type_id).slug.upper()
        except Exception:
            type_slug = str(h.type_id)
        return f"Subseries ({type_slug} {h.number})"

    records.extend(
        _related_history(
            SubseriesMember.history.filter(rfc_to_be=rfc_to_be.pk),
            _subseries_prefix,
            model="subseries",
        )
    )

    def _related_doc_prefix(h):
        try:
            rel_slug = DocRelationshipName.objects.get(pk=h.relationship_id).slug
        except Exception:
            rel_slug = str(h.relationship_id)
        target = None
        if h.target_document_id:
            try:
                target = Document.objects.get(pk=h.target_document_id).name
            except Document.DoesNotExist:
                target = f"doc#{h.target_document_id}"
        elif h.target_rfctobe_id:
            try:
                rt = RfcToBe.objects.get(pk=h.target_rfctobe_id)
                target = rt.name or (
                    f"RFC {rt.rfc_number}" if rt.rfc_number else f"#{rt.pk}"
                )
            except RfcToBe.DoesNotExist:
                target = f"#{h.target_rfctobe_id}"
        return f"Reference ({rel_slug}{', ' + target if target else ''})"

    records.extend(
        _related_history(
            RpcRelatedDocument.history.filter(source=rfc_to_be.pk),
            _related_doc_prefix,
            model="reference",
        )
    )

    if rfc_to_be.draft_id:

        def _cluster_member_prefix(h):
            try:
                return (
                    "Cluster membership (cluster "
                    f"#{Cluster.objects.get(pk=h.cluster_id).number})"
                )
            except Cluster.DoesNotExist:
                return "Cluster membership"

        records.extend(
            _related_history(
                ClusterMember.history.filter(doc=rfc_to_be.draft_id),
                _cluster_member_prefix,
                model="cluster_member",
            )
        )

    def _final_approval_prefix(h):
        if h.approver_id:
            try:
                name = DatatrackerPerson.objects.get(pk=h.approver_id).plain_name
                return f"Final approval ({name})"
            except DatatrackerPerson.DoesNotExist:
                pass
        return "Final approval"

    records.extend(
        _related_history(
            FinalApproval.history.filter(rfc_to_be=rfc_to_be.pk),
            _final_approval_prefix,
            model="final_approval",
        )
    )

    records.extend(
        _related_history(
            RfcAuthor.history.filter(rfc_to_be=rfc_to_be.pk),
            lambda h: f"Author ({h.titlepage_name})",
            model="rfc_author",
            field="titlepage_author",
        )
    )

    def _blocking_reason_prefix(h):
        try:
            slug = BlockingReason.objects.get(pk=h.reason_id).slug
            return f"Blocking reason ({slug})"
        except BlockingReason.DoesNotExist:
            return "Blocking reason"

    records.extend(
        _related_history(
            RfcToBeBlockingReason.history.filter(rfc_to_be=rfc_to_be.pk),
            _blocking_reason_prefix,
            model="blocking_reason",
        )
    )

    def _action_holder_prefix(h):
        try:
            name = DatatrackerPerson.objects.get(pk=h.datatracker_person_id).plain_name
        except DatatrackerPerson.DoesNotExist:
            name = f"#{h.datatracker_person_id}"
        return f"Action holder ({name})"

    # An ActionHolder targets the RfcToBe directly, or (before an RfcToBe exists)
    # the underlying draft Document; include both for a complete timeline.
    action_holder_filter = Q(target_rfctobe=rfc_to_be.pk)
    if rfc_to_be.draft_id:
        action_holder_filter |= Q(target_document=rfc_to_be.draft_id)
    records.extend(
        _related_history(
            ActionHolder.history.filter(action_holder_filter),
            _action_holder_prefix,
            model="action_holder",
        )
    )

    return sorted(records, key=lambda r: r.date, reverse=True)


class CreateRfcToBeSerializer(serializers.ModelSerializer):
    """Serializer for RfcToBe fields that need to be specified explicitly on import"""

    # Need to explicitly specify labels as a PK because it uses a through model
    labels = serializers.PrimaryKeyRelatedField(many=True, queryset=Label.objects.all())

    iana_status_slug = serializers.ChoiceField(
        source="iana_status",
        choices=RfcToBe.IanaStatus.choices,
        write_only=True,
        required=False,
        help_text="Set the IANA status by providing the slug identifier. "
        "Defaults to 'not_completed' if not provided.",
    )

    class Meta:
        model = RfcToBe
        fields = [
            "submitted_format",
            "boilerplate",
            "std_level",
            "stream",
            "external_deadline",
            "labels",
            "draft",
            "title",
            "group",
            "abstract",
            "shepherd",
            "iesg_contact",
            "pages",
            "rev",
            "keywords",
            "iana_status_slug",
            "consensus",
        ]

    def create(self, validated_data):
        extra_data = {
            "disposition": DispositionName.objects.get(slug="created"),
            "internal_goal": validated_data["external_deadline"],
        }
        inst = super().create(validated_data | extra_data)
        update_change_reason(inst, "Added to the queue")
        return inst


class NestedAssignmentSerializer(AssignmentSerializer):
    """Assignment serializer with nested RfcToBe details"""

    rfc_to_be = RfcToBeSerializer(read_only=True)
    enqueued_at = serializers.DateTimeField(read_only=True)
    assigned_at = serializers.DateTimeField(read_only=True, allow_null=True)

    class Meta(AssignmentSerializer.Meta):
        fields = AssignmentSerializer.Meta.fields + ["enqueued_at", "assigned_at"]


class CompletedAssignmentDocumentSerializer(serializers.ModelSerializer):
    name = serializers.CharField(read_only=True)
    disposition = serializers.SlugRelatedField(slug_field="slug", read_only=True)
    labels = serializers.PrimaryKeyRelatedField(many=True, read_only=True)

    class Meta:
        model = RfcToBe
        fields = ["id", "name", "rfc_number", "disposition", "published_at", "labels"]


class CompletedAssignmentSerializer(serializers.ModelSerializer):
    """A finished assignment with just enough of its document to list it."""

    rfc_to_be = CompletedAssignmentDocumentSerializer(read_only=True)
    completed_at = serializers.DateTimeField(read_only=True, allow_null=True)

    class Meta:
        model = Assignment
        fields = ["id", "role", "comment", "rfc_to_be", "completed_at"]


def _rfctobe_is_blocked(rfctobe: RfcToBe | None) -> bool:
    """Return True if the given RfcToBe has an unresolved blocking reason."""
    if not rfctobe:
        return False
    open_reasons = getattr(rfctobe, "blocking_reasons", None)
    if open_reasons is not None:
        return len(open_reasons) > 0
    return has_open_blocking_reason(rfctobe)


class RpcRelatedDocumentSerializer(serializers.ModelSerializer):
    """Serializer for related document for an RfcToBe"""

    target_draft_name = serializers.SerializerMethodField()
    draft_name = serializers.SerializerMethodField()
    target_rfc_number = serializers.SerializerMethodField()
    source_rfc_number = serializers.SerializerMethodField()
    target_disposition = serializers.SerializerMethodField()
    target_is_received = serializers.SerializerMethodField()
    target_is_blocked = serializers.SerializerMethodField()
    relationship_name = serializers.SlugRelatedField(
        source="relationship", slug_field="name", read_only=True
    )

    class Meta:
        model = RpcRelatedDocument
        fields = [
            "id",
            "relationship",
            "relationship_name",
            "draft_name",
            "target_draft_name",
            "target_rfc_number",
            "source_rfc_number",
            "target_disposition",
            "target_is_received",
            "target_is_blocked",
        ]

    def get_target_draft_name(self, obj: RpcRelatedDocument) -> str:
        if obj.target_document is not None:
            return obj.target_document.name
        if obj.target_rfctobe is not None and obj.target_rfctobe.draft is not None:
            return obj.target_rfctobe.draft.name
        return None

    @extend_schema_field(serializers.CharField())
    def get_draft_name(self, obj: RpcRelatedDocument) -> str:
        """Get the draft name of the source document"""
        if obj.source.draft is not None:
            return obj.source.draft.name
        return None

    @extend_schema_field(serializers.IntegerField())
    def get_target_rfc_number(self, obj: RpcRelatedDocument) -> int:
        """Get the RFC number of the target document, if available"""
        return obj.target_rfctobe.rfc_number if obj.target_rfctobe else None

    @extend_schema_field(serializers.IntegerField())
    def get_source_rfc_number(self, obj: RpcRelatedDocument) -> int:
        """Get the RFC number of the source document, if available"""
        return obj.source.rfc_number

    @extend_schema_field(serializers.CharField())
    def get_target_disposition(self, obj: RpcRelatedDocument) -> str:
        """Get the disposition of the target document"""
        if obj.target_rfctobe and obj.target_rfctobe.disposition:
            return obj.target_rfctobe.disposition.slug
        return None

    @extend_schema_field(serializers.BooleanField())
    def get_target_is_received(self, obj: RpcRelatedDocument) -> bool:
        """True if the target document has a non-withdrawn RfcToBe."""
        if obj.target_rfctobe is not None:
            return obj.target_rfctobe.disposition_id != "withdrawn"
        if obj.target_document is not None:
            return (
                RfcToBe.objects.filter(draft=obj.target_document)
                .exclude(disposition__slug="withdrawn")
                .exists()
            )
        return False

    @extend_schema_field(serializers.BooleanField())
    def get_target_is_blocked(self, obj: RpcRelatedDocument) -> bool:
        """True if the target document has an unresolved blocking reason."""
        return _rfctobe_is_blocked(obj.target_rfctobe if obj.target_rfctobe else None)


class CreateRpcRelatedDocumentSerializer(RpcRelatedDocumentSerializer):
    """Serializer for creating a related document for an RfcToBe"""

    target_draft_name = serializers.CharField(write_only=True, required=False)
    # For RFCs with no draft, e.g. legacy RFCs
    target_rfc_number = serializers.IntegerField(write_only=True, required=False)
    source = serializers.PrimaryKeyRelatedField(
        queryset=RfcToBe.objects.all(), write_only=True
    )
    # This field is read-only to return the name of the target document;
    # in subsequent "to_representation" it will be renamed to target_draft_name;
    # This hack is required to map the model's fields (doc, rfctobe) to the serializer's
    # fields (target_draft_name)
    target_draft_name_output = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = RpcRelatedDocument
        fields = [
            "id",
            "relationship",
            "source",
            "draft_name",
            "target_draft_name",
            "target_rfc_number",
            "target_draft_name_output",
        ]

    def validate(self, attrs):
        attrs = super().validate(attrs)
        has_draft_name = "target_draft_name" in attrs
        has_rfc_number = "target_rfc_number" in attrs
        if has_draft_name == has_rfc_number:
            raise serializers.ValidationError(
                "Provide exactly one of target_draft_name or target_rfc_number"
            )
        if has_rfc_number:
            rfc_number = attrs.pop("target_rfc_number")
            target_rfctobe = (
                RfcToBe.objects.filter(rfc_number=rfc_number)
                .exclude(disposition_id="withdrawn")
                .first()
            )
            if target_rfctobe is None:
                raise serializers.ValidationError(
                    {"target_rfc_number": [f"RFC {rfc_number} does not exist"]}
                )
            attrs["target_rfctobe"] = target_rfctobe
        return attrs

    @extend_schema_field(serializers.CharField())
    def get_target_draft_name_output(self, obj):
        if obj.target_document is not None:
            return obj.target_document.name
        if obj.target_rfctobe is not None and obj.target_rfctobe.draft is not None:
            return obj.target_rfctobe.draft.name
        return None

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret["target_draft_name"] = ret.pop("target_draft_name_output", None)
        # Remove source from response for consistency, cient works with draft_name
        ret.pop("source", None)

        return ret

    def _get_target_cluster_document(
        self,
        *,
        target_document: Document | None,
        target_rfctobe: RfcToBe | None,
    ) -> Document:
        if target_document is not None:
            return target_document
        if target_rfctobe is not None and target_rfctobe.draft is not None:
            return target_rfctobe.draft

        raise serializers.ValidationError(
            {"target_draft_name": ["Target draft must resolve to a document"]}
        )

    def _get_or_create_source_cluster(self, *, source: RfcToBe) -> Cluster:
        if source.draft is None:
            raise serializers.ValidationError(
                {"source": ["Source document must resolve to a draft"]}
            )

        existing_member = (
            ClusterMember.objects.select_related("cluster")
            .filter(doc=source.draft)
            .first()
        )
        if existing_member is not None:
            return existing_member.cluster

        cluster = create_cluster()
        add_doc_to_cluster(cluster, source.draft)
        return cluster

    def _add_target_document_to_cluster(
        self, *, cluster: Cluster, target_document: Document
    ) -> None:
        existing_member = (
            ClusterMember.objects.select_related("cluster")
            .filter(doc=target_document)
            .first()
        )
        if existing_member is not None:
            if existing_member.cluster_id == cluster.id:
                return
            raise serializers.ValidationError(
                {
                    "target_draft_name": [
                        (
                            f"Document {target_document.name} is already in cluster "
                            f"{existing_member.cluster.number}"
                        )
                    ]
                },
                code="document_already_in_cluster",
            )

        add_doc_to_cluster(cluster, target_document)

    def create(self, validated_data):
        source = validated_data["source"]

        target_rfctobe = validated_data.pop("target_rfctobe", None)
        target_document = None
        if target_rfctobe is None:
            target_draft_name = validated_data.pop("target_draft_name")
            target_rfctobe = (
                RfcToBe.objects.filter(draft__name=target_draft_name)
                .exclude(disposition_id="withdrawn")
                .first()
            )
        if not target_rfctobe:
            target_document = Document.objects.filter(name=target_draft_name).first()
            if not target_document:
                raise serializers.ValidationError(
                    f"No Document or RfcToBe found for draft name '{target_draft_name}'"
                )

        relationship = validated_data["relationship"]
        should_add_to_cluster = (
            relationship.slug == DocRelationshipName.REFQUEUE_RELATIONSHIP_SLUG
        )

        target_cluster_document = None
        if should_add_to_cluster:
            target_cluster_document = self._get_target_cluster_document(
                target_document=target_document,
                target_rfctobe=target_rfctobe,
            )

        try:
            with transaction.atomic():
                data = {
                    "relationship": relationship,
                    "source": source,
                    "target_document": target_document,
                    "target_rfctobe": target_rfctobe,
                }
                related_doc = super().create(data)
                if should_add_to_cluster:
                    target_member = (
                        ClusterMember.objects.select_related("cluster")
                        .filter(doc=target_cluster_document)
                        .first()
                    )
                    if target_member is not None:
                        # Target is already in a cluster; source joins it.
                        if source.draft:
                            add_doc_to_cluster(target_member.cluster, source.draft)
                    else:
                        cluster = self._get_or_create_source_cluster(source=source)
                        self._add_target_document_to_cluster(
                            cluster=cluster,
                            target_document=target_cluster_document,
                        )
        except IntegrityError as err:
            raise serializers.ValidationError(
                f"Failed to create related document due to a database constraint: {err}"
            ) from err

        if relationship.slug in (
            DocRelationshipName.NOT_RECEIVED_RELATIONSHIP_SLUG,
            DocRelationshipName.REFQUEUE_RELATIONSHIP_SLUG,
        ):
            compute_deep_references_task.delay(related_doc.id)

        return related_doc


class CapabilitySerializer(serializers.ModelSerializer):
    class Meta:
        model = Capability
        fields = ["slug", "name", "desc"]


class RpcPersonSerializer(serializers.ModelSerializer):
    """Serialize an RpcPerson

    To avoid datatracker API calls, use the `name_map` parameter to
    pass a dict mapping datatracker Person ID to name (designed for use
    with the `get_persons()` API endpoint).
    """

    name = serializers.SerializerMethodField()
    capabilities = CapabilitySerializer(source="capable_of", many=True, read_only=True)
    roles = RpcRoleSerializer(source="can_hold_role", many=True, read_only=True)
    email = serializers.EmailField(source="datatracker_person.email", read_only=True)
    picture = serializers.URLField(source="datatracker_person.picture", read_only=True)
    datatracker_url = serializers.URLField(
        source="datatracker_person.url", read_only=True
    )

    class Meta:
        model = RpcPerson
        fields = [
            "id",
            "name",
            "hours_per_week",
            "capabilities",
            "roles",
            "is_active",
            "email",
            "picture",
            "datatracker_url",
        ]

    def __init__(self, *args, **kwargs):
        context = kwargs.get("context", {})
        self.name_map: dict[int, str] = context.pop(
            "name_map", {}
        )  # datatracker_id -> name
        super().__init__(*args, **kwargs)

    def get_name(self, rpc_person) -> str:
        cached_name = self.name_map.get(
            rpc_person.datatracker_person.datatracker_id, None
        )
        return cached_name or rpc_person.datatracker_person.plain_name


class CreateRpcPersonSerializer(serializers.ModelSerializer):
    """Create an RpcPerson, linking the datatracker account by its login email."""

    # No model field of its own; the view resolves it to the datatracker_person FK.
    datatracker_email = serializers.EmailField(write_only=True)
    roles = serializers.SlugRelatedField(
        slug_field="slug",
        queryset=RpcRole.objects.all(),
        source="can_hold_role",
        many=True,
        required=False,
    )
    manager = serializers.PrimaryKeyRelatedField(
        queryset=RpcPerson.objects.filter(can_hold_role__slug="manager"),
        required=False,
        allow_null=True,
    )

    class Meta:
        model = RpcPerson
        fields = [
            "id",
            "datatracker_email",
            "hours_per_week",
            "roles",
            "manager",
            "is_active",
        ]

    def create(self, validated_data):
        validated_data.pop("datatracker_email", None)  # consumed by the view
        roles = validated_data.pop("can_hold_role", [])
        rpc_person = RpcPerson.objects.create(**validated_data)
        rpc_person.can_hold_role.set(roles)
        return rpc_person


class FinalApprovalCountsSerializer(serializers.Serializer):
    approved = serializers.IntegerField()
    total = serializers.IntegerField()


class NotReceivedClusterMemberSerializer(serializers.Serializer):
    """ClusterMember shape for documents referenced but not yet received
    into the queue."""

    name = serializers.CharField()
    rfc_number = serializers.SerializerMethodField()
    disposition = serializers.SerializerMethodField()
    references = serializers.SerializerMethodField()
    is_received = serializers.SerializerMethodField()
    is_normref = serializers.SerializerMethodField()
    order = serializers.SerializerMethodField()
    is_blocked = serializers.SerializerMethodField()
    final_approval_counts = serializers.SerializerMethodField()

    def get_rfc_number(self, obj):
        return None

    def get_disposition(self, obj):
        return None

    def get_references(self, obj):
        return None

    def get_is_received(self, obj):
        return False

    def get_is_normref(self, obj):
        return True

    def get_order(self, obj):
        return None

    def get_is_blocked(self, obj):
        return False

    def get_final_approval_counts(self, obj):
        return None


class ClusterMemberListSerializer(serializers.ListSerializer):
    """ListSerializer for ClusterMembers to allow multiple updates

    This is a place-holder for implementations of write operations in the Cluster
    API. If we take the approach of create/update operations entirely setting and
    replacing the set of ClusterMembers, then the methods here are the place to
    implement those.

    If we go in a different direction, we could do away with this and let the
    ClusterMemberSerializer use the default `ListSerializer` class.

    https://www.django-rest-framework.org/api-guide/serializers/#customizing-listserializer-behavior
    """

    def to_representation(self, data):
        # Pre-compute the set of all doc names that appear as a reference target
        target_names: set[str] = set()
        items = data.all() if hasattr(data, "all") else data
        for member in items:
            if (
                hasattr(member.doc, "rfctobe_annotated")
                and member.doc.rfctobe_annotated
            ):
                refs = (
                    getattr(
                        member.doc.rfctobe_annotated[0], "references_annotated", None
                    )
                    or []
                )
            else:
                rfctobe = member.doc.rfctobe_set.exclude(
                    disposition__slug="withdrawn"
                ).first()
                refs = (
                    RpcRelatedDocument.objects.filter(
                        source=rfctobe,
                        relationship__slug__in=[
                            DocRelationshipName.REFQUEUE_RELATIONSHIP_SLUG,
                            DocRelationshipName.NOT_RECEIVED_RELATIONSHIP_SLUG,
                        ],
                    ).select_related("target_document", "target_rfctobe__draft")
                    if rfctobe
                    else []
                )
            _NORMREF_SLUGS = (
                DocRelationshipName.REFQUEUE_RELATIONSHIP_SLUG,
                DocRelationshipName.NOT_RECEIVED_RELATIONSHIP_SLUG,
            )
            for ref in refs:
                if ref.relationship.slug not in _NORMREF_SLUGS:
                    continue
                if ref.target_document:
                    target_names.add(ref.target_document.name)
                elif ref.target_rfctobe and ref.target_rfctobe.draft:
                    target_names.add(ref.target_rfctobe.draft.name)
        self.child.context["cluster_target_names"] = target_names
        return super().to_representation(data)

    def create(self, validated_data):
        raise NotImplementedError

    def update(self, instance: list[ClusterMember], validated_data):
        raise NotImplementedError


class ClusterMemberSerializer(serializers.Serializer):
    name = serializers.CharField(source="doc.name")
    rfc_number = serializers.SerializerMethodField()
    disposition = serializers.SerializerMethodField()
    references = serializers.SerializerMethodField()
    is_received = serializers.SerializerMethodField()
    is_normref = serializers.SerializerMethodField()
    order = serializers.IntegerField()
    is_blocked = serializers.SerializerMethodField()
    final_approval_counts = serializers.SerializerMethodField()

    class Meta:
        model = ClusterMember
        list_serializer_class = ClusterMemberListSerializer

    def get_rfc_number(self, clustermember: ClusterMember) -> int | None:
        if hasattr(clustermember.doc, "rfctobe_annotated"):
            rfctobes = clustermember.doc.rfctobe_annotated
            if rfctobes:
                return rfctobes[0].rfc_number
            return None

        # fallback to original logic
        rfctobe = clustermember.doc.rfctobe_set.exclude(
            disposition__slug="withdrawn"
        ).first()
        return rfctobe.rfc_number if rfctobe else None

    def get_disposition(self, clustermember: ClusterMember) -> str | None:
        if hasattr(clustermember.doc, "rfctobe_annotated"):
            rfctobes = clustermember.doc.rfctobe_annotated
            if rfctobes:
                return rfctobes[0].disposition.slug
            return None

        # fallback to original logic
        rfctobe = clustermember.doc.rfctobe_set.exclude(
            disposition__slug="withdrawn"
        ).first()
        if rfctobe and rfctobe.disposition:
            return rfctobe.disposition.slug
        return None

    def get_is_blocked(self, clustermember: ClusterMember) -> bool:
        return _rfctobe_is_blocked(self._get_rfctobe(clustermember))

    def _get_rfctobe(self, clustermember: ClusterMember):
        if hasattr(clustermember.doc, "rfctobe_annotated"):
            rfctobes = clustermember.doc.rfctobe_annotated
            return rfctobes[0] if rfctobes else None
        return clustermember.doc.rfctobe_set.exclude(
            disposition__slug="withdrawn"
        ).first()

    @extend_schema_field(FinalApprovalCountsSerializer(allow_null=True))
    def get_final_approval_counts(self, clustermember: ClusterMember) -> dict | None:
        rfctobe = self._get_rfctobe(clustermember)
        if rfctobe is None:
            return None
        total = FinalApproval.objects.filter(rfc_to_be=rfctobe).count()
        if total == 0:
            return None
        approved = FinalApproval.objects.filter(
            rfc_to_be=rfctobe, approved__isnull=False
        ).count()
        return FinalApprovalCountsSerializer(
            {"approved": approved, "total": total}
        ).data

    @extend_schema_field(RpcRelatedDocumentSerializer(many=True))
    @with_rpcapi
    def get_references(
        self, clustermember: ClusterMember, rpcapi: rpcapi_client.PurpleApi
    ) -> list[dict] | None:
        """Get related documents for this cluster member"""
        rfctobe = self._get_rfctobe(clustermember)

        if not rfctobe:
            # if the doc is not received, get references on-the-fly from dt
            with datatracker_api():
                api_references = rpcapi.get_draft_references(
                    clustermember.doc.datatracker_id
                )
            if not api_references:
                return None

            references_data = []
            existing_rfc_to_be = dict(
                RfcToBe.objects.filter(
                    draft__datatracker_id__in=[s.id for s in api_references]
                )
                .exclude(disposition__slug="withdrawn")
                .values_list("draft__datatracker_id", "disposition__slug")
            )
            for ref in api_references:
                if not existing_rfc_to_be.get(ref.id):
                    relationship = DocRelationshipName.NOT_RECEIVED_RELATIONSHIP_SLUG
                elif existing_rfc_to_be.get(ref.id) in ("created", "in_progress"):
                    relationship = DocRelationshipName.REFQUEUE_RELATIONSHIP_SLUG
                else:
                    continue
                references_data.append(
                    {
                        "id": None,
                        "relationship": relationship,
                        "draft_name": clustermember.doc.name,
                        "target_draft_name": ref.name,
                    }
                )

            return references_data

        # Check if references are already prefetched
        if hasattr(rfctobe, "references_annotated"):
            related_docs = rfctobe.references_annotated
            if not related_docs:
                return None
            return RpcRelatedDocumentSerializer(related_docs, many=True).data

        related_docs = RpcRelatedDocument.objects.filter(
            source=rfctobe,
            relationship__slug__in=DocRelationshipName.REFERENCE_RELATIONSHIP_SLUGS,
        )

        if not related_docs.exists():
            return None

        return RpcRelatedDocumentSerializer(related_docs, many=True).data

    def get_is_received(self, clustermember: ClusterMember) -> bool | None:
        """Determine if the document has been received based on related documents"""
        if hasattr(clustermember.doc, "rfctobe_annotated"):
            rfctobes = clustermember.doc.rfctobe_annotated
            return bool(rfctobes)

        # fallback to original logic
        return RfcToBe.objects.filter(draft=clustermember.doc).exists()

    def get_is_normref(self, clustermember: ClusterMember) -> bool:
        """True if this document is a normative reference target of any other
        cluster member in same cluster.

        Uses the pre-computed set from ClusterMemberListSerializer.to_representation
        when available, falling back to a direct lookup.
        """
        doc_name = clustermember.doc.name
        target_names = self.context.get("cluster_target_names")
        if target_names is not None:
            return doc_name in target_names
        # fallback
        return (
            RpcRelatedDocument.objects.filter(
                source__draft__clustermember__cluster_id=clustermember.cluster_id,
                relationship__slug__in=[
                    DocRelationshipName.REFQUEUE_RELATIONSHIP_SLUG,
                    DocRelationshipName.NOT_RECEIVED_RELATIONSHIP_SLUG,
                ],
            )
            .filter(
                Q(target_document__name=doc_name)
                | Q(target_rfctobe__draft__name=doc_name)
            )
            .exists()
        )


class ClusterSerializer(serializers.ModelSerializer):
    """Serialize a Cluster instance

    Uses a nested representation for `documents` rather than the ModelSerializer's
    handling of relations so we can work with the through model. Specifically, we
    want to respect the `order_by` setting of the `ClusterMember` class.
    """

    documents = ClusterMemberSerializer(
        source="clustermember_set", many=True, read_only=True
    )
    draft_names = serializers.ListField(
        child=serializers.CharField(),
        write_only=True,
        required=False,
        help_text="List of draft names to add to the cluster",
    )
    is_active = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = Cluster
        fields = ["number", "documents", "draft_names", "is_active"]

    def get_is_active(self, cluster) -> bool:
        """Active while more than one document is unpublished, or while the one
        left still has a reference not yet received, directly or further down the
        chain."""

        # Use annotated value if available
        if hasattr(cluster, "is_active_annotated"):
            return cluster.is_active_annotated

        unpublished = RfcToBe.objects.filter(
            draft__clustermember__cluster=cluster,
            disposition__slug__in=DispositionName.ACTIVE_SLUGS,
        )
        count = unpublished.count()
        if count > 1:
            return True
        return (
            count == 1
            and RpcRelatedDocument.objects.filter(
                source__in=unpublished,
                relationship_id__in=DocRelationshipName.NOT_RECEIVED_RELATIONSHIP_SLUGS,
            ).exists()
        )

    def create(self, validated_data):
        draft_names = validated_data.pop("draft_names", [])
        cluster = Cluster.objects.create(number=validated_data["number"])

        if draft_names:
            with transaction.atomic():
                order = 1
                for draft_name in draft_names:
                    # validate if doc exists
                    if not Document.objects.filter(name=draft_name).exists():
                        raise serializers.ValidationError(
                            {
                                "draft_name": f"Document with name '{draft_name}' "
                                "not found"
                            },
                            code="document_not_found",
                        )
                    doc = Document.objects.get(name=draft_name)
                    ClusterMember.objects.create(cluster=cluster, doc=doc, order=order)
                    order += 1

        return cluster

    def update(self, instance, validated_data):
        if "number" in validated_data:
            raise serializers.ValidationError("Cluster number cannot be updated")

        draft_names = validated_data.pop("draft_names", [])
        if draft_names:
            with transaction.atomic():
                ClusterMember.objects.filter(cluster=instance).delete()
                order = 1
                for draft_name in draft_names:
                    # validate if doc exists
                    if not Document.objects.filter(name=draft_name).exists():
                        raise serializers.ValidationError(
                            {
                                "draft_name": f"Document with name '{draft_name}' "
                                "not found"
                            },
                            code="document_not_found",
                        )
                    doc = Document.objects.get(name=draft_name)
                    if ClusterMember.objects.filter(
                        cluster__number=instance.number, doc=doc
                    ).exists():
                        raise serializers.ValidationError(
                            {
                                "draft_name": f"Document with name '{draft_name}' is "
                                f"already in cluster '{instance.number}'"
                            },
                            code="document_already_in_cluster",
                        )
                    ClusterMember.objects.create(cluster=instance, doc=doc, order=order)
                    order += 1

        instance.refresh_from_db()
        return instance


class PublicClusterMemberListSerializer(ClusterMemberListSerializer):
    """Extends ClusterMemberListSerializer to append not-received referenced docs."""

    def to_representation(self, data):
        items = data.all() if hasattr(data, "all") else data
        existing_names: set[str] = {member.doc.name for member in items}
        not_received_targets: dict[str, Document] = {}
        for member in items:
            if (
                hasattr(member.doc, "rfctobe_annotated")
                and member.doc.rfctobe_annotated
            ):
                refs = (
                    getattr(
                        member.doc.rfctobe_annotated[0], "references_annotated", None
                    )
                    or []
                )
            else:
                rfctobe = member.doc.rfctobe_set.exclude(
                    disposition__slug="withdrawn"
                ).first()
                refs = (
                    RpcRelatedDocument.objects.filter(
                        source=rfctobe,
                        relationship__slug=DocRelationshipName.NOT_RECEIVED_RELATIONSHIP_SLUG,
                    ).select_related("target_document")
                    if rfctobe
                    else []
                )
            for ref in refs:
                if (
                    ref.relationship.slug
                    == DocRelationshipName.NOT_RECEIVED_RELATIONSHIP_SLUG
                    and ref.target_document
                    and ref.target_document.name not in existing_names
                ):
                    not_received_targets[ref.target_document.name] = ref.target_document
        result = list(super().to_representation(data))
        for doc in not_received_targets.values():
            result.append(NotReceivedClusterMemberSerializer(doc).data)
        return result


class PublicClusterMemberSerializer(ClusterMemberSerializer):
    class Meta(ClusterMemberSerializer.Meta):
        list_serializer_class = PublicClusterMemberListSerializer


class PublicClusterSerializer(ClusterSerializer):
    documents = PublicClusterMemberSerializer(
        source="clustermember_set", many=True, read_only=True
    )


class ClusterMemberHistorySerializer(serializers.Serializer):
    """Serialize a HistoricalClusterMember record as a membership change event"""

    time = serializers.DateTimeField(source="history_date", read_only=True)
    by = serializers.SerializerMethodField()
    type = serializers.SerializerMethodField()
    draft_name = serializers.SerializerMethodField()

    @extend_schema_field(BaseDatatrackerPersonSerializer(allow_null=True))
    def get_by(self, obj):
        if obj.history_user is None:
            return None
        dt_person = obj.history_user.datatracker_person()
        if dt_person is None:
            return None
        return BaseDatatrackerPersonSerializer(dt_person).data

    def get_type(self, obj) -> str:
        return {"+": "added", "~": "reordered", "-": "removed"}.get(
            obj.history_type, obj.history_type
        )

    def get_draft_name(self, obj) -> str | None:
        try:
            return Document.objects.get(pk=obj.doc_id).name
        except Document.DoesNotExist:
            return None


@dataclass
class SubmissionAuthor:
    id: int
    plain_name: str

    @classmethod
    def from_rpcapi_draft_author(cls, author):
        return cls(id=author.person, plain_name=author.plain_name)


@dataclass
class Submission:
    id: int
    name: str
    rev: str
    stream: StreamName
    title: str
    pages: int
    source_format: SourceFormatName
    authors: list[SubmissionAuthor]
    shepherd: str
    std_level: StdLevelName | None
    datatracker_url: str
    consensus: bool

    @classmethod
    def from_rpcapi_draft(cls, draft):
        return cls(
            id=draft.id,
            name=draft.name,
            rev=draft.rev,
            stream=StreamName.objects.from_slug(draft.stream),
            title=draft.title,
            pages=draft.pages,
            source_format=SourceFormatName.objects.get(slug=draft.source_format),
            authors=[
                SubmissionAuthor.from_rpcapi_draft_author(a) for a in draft.authors
            ],
            shepherd=draft.shepherd,
            std_level=(
                StdLevelName.objects.from_slug(draft.intended_std_level)
                if draft.intended_std_level
                else None
            ),
            datatracker_url=build_datatracker_url(f"/doc/{draft.name}-{draft.rev}"),
            consensus=draft.consensus,
        )


class SubmissionAuthorSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    plain_name = serializers.CharField()


class SubmissionSerializer(serializers.Serializer):
    """Serialize a submission"""

    id = serializers.IntegerField()
    name = serializers.CharField()
    rev = serializers.CharField()
    stream = NameSerializer()
    title = serializers.CharField()
    pages = serializers.IntegerField()
    source_format = NameSerializer()
    authors = SubmissionAuthorSerializer(many=True)
    shepherd = serializers.EmailField()
    std_level = NameSerializer(required=False)
    datatracker_url = serializers.URLField()
    consensus = serializers.BooleanField()


class SubmissionListItemSerializer(serializers.Serializer):
    """Serialize a submission list item

    Only includes a subset of the SubmissionSerializer fields
    """

    id = serializers.IntegerField()
    name = serializers.CharField()
    stream = serializers.CharField()
    # Datatracker might return no submission date for some docs; keep it nullable
    submitted = serializers.DateTimeField(allow_null=True, required=False)


def check_user_has_role(user, role) -> bool:
    rpc_person = user.rpcperson() if hasattr(user, "rpcperson") else None
    if rpc_person:
        return rpc_person.can_hold_role.filter(slug=role).exists()
    return False


class DocumentCommentSerializer(serializers.ModelSerializer):
    """Serialize a comment on an RfcToBe"""

    by = DatatrackerPersonSerializer(read_only=True)
    last_edit = HistoryLastEditSerializer(read_only=True)

    class Meta:
        model = RpcDocumentComment
        fields = [
            "id",
            "comment",
            "by",
            "time",
            "last_edit",
        ]
        read_only_fields = ["rfc_to_be", "by", "time"]


class EditorialNoteSerializer(serializers.ModelSerializer):
    """Serialize the editorial notes for an RfcToBe

    Also used for a note that has never been saved, so updated_at can be null.
    """

    text = serializers.CharField(allow_blank=True)
    updated_at = serializers.DateTimeField(read_only=True, allow_null=True)
    updated_by = BaseDatatrackerPersonSerializer(read_only=True)

    class Meta:
        model = EditorialNote
        fields = ["text", "updated_at", "updated_by"]


class ClusterNoteSerializer(serializers.ModelSerializer):
    """Serialize the note for a Cluster.

    Also used for a note that has never been saved, so updated_at can be null.
    """

    text = serializers.CharField(allow_blank=True)
    updated_at = serializers.DateTimeField(read_only=True, allow_null=True)
    updated_by = BaseDatatrackerPersonSerializer(read_only=True)

    class Meta:
        model = ClusterNote
        fields = ["text", "updated_at", "updated_by"]


class UnusableRfcNumberSerializer(serializers.ModelSerializer):
    """Serialize an Unusable Rfc Number"""

    created_at = serializers.SerializerMethodField()

    class Meta:
        model = UnusableRfcNumber
        fields = ["number", "comment", "created_at"]

    @extend_schema_field(serializers.DateTimeField())
    def get_created_at(self, obj):
        # Get the creation date from history
        first_history = obj.history.filter(history_type="+").first()
        return first_history.history_date if first_history else None


class CreateFinalApprovalSerializer(FinalApprovalSerializer):
    """Serializer for creating FinalApproval instances"""

    approver_person_id = serializers.IntegerField(write_only=True, required=True)
    overriding_approver_person_id = serializers.IntegerField(
        write_only=True, required=False, allow_null=True
    )

    def create(self, validated_data):
        approver_person_id = validated_data.pop("approver_person_id")
        overriding_approver_person_id = validated_data.pop(
            "overriding_approver_person_id", None
        )

        approver_dt_person, _ = DatatrackerPerson.objects.first_or_create(
            datatracker_id=approver_person_id
        )

        overriding_approver_dt_person = None
        if overriding_approver_person_id:
            overriding_approver_dt_person, _ = (
                DatatrackerPerson.objects.first_or_create(
                    datatracker_id=overriding_approver_person_id
                )
            )

        return FinalApproval.objects.create(
            approver=approver_dt_person,
            overriding_approver=overriding_approver_dt_person,
            requested=requested_date_for(validated_data["rfc_to_be"].pk),
            **validated_data,
        )


class SubseriesTypeNameSerializer(serializers.ModelSerializer):
    class Meta:
        model = SubseriesTypeName
        fields = ["slug", "name", "desc", "used"]


class AddressListField(serializers.CharField):
    """Serializer field for an email to, cc, or bcc entry

    Serializes a list of email addresses into an RFC 5322 address-list.
    """

    def to_representation(self, value):
        """Convert list of addresses into a string for serialization"""
        return ",".join(str(addr) for addr in value)

    def to_internal_value(self, data):
        policy = EmailPolicy(utf8=True)  # allow direct UTF-8 in addresses
        header = policy.header_factory("To", data)
        if len(header.defects) > 0:
            raise ValidationError("; ".join(str(defect) for defect in header.defects))
        return [str(addr) for addr in header.addresses]


class MailMessageSerializer(serializers.ModelSerializer):
    """Mail message serializer"""

    to = AddressListField()
    cc = AddressListField(required=False, allow_blank=True)

    class Meta:
        model = MailMessage
        fields = [
            "msgtype",
            "to",
            "cc",
            "subject",
            "body",
        ]


class MailTemplateSerializer(serializers.Serializer):
    label = serializers.CharField(help_text="human readable text for UI")
    template = MailMessageSerializer()


class MailResponseSerializer(serializers.Serializer):
    type = serializers.ChoiceField(choices=["success", "error"])
    message = serializers.CharField()


@dataclass
class MetadataTableRowValue:
    left_value: str
    right_value: str
    is_match: bool
    can_auto_fix: bool
    is_error: bool
    detail: str


@dataclass
class MetadataTableRow:
    row_name: str
    row_name_list_depth: int
    row_value: MetadataTableRowValue


@dataclass
class MetadataComparisonTable:
    metadata_compare: Sequence[MetadataTableRow]


class MetadataTableRowValueSerializer(serializers.Serializer):
    left_value = serializers.CharField(
        allow_blank=True, help_text="Value for left column"
    )
    right_value = serializers.CharField(
        allow_blank=True, help_text="Value for right column"
    )
    is_match = serializers.BooleanField(help_text="Are the values equivalent?")
    can_auto_fix = serializers.BooleanField(
        help_text="Can the difference be auto-fixed?"
    )
    is_error = serializers.BooleanField(help_text="Is the difference an error?")
    detail = serializers.CharField(
        allow_blank=True,
        help_text="Additional details about the difference",
    )


class MetadataTableRowSerializer(serializers.Serializer):
    row_name = serializers.CharField(
        allow_blank=True,
    )
    row_name_list_depth = serializers.IntegerField()
    row_value = MetadataTableRowValueSerializer()


class MetadataComparisonTableSerializer(serializers.Serializer):
    metadata_compare = MetadataTableRowSerializer(many=True)

    def to_representation(self, instance: dict):
        """Convert input dict to a serializable proxy object representation"""
        obj = MetadataComparisonTable(
            metadata_compare=[],
        )
        for row in instance["metadata_compare"]:
            obj.metadata_compare.append(
                MetadataTableRow(
                    row_name=row["field"],
                    row_name_list_depth=0,
                    row_value=MetadataTableRowValue(
                        left_value=row.get("db_value") or "",
                        right_value=row.get("xml_value") or "",
                        is_match=row["is_match"],
                        can_auto_fix=row.get("can_fix", False),
                        is_error=row.get("is_error", False),
                        detail=row.get("detail", ""),
                    ),
                )
            )
            for item in row.get("items", []):
                obj.metadata_compare.append(
                    MetadataTableRow(
                        row_name="",
                        row_name_list_depth=1,
                        row_value=MetadataTableRowValue(
                            left_value=item.get("db_value") or "",
                            right_value=item.get("xml_value") or "",
                            is_match=item["is_match"],
                            can_auto_fix=item.get("can_fix", False),
                            is_error=item.get("is_error", False),
                            detail=item.get("detail", ""),
                        ),
                    )
                )
        return super().to_representation(obj)


NO_HEAD_SHA_SENTINEL = "no_head_sha"


class MetadataValidationResultsSerializer(serializers.ModelSerializer):
    repository = serializers.CharField(source="rfc_to_be.repository", read_only=True)
    head_sha = serializers.SerializerMethodField()
    can_autofix = serializers.SerializerMethodField()
    is_match = serializers.SerializerMethodField()
    metadata_compare = serializers.SerializerMethodField()
    status = serializers.CharField()
    is_error = serializers.SerializerMethodField()
    detail = serializers.CharField()

    class Meta:
        model = MetadataValidationResults
        fields = [
            "rfc_to_be",
            "repository",
            "head_sha",
            "can_autofix",
            "is_match",
            "metadata_compare",
            "status",
            "detail",
            "is_error",
            "received_at",
        ]

    @extend_schema_field(serializers.CharField())
    def get_head_sha(self, obj):
        return obj.head_sha if obj.head_sha is not None else NO_HEAD_SHA_SENTINEL

    def _get_comparator(self, obj):
        """Get or create a cached MetadataComparator for this object"""
        if not hasattr(self, "_comparator"):
            self._comparator = MetadataComparator(obj.rfc_to_be, obj.metadata)
        return self._comparator

    @extend_schema_field(serializers.BooleanField())
    def get_can_autofix(self, obj):
        """Check if metadata can be auto-fixed"""
        comparator = self._get_comparator(obj)
        return comparator.can_fix()

    @extend_schema_field(serializers.BooleanField())
    def get_is_match(self, obj):
        """Check if all metadata fields match"""
        comparator = self._get_comparator(obj)
        return comparator.is_match()

    @extend_schema_field(MetadataTableRowSerializer(many=True))
    def get_metadata_compare(self, obj):
        """Convert metadata comparison to table format"""
        comparator = self._get_comparator(obj)
        table_data = {
            "metadata_compare": comparator.compare_all(),
        }
        serialized = MetadataComparisonTableSerializer(table_data).data
        return serialized["metadata_compare"]

    @extend_schema_field(serializers.BooleanField())
    def get_is_error(self, obj):
        """Check if there are any metadata errors"""
        if obj.status == MetadataValidationResults.Status.FAILED:
            return True
        comparator = self._get_comparator(obj)
        return comparator.is_error()


class PublishRfcSerializer(serializers.Serializer):
    head_sha = serializers.CharField(
        min_length=40,
        max_length=40,
        help_text="Commit hash of repository HEAD intended for publication",
    )


class PublishRfcStatusSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=["none", "pending", "published", "failed"])
    detail = serializers.CharField(max_length=1000, allow_blank=True)


class PublicQueueItemSerializer(QueueItemSerializer):
    """RfcToBe serializer for the public view of the RFC Editor queue"""

    actionholder_set = ActionHolderSerializer(
        source="all_actionholders", many=True, read_only=True
    )
    authors = PublicQueueAuthorSerializer(many=True)
    enqueued_at = serializers.DateTimeField(
        help_text="Datetime document entered the queue"
    )
    assignment_set = PublicAssignmentSerializer(
        source="active_assignments", many=True, read_only=True
    )
    approval_log_message = ApprovalLogMessageSerializer(
        source="approvallogmessage_set", many=True, read_only=True
    )
    references = serializers.SerializerMethodField()
    group_name = serializers.SerializerMethodField()
    rev = serializers.CharField(read_only=True)
    stream_name = serializers.SlugRelatedField(
        source="stream", slug_field="name", read_only=True
    )
    std_level_name = serializers.SlugRelatedField(
        source="std_level", slug_field="name", read_only=True
    )
    disposition_name = serializers.SlugRelatedField(
        source="disposition", slug_field="name", read_only=True
    )
    # only expose labels flagged public.
    labels = serializers.SerializerMethodField()
    # only reference the cluster while it's active, matching what
    # /api/pubq/clusters/ lists (active_cluster_numbers comes from the view).
    cluster = serializers.SerializerMethodField()

    @extend_schema_field(LabelSerializer(many=True))
    def get_labels(self, obj):
        public = [label for label in obj.labels.all() if label.is_public]
        return LabelSerializer(public, many=True).data

    @extend_schema_field(SimpleClusterSerializer(allow_null=True))
    def get_cluster(self, obj):
        cluster = obj.cluster
        if cluster is None:
            return None
        active = self.context.get("active_cluster_numbers")
        if active is not None and cluster.number not in active:
            return None
        return SimpleClusterSerializer(cluster).data

    @extend_schema_field(RpcRelatedDocumentSerializer(many=True))
    def get_references(self, obj):
        related = obj.rpcrelateddocument_set.filter(
            relationship__slug__in=[
                DocRelationshipName.REFQUEUE_RELATIONSHIP_SLUG,
                DocRelationshipName.NOT_RECEIVED_RELATIONSHIP_SLUG,
            ]
        )
        return RpcRelatedDocumentSerializer(related, many=True).data

    def get_group_name(self, obj) -> str | None:
        if not obj.group:
            return None
        return datatracker_group_name(obj.group)

    class Meta:
        model = QueueItemSerializer.Meta.model
        fields = [
            "id",
            "name",
            "title",
            "draft_url",
            "disposition",
            "external_deadline",
            "labels",
            "cluster",
            "assignment_set",
            "actionholder_set",
            "pending_activities",
            "rfc_number",
            "pages",
            "enqueued_at",
            "final_approval",
            "iana_status",
            "blocking_reasons",
            "is_blocked",
            "authors",
            "approval_log_message",
            "stream",
            "stream_name",
            "std_level_name",
            "disposition_name",
            "group",
            "group_name",
            "std_level",
            "references",
            "rev",
            "rfc_number",
            "final_review_started_at",
        ]
