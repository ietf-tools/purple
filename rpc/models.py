# Copyright The IETF Trust 2023-2026, All Rights Reserved

import datetime
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from email.policy import EmailPolicy
from itertools import pairwise

from django import forms
from django.contrib.postgres.forms import SimpleArrayField
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import (
    BooleanField,
    Case,
    Count,
    Exists,
    F,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Greatest
from django.utils import timezone
from rules.contrib.models import RulesModel
from simple_history.models import HistoricalRecords

import datatracker.models
from purple.mail import EmailMessage, make_message_id

from .dt_v1_api_utils import (
    DatatrackerFetchFailure,
    NoSuchSlug,
    datatracker_group_chair,
    datatracker_stdlevelname,
    datatracker_streamname,
)
from .rules import is_comment_author, is_rpc_person

logger = logging.getLogger(__name__)


class DumpInfo(models.Model):
    timestamp = models.DateTimeField()


class TaskRun(models.Model):
    """Track when periodic tasks last ran successfully"""

    task_name = models.CharField(max_length=255, unique=True)
    last_run_at = models.DateTimeField()
    is_running = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["task_name"],
                condition=models.Q(is_running=True),
                name="unique_running_task",
                violation_error_message="This task is already running",
            ),
        ]

    def __str__(self):
        return f"{self.task_name} last ran at {self.last_run_at}"


class RpcPerson(models.Model):
    datatracker_person = models.OneToOneField(
        "datatracker.DatatrackerPerson", on_delete=models.PROTECT
    )
    can_hold_role = models.ManyToManyField("RpcRole", blank=True)
    capable_of = models.ManyToManyField("Capability", blank=True)
    hours_per_week = models.PositiveSmallIntegerField(default=40)
    manager = models.ForeignKey(
        "RpcPerson",
        blank=True,
        null=True,
        on_delete=models.RESTRICT,
        limit_choices_to={"can_hold_role__slug": "manager"},
        related_name="managed_people",
    )
    is_active = models.BooleanField(default=True)
    history = HistoricalRecords(m2m_fields=[can_hold_role, capable_of])

    def __str__(self):
        return str(self.datatracker_person)


class UnusableRfcNumber(models.Model):
    number = models.PositiveIntegerField(primary_key=True)
    comment = models.TextField(blank=True)
    history = HistoricalRecords()

    class Meta:
        ordering = ["number"]

    def __str__(self):
        return str(self.number)


class RfcToBeLabel(models.Model):
    """Through model for linking Label to RfcToBe

    This exists so we can specify on_delete=models.PROTECT for the label FK.
    """

    rfctobe = models.ForeignKey("RfcToBe", on_delete=models.CASCADE)
    label = models.ForeignKey("Label", on_delete=models.PROTECT)

    class Meta:
        verbose_name_plural = "RfcToBe labels"


def validate_not_unusable_rfc_number(value):
    """Validate that RFC number is not in UnusableRfcNumber table"""
    if value is not None and UnusableRfcNumber.objects.filter(number=value).exists():
        raise ValidationError(
            f"RFC number {value} is marked as unusable",
            code="unusable_rfc_number",
        )


class RfcToBeQuerySet(models.QuerySet):
    def in_queue(self):
        return self.filter(disposition__slug__in=("created", "in_progress"))

    def in_final_review(self):
        """Filter to documents with a final review editor assignment not withdrawn."""
        return self.filter(
            Exists(
                Assignment.objects.filter(
                    rfc_to_be=OuterRef("pk"), role__slug="final_review_editor"
                ).exclude(state=Assignment.State.WITHDRAWN)
            )
        )

    def final_review_done(self):
        """Filter to documents whose final review is done.

        A published document's final review is done. Otherwise it is done when
        the document is in final review, has at least one approval, all approvals
        approved, and no active action holder.
        """
        approved = (
            RfcToBe.objects.in_final_review()
            .filter(Exists(FinalApproval.objects.filter(rfc_to_be=OuterRef("pk"))))
            .exclude(
                Exists(FinalApproval.objects.active().filter(rfc_to_be=OuterRef("pk")))
            )
            .exclude(
                Exists(
                    ActionHolder.objects.active().filter(target_rfctobe=OuterRef("pk"))
                )
            )
        )
        return self.filter(
            Q(disposition_id=DispositionName.PUBLISHED) | Q(pk__in=approved)
        )

    def final_review_pending(self):
        """Filter to documents in final review whose final review is not done."""
        return self.in_final_review().exclude(
            pk__in=RfcToBe.objects.final_review_done()
        )

    def with_enqueued_at(self):
        HistoricalRfcToBe = RfcToBe.history.model
        enqueued_at_subquery = Subquery(
            HistoricalRfcToBe.objects.filter(id=OuterRef("pk"), history_type="+")
            .order_by("history_date")
            .values("history_date")[:1]
        )
        return self.annotate(enqueued_at=enqueued_at_subquery)

    def with_refs_received_at(self):
        """Annotate when all of the document's direct references were in the queue.

        That is the later of the document's own enqueue date and those of the
        queue documents it references. Null while a direct reference is not
        received, and null for a document without normative references;
        has_normrefs tells the two apart.
        """
        HistoricalRfcToBe = RfcToBe.history.model

        def enqueued_at(outer_ref):
            return Subquery(
                HistoricalRfcToBe.objects.filter(id=outer_ref, history_type="+")
                .order_by("history_date")
                .values("history_date")[:1]
            )

        latest_reference_enqueued_at = Subquery(
            RpcRelatedDocument.objects.filter(
                source=OuterRef("pk"),
                relationship__slug=DocRelationshipName.REFQUEUE_RELATIONSHIP_SLUG,
                target_rfctobe__isnull=False,
            )
            .annotate(target_enqueued_at=enqueued_at(OuterRef("target_rfctobe_id")))
            .order_by(F("target_enqueued_at").desc(nulls_last=True))
            .values("target_enqueued_at")[:1]
        )
        reference_not_received = Exists(
            RpcRelatedDocument.objects.filter(
                source=OuterRef("pk"),
                relationship__slug=DocRelationshipName.NOT_RECEIVED_RELATIONSHIP_SLUG,
            )
        )
        has_normrefs = Exists(
            RpcRelatedDocument.objects.filter(
                source=OuterRef("pk"),
                relationship__slug__in=[
                    DocRelationshipName.REFQUEUE_RELATIONSHIP_SLUG,
                    DocRelationshipName.NOT_RECEIVED_RELATIONSHIP_SLUG,
                ],
            )
        )
        return self.annotate(
            has_normrefs=has_normrefs,
            refs_received_at=Case(
                When(reference_not_received, then=Value(None)),
                When(~has_normrefs, then=Value(None)),
                default=Greatest(
                    enqueued_at(OuterRef("pk")), latest_reference_enqueued_at
                ),
                output_field=models.DateTimeField(),
            ),
        )

    def with_final_review_started_at(self):
        HistoricalAssignment = Assignment.history.model
        subquery = Subquery(
            HistoricalAssignment.objects.filter(
                rfc_to_be=OuterRef("pk"),
                role__slug="final_review_editor",
                history_type="+",
            )
            .order_by("history_date")
            .values("history_date")[:1]
        )
        return self.annotate(final_review_started_at=subquery)

    def with_active_assignments(self):
        return self.prefetch_related(
            Prefetch(
                "assignment_set",
                queryset=Assignment.objects.exclude(
                    state__in=ASSIGNMENT_INACTIVE_STATES
                ).select_related("person__datatracker_person", "role"),
                to_attr="active_assignments",
            )
        )

    def with_activity_assignments(self):
        """Prefetch the Assignments used to compute lifecycle activity state

        Populates the `activity_assignments` attribute used by
        rpc.lifecycle.activities to avoid per-instance queries.
        """
        return self.prefetch_related(
            Prefetch(
                "assignment_set",
                queryset=Assignment.objects.exclude(
                    state__in=[
                        Assignment.State.WITHDRAWN,
                        Assignment.State.CLOSED_FOR_HOLD,
                    ]
                ).order_by("pk"),
                to_attr="activity_assignments",
            )
        )

    def with_cluster(self):
        """Prefetch the draft's clusters so RfcToBe.cluster avoids a query

        The prefetch queryset is ordered so that cluster_set.first() can be
        served from the prefetch cache.
        """
        return self.prefetch_related(
            Prefetch(
                "draft__cluster_set",
                queryset=Cluster.objects.order_by("pk"),
            )
        )

    def with_active_actionholders(self):
        return self.prefetch_related(
            Prefetch(
                "actionholder_set",
                queryset=ActionHolder.objects.filter(
                    completed__isnull=True
                ).select_related("datatracker_person"),
                to_attr="active_actionholders",
            )
        )

    def with_blocking_reasons(self):
        return self.prefetch_related(
            Prefetch(
                "rfctobeblockingreason_set",
                queryset=RfcToBeBlockingReason.objects.filter(
                    resolved__isnull=True
                ).select_related("reason"),
                to_attr="blocking_reasons",
            )
        )

    def with_final_approvals(self):
        return self.prefetch_related(
            Prefetch(
                "finalapproval_set",
                queryset=FinalApproval.objects.select_related(
                    "approver", "overriding_approver"
                ).with_approver_is_editor(),
            )
        )

    def with_authors(self):
        return self.prefetch_related(
            Prefetch(
                "authors",
                queryset=RfcAuthor.objects.select_related(
                    "datatracker_person"
                ).order_by("order"),
            )
        )


