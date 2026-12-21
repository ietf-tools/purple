# Copyright The IETF Trust 2026, All Rights Reserved
"""Per-person work statistics for the team member page."""

import datetime

from django.db import models

from ..models import Assignment, ClusterMember, DispositionName, Label, RfcToBe

# Roles counted on published documents, in workflow order. The editor rows are
# split so each document counts once: "combined" is a document on which the
# person completed both the first and the second edit.
FIRST_EDITOR_ONLY = "first_editor"
SECOND_EDITOR_ONLY = "second_editor"
COMBINED_EDITOR = "combined_editor"
EDITOR_TOTAL = "editor_total"

ROLE_ROWS = (
    ("enqueuer", "Enqueuer"),
    ("formatting", "Formatting"),
    ("ref_checker", "Reference Checker"),
    (FIRST_EDITOR_ONLY, "First Editor"),
    (SECOND_EDITOR_ONLY, "Second Editor"),
    (COMBINED_EDITOR, "Combined Editor"),
    (EDITOR_TOTAL, "First + Second + Combined"),
    ("final_review_editor", "Final Review Editor"),
    ("publisher", "Publisher"),
)


# Roles shared on their own; the editor roles are shared together, split as above.
SINGLE_ROLES = (
    "enqueuer",
    "formatting",
    "ref_checker",
    "final_review_editor",
    "publisher",
)


def _done_assignments():
    """Return completed assignments, annotated with when they were first done."""
    HistoricalAssignment = Assignment.history.model
    return Assignment.objects.filter(state=Assignment.State.DONE).annotate(
        completed_at=models.Subquery(
            HistoricalAssignment.objects.filter(
                id=models.OuterRef("id"), state=Assignment.State.DONE
            )
            .order_by("history_date")
            .values("history_date")[:1]
        )
    )


def _in_range(field: str, start: datetime.date | None, end: datetime.date | None):
    """Return a filter for ``field`` on or after ``start`` and on or before ``end``."""
    q = models.Q()
    if start is not None:
        q &= models.Q(**{f"{field}__date__gte": start})
    if end is not None:
        q &= models.Q(**{f"{field}__date__lte": end})
    return q


def _editor_split(doc_roles: dict[int, set[str]]) -> dict[str, set[int]]:
    """Split docs into first-only, second-only and combined editor docs."""
    split = {
        FIRST_EDITOR_ONLY: set(),
        SECOND_EDITOR_ONLY: set(),
        COMBINED_EDITOR: set(),
    }
    for doc_id, roles in doc_roles.items():
        first = "first_editor" in roles
        second = "second_editor" in roles
        if first and second:
            split[COMBINED_EDITOR].add(doc_id)
        elif first:
            split[FIRST_EDITOR_ONLY].add(doc_id)
        elif second:
            split[SECOND_EDITOR_ONLY].add(doc_id)
    return split


def person_stats(
    person_id: int,
    start: datetime.date | None = None,
    end: datetime.date | None = None,
) -> dict:
    """Return documents and pages a person completed, by role, within a period.

    Enqueuer counts every completed enqueuer assignment, dated by its
    completion. The other roles count published documents, dated by
    publication. ``start`` and ``end`` are inclusive; either may be None for an
    open end. Labels are those in use. Shares compare the person with all
    documents counted the same way that have a completed assignment for the
    same roles, and cover each role the person completed.
    """
    done = _done_assignments().exclude(rfc_to_be__disposition_id="withdrawn")
    published = done.filter(rfc_to_be__disposition_id=DispositionName.PUBLISHED).filter(
        _in_range("rfc_to_be__published_at", start, end)
    )

    # All published docs in the period, by role, for the shares.
    all_roles: dict[int, set[str]] = {}
    mine_roles: dict[int, set[str]] = {}
    for doc_id, role_id, assignee_id in published.values_list(
        "rfc_to_be_id", "role_id", "person_id"
    ):
        all_roles.setdefault(doc_id, set()).add(role_id)
        if assignee_id == person_id:
            mine_roles.setdefault(doc_id, set()).add(role_id)

    all_enqueued: set[int] = set()
    enqueued: set[int] = set()
    for doc_id, assignee_id in (
        done.filter(role_id="enqueuer")
        .filter(_in_range("completed_at", start, end))
        .values_list("rfc_to_be_id", "person_id")
    ):
        all_enqueued.add(doc_id)
        if assignee_id == person_id:
            enqueued.add(doc_id)

    pages = dict(
        RfcToBe.objects.filter(pk__in=set(all_roles) | all_enqueued).values_list(
            "pk", "pages"
        )
    )

    def page_sum(doc_ids: set[int]) -> int:
        return sum(pages.get(pk) or 0 for pk in doc_ids)

    docs_by_row: dict[str, set[int]] = {"enqueuer": enqueued}
    for role in SINGLE_ROLES[1:]:
        docs_by_row[role] = {pk for pk, roles in mine_roles.items() if role in roles}
    docs_by_row.update(_editor_split(mine_roles))
    docs_by_row[EDITOR_TOTAL] = (
        docs_by_row[FIRST_EDITOR_ONLY]
        | docs_by_row[SECOND_EDITOR_ONLY]
        | docs_by_row[COMBINED_EDITOR]
    )
    roles = [
        {
            "key": key,
            "name": name,
            "documents": len(docs_by_row[key]),
            "pages": page_sum(docs_by_row[key]),
        }
        for key, name in ROLE_ROWS
    ]

    unique_published = set(mine_roles)
    unique_docs = unique_published | enqueued
    label_counts = (
        Label.objects.filter(used=True, rfctobe__in=unique_docs)
        .annotate(documents=models.Count("rfctobe", distinct=True))
        .order_by("-documents", "text")
        .values("slug", "text", "color", "documents")
    )
    clustered = (
        RfcToBe.objects.filter(pk__in=unique_docs)
        .filter(
            models.Exists(
                ClusterMember.objects.filter(doc_id=models.OuterRef("draft_id"))
            )
        )
        .count()
    )

    editor_docs = {
        pk for pk, r in all_roles.items() if r & {"first_editor", "second_editor"}
    }
    role_shares = []
    for key, name in ROLE_ROWS:
        if key not in SINGLE_ROLES or not docs_by_row[key]:
            continue
        if key == "enqueuer":
            total = all_enqueued
        else:
            total = {pk for pk, r in all_roles.items() if key in r}
        role_shares.append(
            {
                "key": key,
                "name": name,
                "total_documents": len(total),
                "total_pages": page_sum(total),
                "documents": len(docs_by_row[key]),
                "pages": page_sum(docs_by_row[key]),
            }
        )

    return {
        "start": start,
        "end": end,
        "roles": roles,
        "unique_documents": len(unique_docs),
        "unique_published": len(unique_published),
        "unique_enqueued": len(enqueued),
        "labels": list(label_counts),
        "clustered_documents": clustered,
        "editor_share": {
            "total_documents": len(editor_docs),
            "total_pages": page_sum(editor_docs),
            "parts": [
                {
                    "key": key,
                    "name": name,
                    "documents": len(docs_by_row[key]),
                    "pages": page_sum(docs_by_row[key]),
                }
                for key, name in ROLE_ROWS
                if key in (FIRST_EDITOR_ONLY, SECOND_EDITOR_ONLY, COMBINED_EDITOR)
            ],
        },
        "role_shares": role_shares,
    }
