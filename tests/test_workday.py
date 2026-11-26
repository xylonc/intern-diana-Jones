"""Unit tests for the Workday source.

Dependency-free (stdlib unittest). Run from the repo root:
    .venv/bin/python -m unittest tests.test_workday -v

All HTTP is mocked -- these tests never hit a live Workday tenant. The payload
shapes below are trimmed copies of real responses captured by verify_workday.py.
"""
import unittest
from unittest.mock import patch

from bot.pipeline import _location_allowed
from bot.sources.workday import (
    MAX_PAGES,
    PAGE_LIMIT,
    Tenant,
    WorkdaySource,
    build_location,
    detail_to_job,
    looks_like_intern,
    parse_tenants,
)

TENANT = Tenant("uobgroup", "wd3", "UOBExternal")


def _posting(path: str, title: str, locations: str = "Somewhere") -> dict:
    return {"title": title, "externalPath": path, "locationsText": locations,
            "postedOn": "Posted Today", "bulletFields": ["JR1"]}


def _detail(title: str, location: str, country: str | None = "Singapore",
            description: str = "<p>Do things</p>", extras=None) -> dict:
    info = {
        "id": "8dc19f61b62b100102a6388df25f0000",
        "title": title,
        "jobDescription": description,
        "location": location,
        "timeType": "Full time",
        "jobReqId": "JR91830",
        "postedOn": "Posted 2 Days Ago",
    }
    if country is not None:
        info["country"] = {"descriptor": country, "id": "809387", "alpha2Code": "SG"}
    if extras is not None:
        info["additionalLocations"] = extras
    return {"jobPostingInfo": info, "userAuthenticated": False}


class _FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


class _FakeSession:
    """Serves paged listings and keyed detail payloads, recording every call."""

    def __init__(self, postings: list[dict], details: dict[str, dict],
                 total: int | None = None):
        self.postings = postings
        self.details = details
        self.total = len(postings) if total is None else total
        self.post_offsets: list[int] = []
        self.detail_paths: list[str] = []

    def post(self, url, json=None, headers=None, timeout=None):
        offset = json["offset"]
        self.post_offsets.append(offset)
        # Mirrors the server's hard cap: a limit above 20 is never sent.
        assert json["limit"] == PAGE_LIMIT
        batch = self.postings[offset:offset + json["limit"]]
        return _FakeResponse({"jobPostings": batch, "total": self.total})

    def get(self, url, headers=None, timeout=None):
        path = url.split(TENANT.site, 1)[1]
        self.detail_paths.append(path)
        if path not in self.details:
            return _FakeResponse({}, status=404)
        return _FakeResponse(self.details[path])


def _run(source: WorkdaySource, session: _FakeSession):
    with patch("bot.sources.workday.requests.Session", return_value=session):
        return source.fetch()


class LooksLikeInternTest(unittest.TestCase):
    def test_title_intern_accepted(self):
        self.assertTrue(looks_like_intern("Group Business Technology Intern"))
        self.assertTrue(looks_like_intern("Internship Program, 2027"))
        self.assertTrue(looks_like_intern("SUMMER INTERN"))

    def test_intern_substring_in_word_not_matched(self):
        self.assertFalse(looks_like_intern("International Relations Officer"))
        self.assertFalse(looks_like_intern("Internal Audit Manager"))

    def test_non_intern_rejected(self):
        self.assertFalse(looks_like_intern("VP, Senior Team Head"))
        self.assertFalse(looks_like_intern(""))
        self.assertFalse(looks_like_intern(None))


class BuildLocationTest(unittest.TestCase):
    def test_uob_case_country_rescues_missing_singapore(self):
        # Real UOB shape: location names a region, never the country.
        loc = build_location(_detail("Intern", "Central Region (City Area)")["jobPostingInfo"])
        self.assertIn("singapore", loc.lower())
        self.assertIn("Central Region (City Area)", loc)

    def test_ocbc_case_substring_rescues_missing_country(self):
        # Real OCBC shape: country key absent entirely.
        info = _detail("Intern", "OCBC Singapore", country=None)["jobPostingInfo"]
        self.assertNotIn("country", info)
        self.assertIn("singapore", build_location(info).lower())

    def test_non_sg_location_left_alone(self):
        info = _detail("Intern", "Vancouver, Canada", country="Canada")["jobPostingInfo"]
        self.assertEqual(build_location(info), "Vancouver, Canada")

    def test_additional_locations_included(self):
        info = _detail("Intern", "Arlington, Virginia", country="United States of America",
                       extras=["Boston, Massachusetts", "Purchase, New York"])["jobPostingInfo"]
        loc = build_location(info)
        self.assertIn("Arlington, Virginia", loc)
        self.assertIn("Boston, Massachusetts", loc)
        self.assertIn("Purchase, New York", loc)

    def test_singapore_in_additional_locations_counts(self):
        info = _detail("Intern", "Kuala Lumpur", country="Malaysia",
                       extras=["Singapore"])["jobPostingInfo"]
        self.assertIn("singapore", build_location(info).lower())

    def test_missing_everything_does_not_crash(self):
        self.assertEqual(build_location({}), "")