class RfcToBe(models.Model):
    """RPC representation of a pre-publication RFC"""

    objects = RfcToBeQuerySet.as_manager()

    class IanaStatus(models.TextChoices):
        NO_ACTIONS = "no_actions", "This document has no IANA actions"
        NOT_COMPLETED = "not_completed", "IANA has not completed actions in draft"
        COMPLETED = "completed", "IANA has completed actions in draft"

    disposition = models.ForeignKey("DispositionName", on_delete=models.PROTECT)
    is_april_first_rfc = models.BooleanField(default=False)
    draft = models.ForeignKey(
        "datatracker.Document", null=True, blank=True, on_delete=models.PROTECT
    )
    rfc_number = models.PositiveIntegerField(
        null=True,
        blank=True,
        unique=True,
        validators=[validate_not_unusable_rfc_number],
    )

    rev = models.CharField(
        max_length=16,
        blank=True,
        help_text="Revision of draft being worked on.",
    )
    title = models.CharField(max_length=255, help_text="Document title")
    abstract = models.TextField(
        max_length=32000,
        blank=True,
        help_text="Document abstract",
    )
    group = models.CharField(
        max_length=40,
        blank=True,
        help_text="Acronym of datatracker group where this document originated, if any",
    )
    submitted_format = models.ForeignKey("SourceFormatName", on_delete=models.PROTECT)

    std_level = models.ForeignKey(
        "StdLevelName",
        on_delete=models.PROTECT,
        related_name="+",
        help_text="Current StdLevel",
    )
    publication_std_level = models.ForeignKey(
        "StdLevelName",
        on_delete=models.PROTECT,
        blank=True,
        null=True,
        related_name="+",
        help_text="StdLevel at publication (blank until published)",
    )

    boilerplate = models.ForeignKey(
        "TlpBoilerplateChoiceName",
        on_delete=models.PROTECT,
        related_name="+",
        help_text="TLP IPR boilerplate option",
    )

    stream = models.ForeignKey(
        "StreamName",
        on_delete=models.PROTECT,
        related_name="+",
        help_text="Current stream",
    )

    shepherd = models.ForeignKey(
        "datatracker.DatatrackerPerson",
        blank=True,
        null=True,
        on_delete=models.PROTECT,
        related_name="shepherded_rfctobe_set",
        help_text="Document shepherd",
    )
    iesg_contact = models.ForeignKey(
        "datatracker.DatatrackerPerson",
        blank=True,
        null=True,
        on_delete=models.PROTECT,
        related_name="+",
        help_text="Responsible or shepherding AD, if any",
    )
    pages = models.PositiveIntegerField(null=True, help_text="Page count")
    keywords = models.CharField(
        max_length=1000, blank=True, help_text="Comma-separated list of keywords"
    )
    # Note: as used, only the date components of external_deadline / internal_goal are
    # significant. The time component is customarily set to 12:00 UTC.
    external_deadline = models.DateTimeField(null=True, blank=True)
    internal_goal = models.DateTimeField(null=True, blank=True)

    # publishedAt is in general a full datetime. For RFCs published before purple, it
    # is the timestamp estimated by datatracker when it became aware that the RFC had
    # been published via its sync with the RFC index. For later RFCs, it is an accurate
    # timestamp indicating when the RFC was published.
    published_at = models.DateTimeField(null=True, blank=True)

    # Labels applied to this instance. To track history, see
    # https://django-simple-history.readthedocs.io/en/latest/historical_model.html#tracking-many-to-many-relationships
    # It seems that django-simple-history does not get along with through models
    # declared using a string
    # reference, so we must use the model class itself.
    labels = models.ManyToManyField("Label", through=RfcToBeLabel)

    iana_status = models.CharField(
        max_length=32,
        choices=IanaStatus.choices,
        default=IanaStatus.NOT_COMPLETED,
        null=True,
        blank=True,
        help_text="Current status of IANA actions for this document",
    )

    repository = models.CharField(
        max_length=1000,
        blank=True,
        help_text="Repository name (e.g., ietf-tools/purple)",
    )

    consensus = models.BooleanField(
        default=None,
        null=True,
        help_text="Whether document has consensus (None=unknown)",
    )

    published_formats = models.ManyToManyField("PublishedFormatName", blank=True)

    history = HistoricalRecords(m2m_fields=[labels])

    class Meta:
        verbose_name_plural = "RfcToBes"
        constraints = [
            models.UniqueConstraint(
                fields=["rfc_number"],
                name="unique_non_null_rfc_number",
                nulls_distinct=True,
            ),
            models.UniqueConstraint(
                fields=["draft"],
                condition=~models.Q(disposition_id="withdrawn"),
                name="unique_active_rfctobe_per_draft",
                violation_error_message="A draft can only have one non-withdrawn "
                "RfcToBe",
            ),
        ]

    def __str__(self):
        return (
            f"RfcToBe for {self.draft if self.rfc_number is None else self.rfc_number}"
        )

    def _warn_if_not_april1_rfc(self):
        """Emit a warning if called with a non-April-first RFC"""
        if not self.is_april_first_rfc and self.disposition_id != "published":
            logger.warning(
                f"Warning! RfcToBe(pk={self.pk}) has no draft "
                "and is not an April 1st RFC"
            )

    # Properties that we currently only get from our draft
    @property
    def name(self) -> str:
        if self.draft:
            return self.draft.name
        self._warn_if_not_april1_rfc()
        if self.rfc_number is not None:
            return f"RFC {self.rfc_number}"
        return f"<RfcToBe {self.pk}>"

    @property
    def area(self) -> str:
        return "" if self.draft is None else self.draft.area

    @property
    def wg_chairs(self) -> list:
        return self.draft.wg_chairs if self.draft else []

    @property
    def area_directors(self) -> list:
        return self.draft.area_directors if self.draft else []

    # Easier interface to the cluster_set
    @property
    def cluster(self) -> "Cluster | None":
        return self.draft.cluster_set.first() if self.draft else None

    @property
    def obsoletes(self) -> models.QuerySet["RfcToBe"]:
        """RfcToBes that this RfcToBe obsoletes"""
        return RfcToBe.objects.filter(
            rpcrelateddocument_target_set__source=self,
            rpcrelateddocument_target_set__relationship_id="obs",
        )

    @property
    def updates(self) -> models.QuerySet["RfcToBe"]:
        """RfcToBes that this RfcToBe updates"""
        return RfcToBe.objects.filter(
            rpcrelateddocument_target_set__source=self,
            rpcrelateddocument_target_set__relationship_id="updates",
        )

    @property
    def obsoleted_by(self) -> models.QuerySet["RfcToBe"]:
        """RfcToBes that obsoletes this RfcToBe"""
        return RfcToBe.objects.filter(
            rpcrelateddocument__target_rfctobe=self,
            rpcrelateddocument__relationship_id="obs",
        )

    @property
    def updated_by(self) -> models.QuerySet["RfcToBe"]:
        """RfcToBes that updates this RfcToBe"""
        return RfcToBe.objects.filter(
            rpcrelateddocument__target_rfctobe=self,
            rpcrelateddocument__relationship_id="updates",
        )

    @dataclass
    class Interval:
        start: datetime.datetime
        end: datetime.datetime | None = None

    def time_intervals_with_label(self, label) -> list[Interval]:
        hist = list(self.history.all())
        label_changes = filter(
            lambda delta: len(delta.changes) > 0,
            (
                newer.diff_against(older, included_fields=["labels"])
                for newer, older in pairwise(hist)
            ),
        )

        intervals: list[RfcToBe.Interval] = []
        for ch in reversed(list(label_changes)):
            # Every changeset will have 1 change because we specified 1 included_field
            if label.pk in [
                related_label["label"] for related_label in ch.changes[0].new
            ]:
                if len(intervals) == 0 or intervals[-1].end is not None:
                    intervals.append(RfcToBe.Interval(start=ch.new_record.history_date))
            else:
                if len(intervals) > 0 and intervals[-1].end is None:
                    intervals[-1].end = ch.new_record.history_date
        if len(intervals) > 0 and intervals[-1].end is None:
            intervals[-1].end = datetime.datetime.now().astimezone(datetime.UTC)
        return intervals

    def incomplete_activities(self):
        from .lifecycle.activities import incomplete_activities

        return RpcRole.objects.filter(
            slug__in=[activity.role_slug for activity in incomplete_activities(self)]
        )

    def pending_activities(self):
        from .lifecycle.activities import pending_activities

        return RpcRole.objects.filter(
            slug__in=[activity.role_slug for activity in pending_activities(self)]
        )

    stream_manager = models.ForeignKey(
        "datatracker.DatatrackerPerson",
        blank=True,
        null=True,
        on_delete=models.PROTECT,
        related_name="+",
        help_text="Responsible party for this document based on stream",
    )

    def resolve_stream_manager_person(
        self,
    ) -> "datatracker.models.DatatrackerPerson | None":
        """Determine and return the DatatrackerPerson responsible for this document.

        IETF:      Responsible AD (from draft.ad), falling back to iesg_contact
        IRTF:      Document Shepherd
        ISE:       Independent Submission Editor (chair of 'ise' group in dt)
        IAB:       IAB Chair (chair of 'iab' group in dt)
        Editorial: Document Shepherd

        Fetches or creates a DatatrackerPerson record as needed.
        """
        stream = self.stream_id
        if stream == "ietf":
            ad_id = self.draft.ad if self.draft else None
            if ad_id is not None:
                person, _ = datatracker.models.DatatrackerPerson.objects.get_or_create(
                    datatracker_id=ad_id
                )
                return person
            return None
        elif stream in ("irtf", "editorial"):
            return self.shepherd
        elif stream in ("ise", "iab"):
            chair = datatracker_group_chair(stream)
            if chair is None or chair.datatracker_person_id == 0:
                return None
            person, _ = datatracker.models.DatatrackerPerson.objects.get_or_create(
                datatracker_id=chair.datatracker_person_id
            )
            return person
        return None


