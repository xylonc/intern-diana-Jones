"""Unit tests for the Careers@Gov source.

Dependency-free (stdlib unittest). Run from the repo root:
    .venv/bin/python -m unittest tests.test_careersgov -v

All HTTP is mocked -- these tests never download the ~10-15 MB live dataset.
"""
import unittest
from unittest.mock import patch

from bot.sources.base import Job
from bot.sources.careersgov import (
    CareersGovSource,
    build_description,
    build_external_id,
    build_job_url,
    looks_like_intern,
    record_to_job,
)
from bot.pipeline import _location_allowed


class BuildJobUrlTest(unittest.TestCase):
    def test_hrp_builds_full_url(self):
        raw = {
            "platform": "hrp",
            "jobId": "17060737",
            "postingNo": "005056a3-d347-1fe1-80df-725f7689c286",
        }
        self.assertEqual(
            build_job_url(raw),
            "https://jobs.careers.gov.sg/jobs/hrp/17060737/"
            "005056a3-d347-1fe1-80df-725f7689c286",
        )

    def test_greenhouse_builds_url_with_gh_jid(self):
        raw = {"platform": "greenhouse", "jobId": "4001978201", "postingNo": ""}
        self.assertEqual(
            build_job_url(raw),
            "https://jobs.careers.gov.sg/jobs/greenhouse/4001978201?gh_jid=4001978201",
        )

    def test_workable_builds_apply_workable_url(self):
        raw = {"platform": "workable", "jobId": "psd-sg", "postingNo": "69C959EF15"}
        self.assertEqual(
            build_job_url(raw), "https://apply.workable.com/j/69C959EF15"
        )

    def test_missing_required_identifiers_return_empty(self):
        # hrp without postingNo
        self.assertEqual(build_job_url({"platform": "hrp", "jobId": "1"}), "")
        # greenhouse without jobId
        self.assertEqual(build_job_url({"platform": "greenhouse", "postingNo": "x"}), "")
        # workable without postingNo
        self.assertEqual(build_job_url({"platform": "workable", "jobId": "psd-sg"}), "")

    def test_unknown_platform_returns_empty(self):
        self.assertEqual(
            build_job_url({"platform": "smartrecruiters", "jobId": "1", "postingNo": "2"}),
            "",
        )
        self.assertEqual(build_job_url({}), "")


class LooksLikeInternTest(unittest.TestCase):
    def test_employment_code_0005_accepted(self):
        self.assertTrue(
            looks_like_intern({"employmentTypeCode": "0005", "jobTitle": "Analyst"})
        )

    def test_employment_type_internship_accepted(self):
        self.assertTrue(looks_like_intern({"employmentType": "Internship"}))
        self.assertTrue(looks_like_intern({"employmentType": "Intern"}))

    def test_title_intern_accepted_even_if_fulltime(self):
        self.assertTrue(
            looks_like_intern(
                {
                    "jobTitle": "Software Engineer Intern",
                    "employmentType": "Full-time",
                    "employmentTypeCode": "0001",
                }
            )
        )

    def test_generic_contract_rejected(self):
        self.assertFalse(
            looks_like_intern(
                {
                    "jobTitle": "Policy Officer",
                    "employmentType": "Contract",
                    "employmentTypeCode": "0002",
                }
            )
        )

    def test_lecturer_supervising_interns_rejected(self):
        # Title and type are not intern-related; description mentions internships
        # but we deliberately do NOT scan the description.
        raw = {
            "jobTitle": "Senior Lecturer",
            "employmentType": "Full-time",
            "employmentTypeCode": "0001",
            "jobDescription": "Supervise students and run the internship programme.",
        }
        self.assertFalse(looks_like_intern(raw))

    def test_intern_substring_in_word_not_matched(self):
        # "International" contains "intern" but not as a whole word.
        self.assertFalse(
            looks_like_intern(
                {"jobTitle": "International Relations Officer", "employmentType": "Full-time"}
            )
        )


