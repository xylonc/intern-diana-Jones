"""Unit tests for the Workday location-skip cache.

Dependency-free (stdlib unittest). Run from the repo root:
    .venv/bin/python -m unittest tests.test_workday_skips -v

No network: the listing/detail endpoints are served by a fake session. Each test
gets its own throwaway SQLite file, so nothing touches the real jobs.db.
"""
import json
import os
import tempfile
import time
import unittest
from unittest.mock import patch

from bot import db, pipeline
from bot.db import get_connection, get_meta, init_db, set_meta
from bot.pipeline import (
    WORKDAY_SKIPPED_KEY,
    WORKDAY_SKIPPED_SINCE_KEY,
    WORKDAY_SKIPPED_TTL_SECONDS,
    _fetch_all,
    _known_workday_ids,
    _load_workday_skips,
)
from bot.sources.workday import Tenant

TENANT = Tenant("mastercard", "wd1", "Campus")

SG_PATH = "/job/SG/Data-Intern_JR1"
NON_SG_PATH = "/job/CA/Consultant-Intern_JR2"


class _Response:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class _Session:
    """Two intern postings: one Singapore, one Canada. Records detail GETs."""

    def __init__(self):
        self.detail_paths: list[str] = []

    def post(self, url, json=None, headers=None, timeout=None):
        if json["offset"]:
            return _Response({"jobPostings": [], "total": 2})
        return _Response({
            "total": 2,
            "jobPostings": [
                {"title": "Data Intern", "externalPath": SG_PATH,
                 "locationsText": "Singapore"},
                {"title": "Consultant Intern", "externalPath": NON_SG_PATH,
                 "locationsText": "Vancouver, Canada"},
            ],
        })

    def get(self, url, headers=None, timeout=None):
        path = url.split(TENANT.site, 1)[1]
        self.detail_paths.append(path)
        singapore = path == SG_PATH
        return _Response({"jobPostingInfo": {
            "id": "opaque", "jobReqId": "JR",
            "title": "Data Intern" if singapore else "Consultant Intern",
            "jobDescription": "<p>work</p>",
            "location": "Singapore" if singapore else "Vancouver, Canada",
            "country": {"descriptor": "Singapore" if singapore else "Canada"},
            "timeType": "Full time",
        }})


class SkipCacheTest(unittest.TestCase):
    def setUp(self):
        handle, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(handle)
        os.unlink(self.db_path)          # let init_db create it
        patcher = patch.object(db, "DB_PATH", self.db_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(lambda: os.path.exists(self.db_path) and os.unlink(self.db_path))
        init_db()

    def _pass(self):
        """One Workday-only fetch pass. Returns (result, session)."""
        session = _Session()
        with patch.object(pipeline, "CAREERSGOV_ENABLED", False), \
             patch.object(pipeline, "WORKDAY_ENABLED", True), \
             patch.object(pipeline, "WORKDAY_REQUEST_DELAY", 0), \
             patch.object(pipeline, "parse_tenants", return_value=[TENANT]), \
             patch("bot.sources.workday.requests.Session", return_value=session):
            result = _fetch_all(only={"workday"})
        return result, session

    def _blob(self) -> set[str]:
        connection = get_connection()
        try:
            return _load_workday_skips(connection)
        finally:
            connection.close()

    def test_dropped_path_is_skipped_on_the_next_run(self):
        first, session1 = self._pass()
        self.assertEqual(sorted(session1.detail_paths), sorted([SG_PATH, NON_SG_PATH]))
        self.assertEqual([j.external_id for j in first.jobs], [SG_PATH])
        self.assertIn(NON_SG_PATH, self._blob())

        _, session2 = self._pass()
        # The Canada intern costs no second request; the SG one is only skipped
        # once it is actually stored, which this test's pipeline never does.
        self.assertNotIn(NON_SG_PATH, session2.detail_paths)
        self.assertEqual(session2.detail_paths, [SG_PATH])

    def test_stored_and_skipped_paths_both_feed_the_known_set(self):
        self._pass()
        connection = get_connection()
        try:
            connection.execute(
                "INSERT INTO jobs(source, external_id, title) VALUES('workday', ?, 'Data Intern')",
                (SG_PATH,),
            )
            connection.commit()
        finally:
            connection.close()
        self.assertEqual(_known_workday_ids(), {SG_PATH, NON_SG_PATH})

        _, session = self._pass()
        self.assertEqual(session.detail_paths, [])      # nothing left to fetch

    def test_ttl_expiry_clears_the_blob_and_restores_the_fetch(self):
        self._pass()
        self.assertIn(NON_SG_PATH, self._blob())

        # Backdate the clear timestamp past the TTL: a relocated req must become
        # visible again rather than staying skipped forever.
        connection = get_connection()
        try:
            stale = int(time.time()) - WORKDAY_SKIPPED_TTL_SECONDS - 1
            set_meta(connection, WORKDAY_SKIPPED_SINCE_KEY, str(stale))
            connection.commit()
        finally:
            connection.close()

        _, session = self._pass()
        self.assertIn(NON_SG_PATH, session.detail_paths)

    def _since(self) -> int:
        connection = get_connection()
        try:
            return int(get_meta(connection, WORKDAY_SKIPPED_SINCE_KEY))
        finally:
            connection.close()

    def test_ttl_window_is_fixed_not_sliding(self):
        self._pass()
        first_since = self._since()
        self._pass()      # appends again; must not push expiry out of reach
        self.assertEqual(self._since(), first_since)

    def test_raw_is_unaffected_by_skipping(self):
        first, _ = self._pass()
        self.assertEqual(first.per_source["workday:mastercard"]["raw"], 2)
        second, session = self._pass()
        # Fewer detail requests, fewer jobs returned -- but the tenant still
        # walked both postings, and raw is the liveness counter.
        self.assertEqual(second.per_source["workday:mastercard"]["raw"], 2)
        self.assertEqual(second.per_source["workday:mastercard"]["fetched"], 1)

    def _seed_blob(self, value):
        connection = get_connection()
        try:
            set_meta(connection, WORKDAY_SKIPPED_KEY, value)
            set_meta(connection, WORKDAY_SKIPPED_SINCE_KEY, str(int(time.time())))
            connection.commit()
        finally:
            connection.close()

    def test_malformed_blob_fetches_everything_rather_than_skipping_everything(self):
        for bad in ("not json", '{"a": 1}', '"a string"', "null", "[1, 2, 3]"):
            with self.subTest(blob=bad):
                self._seed_blob(bad)
                self.assertEqual(self._blob(), set(), bad)
                _, session = self._pass()
                self.assertEqual(sorted(session.detail_paths),
                                 sorted([SG_PATH, NON_SG_PATH]), bad)

    def test_empty_blob_fetches_everything(self):
        self._seed_blob("[]")
        self.assertEqual(self._blob(), set())
        _, session = self._pass()
        self.assertEqual(sorted(session.detail_paths), sorted([SG_PATH, NON_SG_PATH]))

    def test_missing_blob_fetches_everything(self):
        self.assertEqual(self._blob(), set())
        _, session = self._pass()
        self.assertEqual(sorted(session.detail_paths), sorted([SG_PATH, NON_SG_PATH]))

    def test_non_string_entries_are_discarded_not_coerced(self):
        self._seed_blob(json.dumps([NON_SG_PATH, None, 7, ""]))
        self.assertEqual(self._blob(), {NON_SG_PATH})


if __name__ == "__main__":
    unittest.main()