class Name(models.Model):
    slug = models.CharField(max_length=32, primary_key=True)
    name = models.CharField(max_length=255)
    desc = models.TextField(blank=True)
    used = models.BooleanField(default=True)

    class Meta:
        abstract = True

    def __str__(self):
        return self.name


class DispositionName(Name):
    CREATED = "created"
    IN_PROGRESS = "in_progress"
    PUBLISHED = "published"
    WITHDRAWN = "withdrawn"
    SLUGS = [CREATED, IN_PROGRESS, PUBLISHED, WITHDRAWN]
    ACTIVE_SLUGS = [CREATED, IN_PROGRESS]


class SourceFormatName(Name):
    pass


class PublishedFormatName(Name):
    pass


class BlockingReason(Name):
    """Predefined blocking reasons for RfcToBe instances"""

    ACTION_HOLDER_ACTIVE = "actionholder_active"
    LABEL_STREAM_HOLD = "label_stream_hold"
    LABEL_EXTREF_HOLD = "label_extref_hold"
    LABEL_AUTHOR_INPUT_REQUIRED = "label_author_input_required"
    LABEL_IANA_HOLD = "label_iana_hold"
    REFERENCE_NOT_RECEIVED = "ref_not_received"
    REFERENCE_NOT_RECEIVED_2G = "ref_not_received_2g"
    REFERENCE_NOT_RECEIVED_3G = "ref_not_received_3g"
    REFQUEUE_FIRST_EDIT_INCOMPLETE = "refqueue_first_edit_incomplete"
    REFQUEUE_SECOND_EDIT_INCOMPLETE = "refqueue_second_edit_incomplete"
    REFQUEUE_PUBLISH_INCOMPLETE = "refqueue_publish_incomplete"
    FINAL_APPROVAL_PENDING = "final_approval_pending"
    TOOLS_ISSUE = "tools_issue"
    MANUAL_HOLD = "manual_hold"