class DetailToJobTest(unittest.TestCase):
    def test_external_id_is_external_path_not_opaque_id(self):
        posting = _posting("/job/SG/Intern_JR1", "Intern")
        job = detail_to_job(TENANT, posting, _detail("Intern", "OCBC Singapore"))
        self.assertEqual(job.external_id, "/job/SG/Intern_JR1")
        self.assertNotEqual(job.external_id, "8dc19f61b62b100102a6388df25f0000")

    def test_public_url_uses_en_us_not_cxs(self):
        posting = _posting("/job/SG/Intern_JR1", "Intern")
        job = detail_to_job(TENANT, posting, _detail("Intern", "OCBC Singapore"))
        self.assertEqual(
            job.url,
            "https://uobgroup.wd3.myworkdayjobs.com/en-US/UOBExternal/job/SG/Intern_JR1",
        )
        self.assertNotIn("/wday/cxs/", job.url)

    def test_description_html_is_cleaned(self):
        posting = _posting("/job/SG/Intern_JR1", "Intern")
        payload = _detail("Intern", "OCBC Singapore",
                          description="<p>Build <b>things</b></p><br />Ship  code")
        job = detail_to_job(TENANT, posting, payload)
        self.assertNotIn("<", job.description)
        self.assertIn("Build", job.description)
        self.assertIn("Ship code", job.description)   # whitespace collapsed

    def test_raw_keeps_opaque_id_and_req_id(self):
        posting = _posting("/job/SG/Intern_JR1", "Intern")
        job = detail_to_job(TENANT, posting, _detail("Intern", "OCBC Singapore"))
        self.assertEqual(job.raw["jobPostingId"], "8dc19f61b62b100102a6388df25f0000")
        self.assertEqual(job.raw["jobReqId"], "JR91830")

    def test_missing_job_posting_info_returns_none(self):
        posting = _posting("/job/SG/Intern_JR1", "Intern")
        self.assertIsNone(detail_to_job(TENANT, posting, {}))
        self.assertIsNone(detail_to_job(TENANT, posting, {"jobPostingInfo": "nope"}))

    def test_missing_title_returns_none(self):
        posting = {"externalPath": "/job/SG/x", "title": ""}
        self.assertIsNone(detail_to_job(TENANT, posting, _detail("", "Singapore")))


class PagingTest(unittest.TestCase):
    def test_stops_on_short_page(self):
        postings = [_posting(f"/job/p{i}", f"Role {i}") for i in range(25)]
        session = _FakeSession(postings, {})
        _run(WorkdaySource([TENANT]), session)
        # 25 postings -> a full page of 20 then a short page of 5, then stop.
        self.assertEqual(session.post_offsets, [0, 20])

    def test_stops_when_collected_reaches_total(self):
        # Exactly 40 postings: page 2 is full, so only `total` can stop the loop.
        postings = [_posting(f"/job/p{i}", f"Role {i}") for i in range(40)]
        session = _FakeSession(postings, {})
        _run(WorkdaySource([TENANT]), session)
        self.assertEqual(session.post_offsets, [0, 20])

    def test_empty_board_makes_one_request(self):
        session = _FakeSession([], {})
        jobs = _run(WorkdaySource([TENANT]), session)
        self.assertEqual(jobs, [])
        self.assertEqual(session.post_offsets, [0])

    def test_page_cap_bounds_a_runaway_tenant(self):
        # total lies (never reached) and every page is full -> only MAX_PAGES stops it.
        postings = [_posting(f"/job/p{i}", f"Role {i}")
                    for i in range(PAGE_LIMIT * (MAX_PAGES + 20))]
        session = _FakeSession(postings, {}, total=10**6)
        _run(WorkdaySource([TENANT]), session)
        self.assertEqual(len(session.post_offsets), MAX_PAGES)


