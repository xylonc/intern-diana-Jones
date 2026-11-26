"""Per-board fetch results: the success signal the seeding gate is built on.

    .venv/bin/python -m unittest tests.test_board_results -v
"""
import unittest
from unittest.mock import MagicMock, patch

from bot.sources.ashby import AshbySource
from bot.sources.base import BoardResult, board_key
from bot.sources.careersgov import CareersGovSource
from bot.sources.greenhouse import GreenhouseSource
from bot.sources.lever import LeverSource
from bot.sources.workday import Tenant, WorkdaySource


def _resp(payload, status=200):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = payload
    r.raise_for_status.side_effect = None if status < 400 else RuntimeError(f"HTTP {status}")
    return r


GH_INTERN = {"id": 1, "title": "Software Intern", "absolute_url": "u",
             "location": {"name": "Singapore"}, "content": ""}
GH_FULLTIME = {"id": 2, "title": "Engineer", "absolute_url": "u",
               "location": {"name": "Singapore"}, "content": ""}


class BoardKeyTest(unittest.TestCase):
    def test_slug_sources_lowercase_and_strip(self):
        for source in ("greenhouse", "lever", "ashby"):
            self.assertEqual(board_key(source, "  Stripe "), "stripe")

    def test_workday_tenant_and_string_agree(self):
        t = Tenant("OCBC", "WD102", "External")
        self.assertEqual(board_key("workday", t), "ocbc/wd102/External")
        self.assertEqual(board_key("workday", "ocbc/wd102/External"), "ocbc/wd102/External")

    def test_workday_malformed_is_empty_not_raised(self):
        self.assertEqual(board_key("workday", "ocbc/wd102"), "")

    def test_careersgov_is_one_feed(self):
        self.assertEqual(board_key("careersgov", "https://anything"), "feed")

    def test_unknown_source_raises(self):
        with self.assertRaises(ValueError):
            board_key("smartrecruiters", "x")


class BoardResultTest(unittest.TestCase):
    def test_empty_board_rejected(self):
        for bad in ("", "   "):
            with self.assertRaises(ValueError):
                BoardResult(bad, ok=True)

    def test_failed_result_is_never_complete_and_carries_no_jobs(self):
        r = BoardResult("x", ok=False, complete=True, jobs=[object()], error="e")
        self.assertFalse(r.complete)
        self.assertEqual(r.jobs, [])


class SlugSourcesTest(unittest.TestCase):
    CASES = [
        (GreenhouseSource, "bot.sources.greenhouse.requests.get", "greenhouse",
         {"jobs": [GH_INTERN, GH_FULLTIME]}, {"jobs": []}),
        (LeverSource, "bot.sources.lever.requests.get", "lever",
         [{"id": "a", "text": "Intern", "hostedUrl": "u",
           "categories": {"commitment": "Intern", "location": "Singapore"}}], []),
        (AshbySource, "bot.sources.ashby.requests.get", "ashby",
         {"jobs": [{"id": "a", "title": "Intern", "jobUrl": "u",
                    "employmentType": "Intern", "location": "Singapore"}]}, {"jobs": []}),
    ]

    def test_every_configured_board_gets_a_result(self):
        for cls, target, source, with_jobs, empty in self.CASES:
            with self.subTest(source=source):
                def get(url, timeout=None):
                    if "dead" in url:
                        return _resp({}, status=404)
                    return _resp(empty if "quiet" in url else with_jobs)

                with patch(target, side_effect=get):
                    src = cls(["Busy", "quiet", "dead"])
                    results = src.fetch_boards()

                self.assertEqual([r.board for r in results], ["busy", "quiet", "dead"])
                busy, quiet, dead = results
                self.assertTrue(busy.ok and busy.complete)
                self.assertEqual(len(busy.jobs), 1)            # intern filter still applied
                self.assertEqual(busy.jobs[0].board, "busy")
                # The case the whole gate exists for: success with nothing in it.
                self.assertTrue(quiet.ok and quiet.complete)
                self.assertEqual(quiet.jobs, [])
                self.assertFalse(dead.ok)
                self.assertEqual(dead.error, f"{source}/dead: RuntimeError")
                self.assertEqual(src.errors, [f"{source}/dead: RuntimeError"])

    def test_unbuildable_board_is_an_error_not_a_crash(self):
        with patch("bot.sources.greenhouse.requests.get",
                   return_value=_resp({"jobs": [GH_INTERN]})):
            src = GreenhouseSource(["   ", "good"])
            results = src.fetch_boards()
        self.assertEqual([r.board for r in results], ["good"])
        self.assertEqual(len(src.errors), 1)
        self.assertIn("ValueError", src.errors[0])

    def test_flat_fetch_still_matches_old_behaviour(self):
        with patch("bot.sources.greenhouse.requests.get",
                   return_value=_resp({"jobs": [GH_INTERN, GH_FULLTIME]})):
            jobs = GreenhouseSource(["a", "b"]).fetch()
        self.assertEqual(len(jobs), 2)