class RfcToBeBlockingReason(models.Model):
    """Tracks blocking reasons for RfcToBe instances"""

    rfc_to_be = models.ForeignKey(RfcToBe, on_delete=models.PROTECT)
    reason = models.ForeignKey(BlockingReason, on_delete=models.PROTECT)
    since_when = models.DateTimeField(default=timezone.now)
    resolved = models.DateTimeField(null=True, blank=True)
    comment = models.TextField(blank=True)
    history = HistoricalRecords()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["rfc_to_be", "reason"],
                condition=models.Q(resolved__isnull=True),
                name="unique_active_blocking_reason_per_rfc",
                violation_error_message="This blocking reason is already active for "
                "this RFC",
            ),
        ]
        ordering = ["-since_when"]

    def __str__(self):
        status = "Resolved" if self.resolved else "Active"
        return f"{status} blocking reason '{self.reason.slug}' for {self.rfc_to_be}"


class StdLevelNameManager(models.Manager):
    def from_slug(self, slug):
        if self.filter(slug=slug).exists():
            return self.get(slug=slug)
        else:
            try:
                _, name, desc = datatracker_stdlevelname(slug)
                return self.create(slug=slug, name=name, desc=desc)
            except (DatatrackerFetchFailure, NoSuchSlug) as err:
                raise self.model.DoesNotExist() from err


class StdLevelName(Name):
    objects = StdLevelNameManager()


class TlpBoilerplateChoiceName(Name):
    pass


class StreamNameManager(models.Manager):
    def from_slug(self, slug):
        if self.filter(slug=slug).exists():
            return self.get(slug=slug)
        else:
            try:
                _, name, desc = datatracker_streamname(slug)
                return self.create(slug=slug, name=name, desc=desc)
            except (DatatrackerFetchFailure, NoSuchSlug) as err:
                raise self.model.DoesNotExist() from err


class StreamName(Name):
    objects = StreamNameManager()


class DocRelationshipName(Name):
    REFQUEUE_RELATIONSHIP_SLUG = "refqueue"
    WITHDRAWNREF_RELATIONSHIP_SLUG = "withdrawnref"
    NOT_RECEIVED_RELATIONSHIP_SLUG = "not-received"
    NOT_RECEIVED_2G_RELATIONSHIP_SLUG = "not-received-2g"
    NOT_RECEIVED_3G_RELATIONSHIP_SLUG = "not-received-3g"
    NOT_RECEIVED_RELATIONSHIP_SLUGS = [
        NOT_RECEIVED_RELATIONSHIP_SLUG,
        NOT_RECEIVED_2G_RELATIONSHIP_SLUG,
        NOT_RECEIVED_3G_RELATIONSHIP_SLUG,
    ]
    REFERENCE_RELATIONSHIP_SLUGS = NOT_RECEIVED_RELATIONSHIP_SLUGS + [
        REFQUEUE_RELATIONSHIP_SLUG,
        WITHDRAWNREF_RELATIONSHIP_SLUG,
    ]


class ClusterMember(models.Model):
    cluster = models.ForeignKey("rpc.Cluster", on_delete=models.CASCADE)
    doc = models.ForeignKey("datatracker.Document", on_delete=models.CASCADE)
    order = models.IntegerField(null=True, blank=True)
    history = HistoricalRecords()

    def clean(self):
        from django.core.exceptions import ValidationError

        if self.order is None and self.doc_id is not None:
            rfctobe = RfcToBe.objects.filter(
                draft_id=self.doc_id,
                disposition__slug__in=DispositionName.ACTIVE_SLUGS,
            ).first()
            if rfctobe is not None:
                raise ValidationError(
                    {"order": "order must not be null for active cluster members"}
                )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["cluster", "order"],
                name="clustermember_unique_order_in_cluster",
                violation_error_message="order in cluster must be unique",
                deferrable=models.Deferrable.DEFERRED,
            ),
            models.UniqueConstraint(
                fields=["doc"],
                name="clustermember_unique_doc",
                violation_error_message="A document may not appear in more than one "
                "cluster",
                deferrable=models.Deferrable.DEFERRED,
            ),
        ]
        ordering = ["order"]