class NormalisationTest(unittest.TestCase):
    def test_null_description_fields_do_not_crash(self):
        raw = {
            "jobDescription": None,
            "jobResponsibilities": None,
            "jobRequirements": None,
        }
        self.assertEqual(build_description(raw), "")

    def test_html_removed_from_description(self):
        raw = {
            "jobDescription": "&lt;p&gt;Build <b>things</b>&lt;/p&gt;",
            "jobResponsibilities": "<ul><li>Ship  code</li></ul>",
            "jobRequirements": None,
        }
        desc = build_description(raw)
        self.assertNotIn("<", desc)
        self.assertNotIn("&lt;", desc)
        self.assertIn("Build", desc)
        self.assertIn("things", desc)
        self.assertIn("Ship code", desc)  # whitespace collapsed

    def test_external_id_format(self):
        raw = {
            "platform": "hrp",
            "jobId": "17060737",
            "postingNo": "005056a3-d347-1fe1-80df-725f7689c286",
        }
        self.assertEqual(
            build_external_id(raw),
            "hrp:17060737:005056a3-d347-1fe1-80df-725f7689c286",
        )
        # empty postingNo (greenhouse) keeps the trailing separator
        self.assertEqual(
            build_external_id({"platform": "greenhouse", "jobId": "4001978201"}),
            "greenhouse:4001978201:",
        )

    def test_missing_title_skips_record(self):
        raw = {"platform": "hrp", "jobId": "1", "postingNo": "2", "jobTitle": ""}
        self.assertIsNone(record_to_job(raw))

    def test_missing_valid_url_skips_record(self):
        raw = {"platform": "unknown", "jobId": "1", "jobTitle": "Intern"}
        self.assertIsNone(record_to_job(raw))

    def test_valid_record_maps_to_job(self):
        raw = {
            "platform": "hrp",
            "jobId": "17060737",
            "postingNo": "abc",
            "jobTitle": "Data Science Intern",
            "agency": "GovTech",
            "employmentType": "Internship",
            "jobDescription": "Do data.",
        }
        job = record_to_job(raw)
        self.assertIsInstance(job, Job)
        self.assertEqual(job.source, "careersgov")
        self.assertEqual(job.title, "Data Science Intern")
        self.assertEqual(job.company, "GovTech")
        self.assertEqual(job.external_id, "hrp:17060737:abc")
        self.assertEqual(job.url, "https://jobs.careers.gov.sg/jobs/hrp/17060737/abc")


class LocationRoutingTest(unittest.TestCase):
    def test_careersgov_empty_location_retained(self):
        job = Job(source="careersgov", external_id="x", title="Intern", location="")
        self.assertTrue(_location_allowed(job))

    def test_greenhouse_empty_location_rejected(self):
        job = Job(source="greenhouse", external_id="x", title="Intern", location="")
        self.assertFalse(_location_allowed(job))

    def test_lever_london_rejected(self):
        job = Job(source="lever", external_id="x", title="Intern", location="London")
        self.assertFalse(_location_allowed(job))

    def test_ashby_singapore_retained(self):
        job = Job(source="ashby", external_id="x", title="Intern", location="Singapore")
        self.assertTrue(_location_allowed(job))

    def test_existing_sources_still_use_singapore_filter(self):
        for src in ("greenhouse", "lever", "ashby"):
            self.assertTrue(
                _location_allowed(
                    Job(source=src, external_id="x", title="I", location="Singapore, SG")
                )
            )
            self.assertFalse(
                _location_allowed(
                    Job(source=src, external_id="x", title="I", location="Remote - US")
                )
            )


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class FetchTest(unittest.TestCase):
    def test_fetch_filters_and_normalises(self):
        payload = [
            {  # kept: intern + valid hrp url
                "platform": "hrp",
                "jobId": "1",
                "postingNo": "u1",
                "jobTitle": "Backend Intern",
                "agency": "GovTech",
                "employmentType": "Internship",
            },
            {  # dropped: not intern-like
                "platform": "hrp",
                "jobId": "2",
                "postingNo": "u2",
                "jobTitle": "Director",
                "employmentType": "Full-time",
            },
            {  # candidate but dropped: no buildable url (missing postingNo for hrp)
                "platform": "hrp",
                "jobId": "3",
                "jobTitle": "Research Intern",
                "employmentType": "Internship",
            },
        ]
        with patch("bot.sources.careersgov.requests.get", return_value=_FakeResponse(payload)):
            jobs = CareersGovSource("http://example/test.json").fetch()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].title, "Backend Intern")
        self.assertEqual(jobs[0].source, "careersgov")

    def test_non_list_body_returns_empty(self):
        with patch(
            "bot.sources.careersgov.requests.get",
            return_value=_FakeResponse({"jobs": []}),
        ):
            self.assertEqual(CareersGovSource("http://example/test.json").fetch(), [])

    def test_request_error_returns_empty(self):
        with patch(
            "bot.sources.careersgov.requests.get",
            side_effect=RuntimeError("boom"),
        ):
            self.assertEqual(CareersGovSource("http://example/test.json").fetch(), [])


if __name__ == "__main__":
    unittest.main()
