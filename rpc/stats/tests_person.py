# Copyright The IETF Trust 2026, All Rights Reserved
"""Tests for rpc.stats.person and the person stats endpoint."""

import datetime

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from ..factories import (
    ClusterFactory,
    DispositionNameFactory,
    LabelFactory,
    RfcToBeFactory,
    RpcPersonFactory,
)
from ..models import ClusterMember
from .person import person_stats
from .test_helpers import dt, make_assignment


def done(rfc, role, person, when):
    """Create an assignment of ``person`` completed at ``when``."""
    return make_assignment(
        rfc,
        role,
        [(when - datetime.timedelta(days=7), "assigned"), (when, "done")],
        person=person,
    )


class PersonStatsTests(TestCase):
    def setUp(self):
        self.me = RpcPersonFactory()
        self.other = RpcPersonFactory()
        published = DispositionNameFactory(slug="published")
        in_progress = DispositionNameFactory(slug="in_progress")

        def doc(pages, published_at=None):
            return RfcToBeFactory(
                disposition=published if published_at else in_progress,
                published_at=published_at,
                pages=pages,
            )

        # d1: I did the first edit, the other person the second.
        self.d1 = doc(10, dt(2026, 3, 1))
        done(self.d1, "first_editor", self.me, dt(2026, 2, 1))
        done(self.d1, "second_editor", self.other, dt(2026, 2, 10))
        # d2: I did both edits and published it.
        self.d2 = doc(20, dt(2026, 4, 1))
        done(self.d2, "first_editor", self.me, dt(2026, 3, 1))
        done(self.d2, "second_editor", self.me, dt(2026, 3, 10))
        done(self.d2, "publisher", self.me, dt(2026, 4, 1))
        # d3: all done by the other person.
        self.d3 = doc(30, dt(2026, 5, 1))
        done(self.d3, "first_editor", self.other, dt(2026, 4, 1))
        done(self.d3, "second_editor", self.other, dt(2026, 4, 10))
        done(self.d3, "publisher", self.other, dt(2026, 5, 1))
        # d4: my second edit, published the year before.
        self.d4 = doc(40, dt(2025, 6, 1))
        done(self.d4, "second_editor", self.me, dt(2025, 5, 1))
        # d5: my first edit, not published yet.
        self.d5 = doc(50)
        done(self.d5, "first_editor", self.me, dt(2026, 6, 1))
        # d6: I enqueued it; not published.
        self.d6 = doc(5)
        done(self.d6, "enqueuer", self.me, dt(2026, 2, 1))
        # d7: my withdrawn second edit.
        self.d7 = doc(60, dt(2026, 6, 1))
        make_assignment(
            self.d7,
            "second_editor",
            [(dt(2026, 5, 1), "assigned"), (dt(2026, 5, 2), "withdrawn")],
            person=self.me,
        )

        github = LabelFactory(slug="github", used=True)
        retired = LabelFactory(slug="xfer", used=False)
        self.d1.labels.add(github, retired)
        self.d6.labels.add(github)
        ClusterMember.objects.create(cluster=ClusterFactory(), doc=self.d2.draft)

    def test_roles_in_period(self):
        stats = person_stats(self.me.pk, datetime.date(2026, 1, 1), None)
        roles = {r["key"]: (r["documents"], r["pages"]) for r in stats["roles"]}
        assert roles == {
            "enqueuer": (1, 5),
            "formatting": (0, 0),
            "ref_checker": (0, 0),
            "first_editor": (1, 10),
            "second_editor": (0, 0),
            "combined_editor": (1, 20),
            "editor_total": (2, 30),
            "final_review_editor": (0, 0),
            "publisher": (1, 20),
        }
        assert stats["unique_documents"] == 3  # d1, d2, d6
        assert stats["unique_published"] == 2
        assert stats["unique_enqueued"] == 1
        assert [(lab["slug"], lab["documents"]) for lab in stats["labels"]] == [
            ("github", 2)
        ]
        assert stats["clustered_documents"] == 1

    def test_shares(self):
        stats = person_stats(
            self.me.pk, datetime.date(2026, 1, 1), datetime.date(2026, 12, 31)
        )
        editor = stats["editor_share"]
        assert (editor["total_documents"], editor["total_pages"]) == (3, 60)
        parts = {p["key"]: p["documents"] for p in editor["parts"]}
        assert parts == {"first_editor": 1, "second_editor": 0, "combined_editor": 1}
        # One share per role I completed outside the editor split.
        shares = {
            r["key"]: (
                r["documents"],
                r["pages"],
                r["total_documents"],
                r["total_pages"],
            )
            for r in stats["role_shares"]
        }
        assert shares == {
            "enqueuer": (1, 5, 1, 5),
            "publisher": (1, 20, 2, 50),  # d2 of d2, d3
        }

    def test_enqueuer_share_counts_unpublished_docs(self):
        done(self.d5, "enqueuer", self.other, dt(2026, 3, 1))
        stats = person_stats(self.me.pk, datetime.date(2026, 1, 1), None)
        enqueuer = next(r for r in stats["role_shares"] if r["key"] == "enqueuer")
        assert (enqueuer["documents"], enqueuer["total_documents"]) == (1, 2)
        assert (enqueuer["pages"], enqueuer["total_pages"]) == (5, 55)

    def test_period_bounds_are_inclusive(self):
        stats = person_stats(
            self.me.pk, datetime.date(2026, 3, 1), datetime.date(2026, 3, 1)
        )
        roles = {r["key"]: r["documents"] for r in stats["roles"]}
        assert roles["first_editor"] == 1  # d1, published on Mar 1
        assert roles["combined_editor"] == 0

    def test_open_period_includes_everything(self):
        stats = person_stats(self.me.pk)
        roles = {r["key"]: r["documents"] for r in stats["roles"]}
        assert roles["second_editor"] == 1  # d4, published in 2025
        assert roles["editor_total"] == 3


class PersonStatsEndpointTests(TestCase):
    def setUp(self):
        self.person = RpcPersonFactory()
        self.url = reverse("rpcperson-stats", kwargs={"pk": self.person.pk})
        self.user = get_user_model().objects.create_user(
            username="stats-user", password="pw", name="Stats User"
        )

    def test_requires_login(self):
        resp = self.client.get(self.url)
        assert resp.status_code in (401, 403), resp.content

    def test_returns_stats(self):
        self.client.force_login(self.user)
        resp = self.client.get(self.url, {"start": "2026-01-01", "end": "2026-12-31"})
        assert resp.status_code == 200, resp.content
        body = resp.json()
        assert body["start"] == "2026-01-01"
        assert len(body["roles"]) == 9

    def test_rejects_start_after_end(self):
        self.client.force_login(self.user)
        resp = self.client.get(self.url, {"start": "2026-02-01", "end": "2026-01-01"})
        assert resp.status_code == 400, resp.content