class ClusterQuerySet(models.QuerySet):
    def with_data_annotated(self):
        """Prefetch cluster members with related data to avoid N+1 queries"""

        return self.prefetch_related(
            Prefetch(
                "clustermember_set",
                queryset=ClusterMember.objects.filter(
                    models.Q(doc__rfctobe__disposition__slug="in_progress")
                    | models.Q(doc__rfctobe__disposition__slug="created")
                    | models.Q(doc__rfctobe__isnull=True)
                )
                .select_related("doc")
                .prefetch_related(
                    Prefetch(
                        "doc__rfctobe_set",
                        queryset=RfcToBe.objects.exclude(disposition__slug="withdrawn")
                        .select_related("disposition")
                        .prefetch_related(
                            Prefetch(
                                "rpcrelateddocument_set",
                                queryset=RpcRelatedDocument.objects.filter(
                                    relationship__slug__in=(
                                        DocRelationshipName.REFERENCE_RELATIONSHIP_SLUGS
                                    )
                                ).select_related(
                                    "relationship",
                                    "target_document",
                                    "target_rfctobe__draft",
                                ),
                                to_attr="references_annotated",
                            )
                        ),
                        to_attr="rfctobe_annotated",
                    )
                ),
            )
        )

    def with_is_active_annotated(self):
        """Annotate clusters with is_active status.

        Active while more than one document is unpublished, or while the one left
        still has a reference not yet received, directly or further down the chain.
        """
        return self.annotate(
            _unpublished_count=Count(
                "clustermember__doc__rfctobe",
                filter=Q(
                    clustermember__doc__rfctobe__disposition__slug__in=(
                        DispositionName.ACTIVE_SLUGS
                    )
                ),
                distinct=True,
            ),
            _waiting_on_reference=Exists(
                RpcRelatedDocument.objects.filter(
                    source__draft__clustermember__cluster=OuterRef("pk"),
                    source__disposition__slug__in=DispositionName.ACTIVE_SLUGS,
                    relationship_id__in=(
                        DocRelationshipName.NOT_RECEIVED_RELATIONSHIP_SLUGS
                    ),
                )
            ),
        ).annotate(
            is_active_annotated=Case(
                When(_unpublished_count__gt=1, then=Value(True)),
                When(
                    _unpublished_count=1,
                    _waiting_on_reference=True,
                    then=Value(True),
                ),
                default=Value(False),
                output_field=BooleanField(),
            )
        )


class Cluster(models.Model):
    objects = ClusterQuerySet.as_manager()
    number = models.PositiveIntegerField(unique=True)
    docs = models.ManyToManyField("datatracker.Document", through=ClusterMember)
    history = HistoricalRecords()

    def __str__(self):
        return f"cluster {self.number} ({self.docs.count()} documents)"


class RpcRole(models.Model):
    slug = models.CharField(max_length=32, primary_key=True)
    name = models.CharField(max_length=255)
    desc = models.TextField(blank=True)

    def __str__(self):
        return self.name


class Capability(models.Model):
    slug = models.CharField(max_length=32, primary_key=True)
    name = models.CharField(max_length=255)
    desc = models.TextField(blank=True)

    class Meta:
        verbose_name_plural = "capabilities"

    def __str__(self):
        return self.name


class _AssignmentState(models.TextChoices):
    ASSIGNED = "assigned"
    IN_PROGRESS = "in_progress"
    DONE = "done"
    WITHDRAWN = "withdrawn"
    CLOSED_FOR_HOLD = "closed_for_hold"


ASSIGNMENT_INACTIVE_STATES = [
    _AssignmentState.DONE,
    _AssignmentState.WITHDRAWN,
    _AssignmentState.CLOSED_FOR_HOLD,
]


class AssignmentQuerySet(models.QuerySet):
    def active(self):
        """QuerySet including only active Assignments"""
        return super().exclude(state__in=ASSIGNMENT_INACTIVE_STATES)


class Assignment(models.Model):
    """Assignment of an RpcPerson to an RfcToBe"""

    State = _AssignmentState

    # Custom manager
    objects = AssignmentQuerySet.as_manager()

    # Fields
    rfc_to_be = models.ForeignKey(RfcToBe, on_delete=models.PROTECT)
    person = models.ForeignKey(
        RpcPerson, on_delete=models.PROTECT, null=True, blank=True
    )
    role = models.ForeignKey(RpcRole, on_delete=models.PROTECT)
    state = models.CharField(max_length=32, choices=State, default=State.ASSIGNED)
    comment = models.TextField(blank=True)
    time_spent = models.DurationField(default=datetime.timedelta(0))  # tbd
    history = HistoricalRecords()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["person", "rfc_to_be", "role"],
                condition=~models.Q(state__in=ASSIGNMENT_INACTIVE_STATES),
                name="unique_active_assignment_per_person_rfc_role",
                violation_error_message="A person can only have one active assignment "
                "per RFC and role",
            ),
        ]

    def __str__(self):
        return f"{self.person} assigned as {self.role} for {self.rfc_to_be}"

    def when_entered_state(self, state: State) -> datetime.datetime | None:
        last_held = self.history.filter(state=state).last()
        return None if last_held is None else last_held.history_date

    def when_left_state(self, state: State) -> datetime.datetime | None:
        last_held = self.history.filter(state=state).last()
        following_state = None if last_held is None else last_held.next_record
        return None if following_state is None else following_state.history_date

    def when_assigned(self) -> datetime.datetime | None:
        return self.when_entered_state(self.State.ASSIGNED)

    def when_started(self) -> datetime.datetime | None:
        return self.when_entered_state(self.State.IN_PROGRESS)

    def when_completed(self) -> datetime.datetime | None:
        return self.when_entered_state(self.State.DONE)


class RfcAuthor(models.Model):
    # The abbreviated name that appears on the first page of the RFC is
    # captured for search and metadata purposes. (The datatracker name
    # for the person may be different that what appeared on an older RFC
    # as people's names change over time).
    titlepage_name = models.CharField(max_length=128)
    is_editor = models.BooleanField(default=False)
    # For some older RFCs we don't have a datatracker person to link to, and
    # in some cases the listed author wasn't a _person_.
    datatracker_person = models.ForeignKey(
        "datatracker.DatatrackerPerson", on_delete=models.PROTECT, null=True, blank=True
    )
    rfc_to_be = models.ForeignKey(
        RfcToBe, on_delete=models.PROTECT, related_name="authors"
    )
    order = models.PositiveIntegerField(
        help_text="Order of the author on the document",
        null=False,
        blank=False,
    )
    affiliation = models.CharField(max_length=255, null=True, blank=True)
    history = HistoricalRecords()

    def __str__(self):
        return f"{self.datatracker_person} as author of {self.rfc_to_be}"

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["datatracker_person", "rfc_to_be"],
                name="unique_author_per_document",
                violation_error_message="the person is already an author of this "
                "document",
            ),
            models.UniqueConstraint(
                fields=["rfc_to_be", "order"],
                name="unique_author_order_per_document",
                violation_error_message="each author order must be unique per document",
                deferrable=models.Deferrable.DEFERRED,
            ),
        ]
        ordering = ["rfc_to_be", "order"]