class CareersGovBoardTest(unittest.TestCase):
    def test_ok_feed(self):
        with patch("bot.sources.careersgov.requests.get", return_value=_resp([])):
            (r,) = CareersGovSource("http://x").fetch_boards()
        self.assertEqual((r.board, r.ok, r.complete), ("feed", True, True))

    def test_failed_feed(self):
        with patch("bot.sources.careersgov.requests.get", return_value=_resp({"not": "a list"})):
            src = CareersGovSource("http://x")
            (r,) = src.fetch_boards()
        self.assertFalse(r.ok)
        self.assertEqual(src.errors, ["careersgov: body is not a JSON list"])


class WorkdayCompletenessTest(unittest.TestCase):
    T = Tenant("acme", "wd1", "Ext")

    def _run(self, details, postings=None):
        postings = postings if postings is not None else [
            {"externalPath": p, "title": "Data Intern"} for p in details]
        session = MagicMock()
        session.post.return_value = _resp({"jobPostings": postings, "total": len(postings)})

        def get(url, headers=None, timeout=None):
            outcome = details[url.split("Ext", 1)[1]]
            if isinstance(outcome, Exception):
                raise outcome
            return _resp(outcome)

        session.get.side_effect = get
        with patch("bot.sources.workday.requests.Session", return_value=session):
            (r,) = WorkdaySource([self.T]).fetch_boards()
        return r

    @staticmethod
    def _detail(title="Data Intern"):
        return {"jobPostingInfo": {"title": title, "location": "Singapore"}}

    def test_clean_fetch_is_complete(self):
        r = self._run({"/job/1": self._detail()})
        self.assertEqual((r.board, r.ok, r.complete), ("acme/wd1/Ext", True, True))
        self.assertEqual(len(r.jobs), 1)

    def test_transient_detail_failure_is_incomplete(self):
        r = self._run({"/job/1": self._detail(), "/job/2": TimeoutError("slow")})
        self.assertTrue(r.ok)
        self.assertFalse(r.complete)
        self.assertEqual(len(r.jobs), 1)

    def test_deterministic_bad_posting_does_not_block_completeness(self):
        r = self._run({"/job/1": self._detail(), "/job/2": {"no": "jobPostingInfo"}})
        self.assertTrue(r.ok and r.complete)

    def test_our_page_cap_is_incomplete(self):
        # Every page full and total never reached: only OUR cap stops paging, so
        # postings past it were never read.
        postings = [{"externalPath": f"/job/{i}", "title": "Engineer"} for i in range(20)]
        session = MagicMock()
        session.post.return_value = _resp({"jobPostings": postings, "total": 5000})
        with patch("bot.sources.workday.requests.Session", return_value=session):
            (r,) = WorkdaySource([self.T], max_pages=5).fetch_boards()
        self.assertTrue(r.ok)
        self.assertFalse(r.complete)
        self.assertEqual(session.post.call_count, 5)


class MigrationKeyConsistencyTest(unittest.TestCase):
    """The migration keys config with board_key(); ticks key with BoardResult.board.
    If these ever differ, a seeded board looks unseeded."""

    def test_configured_key_equals_result_board(self):
        configured = {
            "greenhouse": (GreenhouseSource, "bot.sources.greenhouse.requests.get",
                           ["Stripe", "adyen"], {"jobs": []}),
            "lever": (LeverSource, "bot.sources.lever.requests.get", ["Nium"], []),
            "ashby": (AshbySource, "bot.sources.ashby.requests.get", ["AirWallex"], {"jobs": []}),
        }
        for source, (cls, target, boards, payload) in configured.items():
            with patch(target, return_value=_resp(payload)):
                results = cls(boards).fetch_boards()
            self.assertEqual([r.board for r in results],
                             [board_key(source, b) for b in boards], source)

        tenants = [Tenant("OCBC", "wd102", "External")]
        session = MagicMock()
        session.post.return_value = _resp({"jobPostings": [], "total": 0})
        with patch("bot.sources.workday.requests.Session", return_value=session):
            (r,) = WorkdaySource(tenants).fetch_boards()
        self.assertEqual(r.board, board_key("workday", tenants[0]))
        self.assertEqual(r.board, board_key("workday", "OCBC/wd102/External"))


if __name__ == "__main__":
    unittest.main()
