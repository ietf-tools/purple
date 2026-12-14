# Copyright The IETF Trust 2026, All Rights Reserved
from django.test import TestCase
from django.utils import timezone

from .factories import RfcToBeFactory
from .models import BlockingReason, Label, RfcToBe, RfcToBeBlockingReason
from .serializers import (
    MetadataComparisonTableSerializer,
    QueueItemSerializer,
    RfcToBeSerializer,
    _rfctobe_describe_delta,
)


class SerializerTests(TestCase):
    def test_metadata_table_serializer(self):
        INPUT_DATA = {
            "metadata_compare": [
                {
                    "field": "title",
                    "xml_value": (
                        "Applicability of Interfaces to Network Security Functions "
                        "to Network-Based Security Services"
                    ),
                    "db_value": (
                        "Applicability of Interfaces to Network Security Functions "
                        "to Network-Based Security Services"
                    ),
                    "is_match": True,
                },
                {
                    "field": "publication_date",
                    "xml_value": "2025-04-02",
                    "db_value": None,
                    "is_match": False,
                },
                {
                    "field": "authors",
                    "is_match": False,
                    "items": [
                        {
                            "is_match": False,
                            "xml_value": (
                                "J. Jeong (Department of Computer Science and "
                                "Engineering)"
                            ),
                            "db_value": "J. Jeong (Sungkyunkwan University)",
                        },
                        {
                            "is_match": False,
                            "xml_value": "S. Hyun (Department of Computer Engineering)",
                            "db_value": "S. Hyun (Myongji University)",
                        },
                        {
                            "is_match": False,
                            "xml_value": "T. Ahn (KT)",
                            "db_value": "T. Ahn (Korea Telecom)",
                        },
                        {
                            "is_match": True,
                            "xml_value": "S. Hares (Huawei)",
                            "db_value": "S. Hares (Huawei)",
                        },
                        {
                            "is_match": True,
                            "xml_value": "D. Lopez (Telefonica I+D)",
                            "db_value": "D. Lopez (Telefonica I+D)",
                        },
                    ],
                },
            ],
        }
        EXPECTED_OUTPUT = {
            "metadata_compare": [
                {
                    "row_name": "title",
                    "row_name_list_depth": 0,
                    "row_value": {
                        "left_value": (
                            "Applicability of Interfaces to Network Security Functions "
                            "to Network-Based Security Services"
                        ),
                        "right_value": (
                            "Applicability of Interfaces to Network Security Functions "
                            "to Network-Based Security Services"
                        ),
                        "is_match": True,
                        "can_auto_fix": False,
                        "is_error": False,
                        "detail": "",
                    },
                },
                {
                    "row_name": "publication_date",
                    "row_name_list_depth": 0,
                    "row_value": {
                        "left_value": "",
                        "right_value": "2025-04-02",
                        "is_match": False,
                        "can_auto_fix": False,
                        "is_error": False,
                        "detail": "",
                    },
                },
                {
                    "row_name": "authors",
                    "row_name_list_depth": 0,
                    "row_value": {
                        "left_value": "",
                        "right_value": "",
                        "is_match": False,
                        "can_auto_fix": False,
                        "is_error": False,
                        "detail": "",
                    },
                },
                {
                    "row_name": "",
                    "row_name_list_depth": 1,
                    "row_value": {
                        "left_value": "J. Jeong (Sungkyunkwan University)",
                        "right_value": (
                            "J. Jeong (Department of Computer Science and Engineering)"
                        ),
                        "is_match": False,
                        "can_auto_fix": False,
                        "is_error": False,
                        "detail": "",
                    },
                },
                {
                    "row_name": "",
                    "row_name_list_depth": 1,
                    "row_value": {
                        "left_value": "S. Hyun (Myongji University)",
                        "right_value": "S. Hyun (Department of Computer Engineering)",
                        "is_match": False,
                        "can_auto_fix": False,
                        "is_error": False,
                        "detail": "",
                    },
                },
                {
                    "row_name": "",
                    "row_name_list_depth": 1,
                    "row_value": {
                        "left_value": "T. Ahn (Korea Telecom)",
                        "right_value": "T. Ahn (KT)",
                        "is_match": False,
                        "can_auto_fix": False,
                        "is_error": False,
                        "detail": "",
                    },
                },
                {
                    "row_name": "",
                    "row_name_list_depth": 1,
                    "row_value": {
                        "left_value": "S. Hares (Huawei)",
                        "right_value": "S. Hares (Huawei)",
                        "is_match": True,
                        "can_auto_fix": False,
                        "is_error": False,
                        "detail": "",
                    },
                },
                {
                    "row_name": "",
                    "row_name_list_depth": 1,
                    "row_value": {
                        "left_value": "D. Lopez (Telefonica I+D)",
                        "right_value": "D. Lopez (Telefonica I+D)",
                        "is_match": True,
                        "can_auto_fix": False,
                        "is_error": False,
                        "detail": "",
                    },
                },
            ],
        }
        self.assertEqual(
            dict(MetadataComparisonTableSerializer(INPUT_DATA).data), EXPECTED_OUTPUT
        )