class AdditionalEmail(models.Model):
    email = models.EmailField()
    rfc_to_be = models.ForeignKey(RfcToBe, on_delete=models.PROTECT)
    history = HistoricalRecords()

    def __str__(self):
        return f"{self.email} associated with {self.rfc_to_be}"


class FinalApprovalQuerySet(models.QuerySet):
    def active(self):
        """QuerySet including only not-completed FinalApprovals"""
        return self.filter(approved__isnull=True)

    def first_or_create(self, defaults=None, **kwargs):
        """Like get_or_create(), but returns the first match when there are several."""
        try:
            return self.get_or_create(defaults, **kwargs)
        except FinalApproval.MultipleObjectsReturned:
            return self.filter(**kwargs).first(), False

    def with_approver_is_editor(self):
        """Annotate whether the approver is listed as an editor among the authors"""
        return self.annotate(
            approver_is_editor=Exists(
                RfcAuthor.objects.filter(
                    rfc_to_be=OuterRef("rfc_to_be"),
                    datatracker_person=OuterRef("approver"),
                    is_editor=True,
                )
            )
        )


class FinalApproval(models.Model):
    """Captures approvals for publication

    This model captures final approval from an rfc's titlepage authors.
    Lack of an approved date means approval has not been provided.

    Sometimes the titlepage author is not a person, such as when it is the IAB.
    The request for approval from such a body is captured in the body field.
    Body would be non-blank, approver would be None, approved would be None.
    A person will provide approval on behalf of that body, so once approved
    is not None, approver will also be not None. Overriding approver will
    always be None when body is used.

    Overriding approver is used when someone has to step in for whoever is
    pointed to as approver (such as when an author passes away or otherwise
    becomes non-responsive). Overriding approver should never be not None if
    approver is None.
    """

    objects = FinalApprovalQuerySet.as_manager()

    rfc_to_be = models.ForeignKey(RfcToBe, on_delete=models.PROTECT)
    approver = models.ForeignKey(
        "datatracker.DatatrackerPerson",
        on_delete=models.PROTECT,
        related_name="approver_set",
    )
    overriding_approver = models.ForeignKey(
        "datatracker.DatatrackerPerson",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="overriding_approver_set",
    )
    # Note: as used, only the date components of requested / approved are significant.
    # The time component is customarily set to 12:00 UTC.
    # Empty until the document enters Final Review.
    requested = models.DateTimeField(null=True, blank=True)
    approved = models.DateTimeField(null=True, blank=True)
    comment = models.TextField(blank=True)

    history = HistoricalRecords()

    def __str__(self):
        if self.approved:
            if self.overriding_approver:
                return (
                    f"final approval from {self.overriding_approver} on behalf of "
                    f"{self.approver}"
                )
            else:
                return f"final approval from {self.approver}"
        else:
            return f"request for final approval from {self.approver}"


class ActionHolderQuerySet(models.QuerySet):
    def active(self):
        """QuerySet including only not-completed ActionHolders"""
        return super().filter(completed__isnull=True)


class ActionHolder(models.Model):
    """Someone needs to do what the comment says to/about a document

    Notes:
        * An AD may need to approve normative changes during auth48,
          and may need to do this more than once (change one is approved,
          then change two is discovered)
        * Can be attached to a datatracker doc prior to an RfcToBe being created
    """

    objects = ActionHolderQuerySet.as_manager()

    target_document = models.ForeignKey(
        "datatracker.Document",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="actionholder_set",
    )
    target_rfctobe = models.ForeignKey(
        RfcToBe,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="actionholder_set",
    )

    datatracker_person = models.ForeignKey(
        "datatracker.DatatrackerPerson", on_delete=models.PROTECT
    )
    body = models.CharField(max_length=64, blank=True, default="")
    since_when = models.DateTimeField(default=timezone.now)
    # Note: as used, only the date components of completed / deadline are significant.
    # The time component is customarily set to 12:00 UTC.
    completed = models.DateTimeField(null=True, blank=True)
    deadline = models.DateTimeField(null=True, blank=True)
    comment = models.TextField(blank=True)
    history = HistoricalRecords()

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(target_document__isnull=True)
                    ^ models.Q(target_rfctobe__isnull=True)
                ),
                name="actionholder_exactly_one_target",
                violation_error_message="exactly one target field must be set",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(completed__isnull=True)
                    | models.Q(datatracker_person__isnull=False)
                ),
                name="actionholder_completion_requires_person",
                violation_error_message="completion requires a person",
            ),
        ]

    def __str__(self):
        return (
            f"{'Completed' if self.completed else 'Pending'} action held by "
            f"{self.datatracker_person}"
        )


class RpcRelatedDocument(models.Model):
    """Relationship between an RFC-to-be and a draft, RFC, or RFC-to-be

    rtb = RfcToBe.objects.get(...)  # or Document.objects.get(...)
    rtb.rpcrelateddocument_set.all()  # relationships where rtb is source
    rtb.rpcrelateddocument_target_set()  # relationships where rtb is target
    """

    relationship = models.ForeignKey("DocRelationshipName", on_delete=models.PROTECT)
    source = models.ForeignKey(RfcToBe, on_delete=models.PROTECT)
    target_document = models.ForeignKey(
        "datatracker.Document",
        blank=True,
        null=True,
        on_delete=models.PROTECT,
        related_name="rpcrelateddocument_target_set",
    )
    target_rfctobe = models.ForeignKey(
        RfcToBe,
        blank=True,
        null=True,
        on_delete=models.PROTECT,
        related_name="rpcrelateddocument_target_set",
    )

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(target_document__isnull=True)
                    ^ models.Q(target_rfctobe__isnull=True)
                ),
                name="rpcrelateddocument_exactly_one_target",
                violation_error_message="exactly one target field must be set",
            ),
            # Unique for (source, target_document, relationship) when target_document
            # is set
            models.UniqueConstraint(
                fields=["source", "target_document", "relationship"],
                condition=models.Q(target_document__isnull=False),
                name="unique_source_targetdoc_relationship",
                violation_error_message="A source/target_document/relationship "
                "combination must be unique.",
            ),
            # Unique for (source, target_rfctobe, relationship) when target_rfctobe
            # is set
            models.UniqueConstraint(
                fields=["source", "target_rfctobe", "relationship"],
                condition=models.Q(target_rfctobe__isnull=False),
                name="unique_source_targetrfctobe_relationship",
                violation_error_message="A source/target_rfctobe/relationship "
                "combination must be unique.",
            ),
        ]

    history = HistoricalRecords()

    def __str__(self):
        target = self.target_document if self.target_document else self.target_rfctobe
        return f"{self.relationship} relationship from {self.source} to {target}"


