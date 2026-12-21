# Copyright The IETF Trust 2026, All Rights Reserved
from unittest.mock import Mock

import urllib3.exceptions
from django.core.cache import cache
from django.test import TestCase

from .factories import DatatrackerPersonFactory
from .models import DatatrackerPerson
from .rpcapi import DataTrackerUnavailable, datatracker_api


def connection_reset():
    return urllib3.exceptions.ProtocolError(
        "Connection aborted.", ConnectionResetError(104, "Connection reset by peer")
    )


class DatatrackerConnectionErrorTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_datatracker_api_converts_connection_reset(self):
        with self.assertRaises(DataTrackerUnavailable):
            with datatracker_api():
                raise connection_reset()

    def test_person_fetch_converts_connection_reset(self):
        person = DatatrackerPersonFactory()
        rpcapi = Mock()
        rpcapi.get_person_by_id.side_effect = connection_reset()

        with self.assertRaises(DataTrackerUnavailable):
            person._fetch("plain_name", rpcapi=rpcapi)

    def test_warm_cache_ignores_connection_reset(self):
        rpcapi = Mock()
        rpcapi.get_persons.side_effect = connection_reset()

        DatatrackerPerson.warm_cache([1], rpcapi=rpcapi)