class FetchTest(unittest.TestCase):
    def test_full_time_time_type_does_not_defeat_title_detection(self):
        # The real trap: Workday labels internships "Full time".
        postings = [_posting("/job/SG/Intern_JR1", "Group Business Technology Intern")]
        details = {"/job/SG/Intern_JR1": _detail("Group Business Technology Intern",
                                                 "Central Region (City Area)")}
        jobs = _run(WorkdaySource([TENANT]), _FakeSession(postings, details))
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].employment_type, "Full time")
        self.assertTrue(_location_allowed(jobs[0]))

    def test_only_intern_titles_get_a_detail_request(self):
        postings = [
            _posting("/job/SG/Intern_JR1", "Data Intern"),
            _posting("/job/SG/VP_JR2", "VP, Senior Team Head"),
            _posting("/job/SG/Intl_JR3", "International Relations Officer"),
        ]
        details = {"/job/SG/Intern_JR1": _detail("Data Intern", "OCBC Singapore")}
        session = _FakeSession(postings, details)
        jobs = _run(WorkdaySource([TENANT]), session)
        self.assertEqual(session.detail_paths, ["/job/SG/Intern_JR1"])
        self.assertEqual(len(jobs), 1)

    def test_known_external_ids_skip_the_detail_fetch_and_the_result(self):
        postings = [
            _posting("/job/SG/Intern_JR1", "Data Intern"),
            _posting("/job/SG/Intern_JR2", "Backend Intern"),
        ]
        details = {
            "/job/SG/Intern_JR1": _detail("Data Intern", "OCBC Singapore"),
            "/job/SG/Intern_JR2": _detail("Backend Intern", "OCBC Singapore"),
        }
        session = _FakeSession(postings, details)
        jobs = _run(WorkdaySource([TENANT], {"/job/SG/Intern_JR1"}), session)
        self.assertEqual(session.detail_paths, ["/job/SG/Intern_JR2"])
        self.assertEqual([j.external_id for j in jobs], ["/job/SG/Intern_JR2"])

    def test_empty_known_set_fetches_everything(self):
        # seed() and verify_workday.py depend on this staying true.
        postings = [_posting("/job/SG/Intern_JR1", "Data Intern")]
        details = {"/job/SG/Intern_JR1": _detail("Data Intern", "OCBC Singapore")}
        for known in (None, set()):
            session = _FakeSession(postings, details)
            jobs = _run(WorkdaySource([TENANT], known), session)
            self.assertEqual(len(jobs), 1, known)
            self.assertEqual(session.detail_paths, ["/job/SG/Intern_JR1"], known)

    def test_non_sg_job_is_dropped_by_the_pipeline_gate(self):
        postings = [_posting("/job/CA/Intern_JR9", "Associate Consultant Intern")]
        details = {"/job/CA/Intern_JR9": _detail("Associate Consultant Intern",
                                                 "Vancouver, Canada", country="Canada")}
        jobs = _run(WorkdaySource([TENANT]), _FakeSession(postings, details))
        self.assertEqual(len(jobs), 1)             # source returns it
        self.assertFalse(_location_allowed(jobs[0]))   # pipeline drops it

    def test_one_failed_detail_does_not_sink_the_tenant(self):
        postings = [
            _posting("/job/SG/Intern_JR1", "Data Intern"),      # detail 404s
            _posting("/job/SG/Intern_JR2", "Backend Intern"),
        ]
        details = {"/job/SG/Intern_JR2": _detail("Backend Intern", "OCBC Singapore")}
        jobs = _run(WorkdaySource([TENANT]), _FakeSession(postings, details))
        self.assertEqual([j.external_id for j in jobs], ["/job/SG/Intern_JR2"])

    def test_one_dead_tenant_does_not_sink_the_others(self):
        dead = Tenant("nosuch", "wd3", "Nope")
        postings = [_posting("/job/SG/Intern_JR1", "Data Intern")]
        details = {"/job/SG/Intern_JR1": _detail("Data Intern", "OCBC Singapore")}
        session = _FakeSession(postings, details)
        real_post = session.post

        def post(url, **kwargs):
            if "nosuch" in url:
                raise RuntimeError("boom")
            return real_post(url, **kwargs)

        session.post = post
        source = WorkdaySource([dead, TENANT])
        jobs = _run(source, session)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(source.errors, ["workday/nosuch: RuntimeError"])


class ParseTenantsTest(unittest.TestCase):
    def test_shipped_file_has_wd3_commented_out(self):
        import os
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "workday.txt")
        names = [t.name for t in parse_tenants(path)]
        self.assertEqual(names, ["mastercard/wd1/Campus", "ocbc/wd102/External"])

    def _write(self, text: str) -> str:
        import tempfile
        fh = tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8")
        fh.write(text)
        fh.close()
        self.addCleanup(lambda: __import__("os").unlink(fh.name))
        return fh.name

    def test_comments_and_blanks_ignored(self):
        path = self._write("# a comment\n\nocbc/wd102/External  # trailing\n")
        self.assertEqual(parse_tenants(path), [Tenant("ocbc", "wd102", "External")])

    def test_malformed_lines_skipped_not_fatal(self):
        path = self._write("garbage\nocbc/wd102\ngxs//GXS\nuobgroup/wd3/UOBExternal\n")
        self.assertEqual(parse_tenants(path), [Tenant("uobgroup", "wd3", "UOBExternal")])

    def test_missing_file_returns_empty(self):
        self.assertEqual(parse_tenants("/nonexistent/workday.txt"), [])


if __name__ == "__main__":
    unittest.main()