class EditorialNote(models.Model):
    """Shared free-text scratchpad the RPC keeps for an RfcToBe"""

    rfc_to_be = models.OneToOneField(
        RfcToBe, on_delete=models.CASCADE, related_name="editorial_note"
    )
    text = models.TextField(blank=True, default="")
    updated_at = models.DateTimeField(null=True, blank=True)
    updated_by = models.ForeignKey(
        "datatracker.DatatrackerPerson",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="+",
    )

    history = HistoricalRecords()

    def __str__(self):
        return f"EditorialNote for {self.rfc_to_be}"


class ClusterNote(models.Model):
    """Shared free-text note the RPC keeps for a Cluster."""

    cluster = models.OneToOneField(
        Cluster, on_delete=models.CASCADE, related_name="note"
    )
    text = models.TextField(blank=True, default="")
    updated_at = models.DateTimeField(null=True, blank=True)
    updated_by = models.ForeignKey(
        "datatracker.DatatrackerPerson",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="+",
    )

    history = HistoricalRecords()

    def __str__(self):
        return f"ClusterNote for {self.cluster}"


class RpcDocumentComment(RulesModel):
    """Private RPC comment about a draft, RFC or RFC-to-be"""

    document = models.ForeignKey(
        "datatracker.Document", null=True, blank=True, on_delete=models.PROTECT
    )
    rfc_to_be = models.ForeignKey(
        RfcToBe, null=True, blank=True, on_delete=models.PROTECT
    )
    comment = models.TextField()
    by = models.ForeignKey("datatracker.DatatrackerPerson", on_delete=models.PROTECT)
    time = models.DateTimeField(default=timezone.now)
    history = HistoricalRecords()

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(document__isnull=True) ^ models.Q(rfc_to_be__isnull=True)
                ),
                name="rpcdocumentcomment_exactly_one_target",
                violation_error_message="exactly one of doc or rfc_to_be must be set",
            )
        ]
        # Permissions applied via AutoPermissionViewSetMixin
        rules_permissions = {
            "add": is_rpc_person,
            "change": is_comment_author,
            "delete": is_comment_author,
            "view": is_rpc_person,
        }

    def __str__(self):
        target = self.document if self.document else self.rfc_to_be
        return f"RpcDocumentComment about {target} by {self.by} on {self.time:%Y-%m-%d}"

    def last_edit(self):
        """Get HistoricalRecord of last edit event"""
        return self.history.filter(
            history_type="~"
        ).first()  # "~" is "update", ignore create/delete


TAILWIND_COLORS = [
    "slate",
    "gray",
    "zinc",
    "neutral",
    "stone",
    "red",
    "orange",
    "amber",
    "yellow",
    "lime",
    "green",
    "emerald",
    "teal",
    "cyan",
    "sky",
    "blue",
    "indigo",
    "violet",
    "purple",
    "fuchsia",
    "pink",
    "rose",
]


class Label(models.Model):
    """Badges that can be put on other objects"""

    ### Will have to have LabelHistory on objects that have collections of labels
    ### That is, we need to compute when something had a label and how long

    slug = models.CharField(
        max_length=64,
        unique=True,
        help_text="Stable machine key, auto-generated from text; referenced in code.",
    )
    text = models.CharField(
        max_length=255,
        default="",
        help_text="Display text shown on the label.",
    )
    description = models.TextField(blank=True, default="")
    is_exception = models.BooleanField(default=False)
    is_complexity = models.BooleanField(default=False)
    color = models.CharField(
        max_length=7,
        default="purple",
        choices=zip(TAILWIND_COLORS, TAILWIND_COLORS, strict=False),
    )
    used = models.BooleanField(default=True)
    is_public = models.BooleanField(default=False)
    history = HistoricalRecords()

    def __str__(self):
        return self.text or self.slug


class RpcAuthorComment(models.Model):
    """Private RPC comment about an author

    Notes:
        rjs = Person(...)
        rjs.rpcauthorcomments_by.all()  # comments by
        rjs.rpcauthorcomment_set.all()  # comments about
    """

    datatracker_person = models.ForeignKey(
        "datatracker.DatatrackerPerson", on_delete=models.PROTECT
    )
    comment = models.TextField()
    by = models.ForeignKey(
        "datatracker.DatatrackerPerson",
        on_delete=models.PROTECT,
        related_name="rpcauthorcomments_by",
    )
    time = models.DateTimeField(default=timezone.now)
    history = HistoricalRecords()

    def __str__(self):
        return "RpcAuthorComment about {} by {} on {}".format(
            self.datatracker_person,
            self.by,
            self.time.strftime("%Y-%m-%d"),
        )


class ApprovalLogMessage(models.Model):
    """Public log of final approval-related steps

    These messages will be displayed on the approvals
    views (historically the AUTH48 approvals page) and
    will be publically visible.
    """

    rfc_to_be = models.ForeignKey(RfcToBe, on_delete=models.PROTECT)
    log_message = models.TextField()
    by = models.ForeignKey(
        "datatracker.DatatrackerPerson",
        on_delete=models.PROTECT,
        related_name="approvallogmessage_by",
    )
    time = models.DateTimeField(default=timezone.now)
    history = HistoricalRecords()

    def __str__(self):
        return "ApprovalLogMessage for {} by {} on {}".format(
            self.rfc_to_be,
            self.by,
            self.time.strftime("%Y-%m-%d"),
        )


class SubseriesMember(models.Model):
    """Tracks which RFC belongs to which subseries and its number"""

    rfc_to_be = models.ForeignKey(RfcToBe, on_delete=models.PROTECT)
    type = models.ForeignKey("SubseriesTypeName", on_delete=models.PROTECT)
    number = models.PositiveIntegerField()
    history = HistoricalRecords()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["rfc_to_be", "type", "number"],
                name="unique_subseries_member",
                violation_error_message="an RfcToBe can only be in the same subseries "
                "once",
            )
        ]

    def __str__(self):
        return (
            f"RfcToBe {self.rfc_to_be.id} is part of subseries {self.type.slug} "
            f" {self.number}"
        )


class SubseriesTypeName(Name):
    """Types of subseries, e.g., BCP, FYI, STD, etc."""

    pass