class IsBlockedTests(TestCase):
    def setUp(self):
        self.rfc = RfcToBeFactory()
        self.reason = RfcToBeBlockingReason.objects.create(
            rfc_to_be=self.rfc,
            reason=BlockingReason.objects.get(slug=BlockingReason.LABEL_STREAM_HOLD),
        )

    def _is_blocked(self, serializer_class, prefetched):
        qs = RfcToBe.objects.filter(pk=self.rfc.pk)
        if prefetched:
            qs = qs.with_blocking_reasons()
        return serializer_class(qs.get()).data["is_blocked"]

    def test_open_reason_is_blocked(self):
        for serializer_class in (QueueItemSerializer, RfcToBeSerializer):
            for prefetched in (True, False):
                with self.subTest(serializer=serializer_class, prefetched=prefetched):
                    self.assertTrue(self._is_blocked(serializer_class, prefetched))

    def test_resolved_reason_is_not_blocked(self):
        self.reason.resolved = timezone.now()
        self.reason.save()
        for serializer_class in (QueueItemSerializer, RfcToBeSerializer):
            for prefetched in (True, False):
                with self.subTest(serializer=serializer_class, prefetched=prefetched):
                    self.assertFalse(self._is_blocked(serializer_class, prefetched))


class InitialRevTests(TestCase):
    def test_initial_rev_survives_rev_change(self):
        rfc = RfcToBeFactory(rev="15")
        rfc.rev = "17"
        rfc.save()
        for annotated in (True, False):
            with self.subTest(annotated=annotated):
                qs = RfcToBe.objects.filter(pk=rfc.pk)
                if annotated:
                    qs = qs.with_initial_rev()
                data = RfcToBeSerializer(qs.get()).data
                self.assertEqual(data["rev"], "17")
                self.assertEqual(data["initial_rev"], "15")


class LabelHistoryDescriptionTests(TestCase):
    """Label add/remove in a doc's history renders the label's current text."""

    def _label_delta(self, rfc):
        latest, previous = rfc.history.all()[:2]
        return latest.diff_against(previous)

    def test_shows_current_text_after_rename(self):
        rfc = RfcToBeFactory()
        label = Label.objects.create(slug="demo-hist", text="Old Name")
        rfc.labels.add(label)
        delta = self._label_delta(rfc)
        label.text = "New Name"
        label.save()
        self.assertEqual(
            list(_rfctobe_describe_delta(delta)), ["Label (New Name): Added"]
        )

    def test_falls_back_to_snapshot_for_deleted_label(self):
        rfc = RfcToBeFactory()
        label = Label.objects.create(slug="gone", text="Was Here")
        rfc.labels.add(label)
        delta = self._label_delta(rfc)
        rfc.labels.remove(label)  # release the PROTECT FK before deleting
        label.delete()
        self.assertEqual(
            list(_rfctobe_describe_delta(delta)), ["Label (Was Here): Added"]
        )