class AddressListField(models.CharField):
    def from_db_value(self, value, expression, connection):
        return self._parse_header_value(value)

    def get_prep_value(self, value: str | Iterable[str]):
        """Convert python value to query value"""
        # Parse the value to validate it, then convert to a string for the CharField.
        # A bit circular, but guarantees that only valid addresses are saved.
        if isinstance(value, str):
            parsed = self._parse_header_value(value)
        else:
            parsed = self._parse_header_value(",".join(value))
        return ",".join(parsed)

    def to_python(self, value: str | Iterable[str]):
        if isinstance(value, str):
            return self._parse_header_value(value)
        return self._parse_header_value(",".join(str(item) for item in value))

    def formfield(self, **kwargs):
        # n.b., the SimpleArrayField is intended for use with postgres ArrayField
        # but it works cleanly with this field. We are not using a special postgres-
        # only field in the model.
        defaults = {"form_class": SimpleArrayField, "base_field": forms.CharField()}
        defaults.update(kwargs)
        return super().formfield(**defaults)

    @staticmethod
    def _parse_header_value(value: str):
        policy = EmailPolicy(utf8=True)  # allow direct UTF-8 in addresses
        header = policy.header_factory("To", value)
        if len(header.defects) > 0:
            raise ValidationError("; ".join(str(defect) for defect in header.defects))
        return [str(addr) for addr in header.addresses]


class MailMessage(models.Model):
    """Email message to be delivered"""

    class MessageType(models.TextChoices):
        BLANK = "blank", "freeform"
        FINAL_REVIEW = "finalreview", "final review notification"
        PUBLICATION = "publication", "publication announcement"
        ENQUEUING = "enqueuing", "enqueuing notification"
        INTAKE = "intake", "intake form"

    msgtype = models.CharField(choices=MessageType.choices, max_length=64)
    rfctobe = models.ForeignKey(
        "RfcToBe",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        help_text="RfcToBe to which this message relates",
    )
    draft = models.ForeignKey(
        "datatracker.Document",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        help_text="draft to which this message relates",
    )
    to = AddressListField(blank=False, max_length=1000)
    cc = AddressListField(blank=True, max_length=1000)
    subject = models.CharField(max_length=1000)
    body = models.TextField()
    message_id = models.CharField(default=make_message_id, max_length=255)
    attempts = models.PositiveSmallIntegerField(default=0)
    sent = models.BooleanField(default=False)
    sender = models.ForeignKey(
        datatracker.models.DatatrackerPerson,
        on_delete=models.PROTECT,
    )

    def as_emailmessage(self):
        """Instantiate an EmailMessage for delivery"""
        return EmailMessage(
            subject=self.subject,
            body=self.body,
            to=self.to,
            cc=self.cc,
            headers={"message-id": self.message_id},
        )


class MetadataValidationResults(models.Model):
    """Tracks validation status of metadata for RfcToBe instances"""

    class Status(models.TextChoices):
        PENDING = "pending"
        SUCCESS = "success"
        FAILED = "failed"

    rfc_to_be = models.ForeignKey(RfcToBe, on_delete=models.PROTECT)
    received_at = models.DateTimeField(auto_now_add=True)
    head_sha = models.CharField(
        max_length=40,
        help_text="Head SHA of the commit that was validated",
        null=True,
        blank=True,
    )
    metadata = models.JSONField(null=True, blank=True)
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.PENDING
    )
    detail = models.TextField(blank=True, null=True)

    class Meta:
        ordering = ["-received_at"]
        verbose_name_plural = "Metadata validation results"
        constraints = [
            models.UniqueConstraint(
                fields=["rfc_to_be"],
                name="unique_metadata_validation_per_rfc_to_be",
                violation_error_message=(
                    "There can be only one MetadataValidationResults per rfc_to_be.",
                ),
            ),
        ]

    def __str__(self):
        return (
            f"MetadataValidationResults for {self.rfc_to_be}: {self.status} on "
            + f"{self.received_at:%Y-%m-%d %H:%M}"
        )


class PublicationAttempt(models.Model):
    """Track an in-flight publication request"""

    class Status(models.TextChoices):
        PENDING = "pending"
        FAILED = "failed"

    rfc_to_be = models.OneToOneField("RfcToBe", on_delete=models.PROTECT)
    started_at = models.DateTimeField(auto_now_add=True)
    status = models.CharField(
        max_length=20,
        choices=Status,
        default=Status.PENDING,
        help_text="Record of an RFC publication request",
    )
    detail = models.CharField(max_length=1000, blank=True)


class DirtyBits(models.Model):
    """A weak semaphore mechanism for coordination with celery beat tasks

    Web workers will set the "dirty_time" value for a given dirtybit slug.
    Celery workers will do work if "processed_time" < "dirty_time" and update
    "processed_time".
    """

    class Slugs(models.TextChoices):
        RFCINDEX = "rfcindex", "RFC Index"

    slug = models.CharField(max_length=40, blank=False, choices=Slugs, unique=True)
    dirty_time = models.DateTimeField(null=True, blank=True)
    processed_time = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name_plural = "dirty bits"


class Notification(models.Model):
    """An in-app notification about a document event.

    A null recipient is a broadcast every authenticated user can see; a set recipient
    targets a single RpcPerson. Read state is tracked per RpcPerson
    (NotificationReadMarker); other users can view notifications but their reads are
    not recorded.
    """

    class EventType(models.TextChoices):
        UNBLOCKED = "unblocked", "document unblocked"
        REPO_NOT_CREATED = "repo_not_created", "document repo not created"

    recipient = models.ForeignKey(
        "RpcPerson",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="notifications",
        help_text="Person to notify; null broadcasts to everyone",
    )
    event_type = models.CharField(max_length=32, choices=EventType.choices)
    rfc_to_be = models.ForeignKey(
        "RfcToBe",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        help_text="Document this notification is about",
    )
    message = models.CharField(max_length=255)
    created = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-created"]
        indexes = [models.Index(fields=["recipient", "-created"])]

    def __str__(self):
        who = self.recipient if self.recipient_id else "everyone"
        return f"{self.get_event_type_display()} for {who}"

    @classmethod
    def emit(cls, event_type, message, *, rfc_to_be=None, recipient=None):
        """Create a notification. recipient=None broadcasts to everyone."""
        return cls.objects.create(
            recipient=recipient,
            event_type=event_type,
            rfc_to_be=rfc_to_be,
            message=message,
        )


class NotificationReadMarker(models.Model):
    """Per-person watermark: notifications created at or before seen_at are read.

    Keyed on RpcPerson to match the recipient dimension, and kept as its own model
    to avoid churning RpcPerson's history.
    """

    person = models.OneToOneField(
        "RpcPerson",
        on_delete=models.CASCADE,
        related_name="notification_read_marker",
    )
    seen_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"{self.person} read up to {self.seen_at}"
