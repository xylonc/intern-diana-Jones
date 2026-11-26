"""Workday 429 handling, pacing, page cap, and status codes in error strings.

    .venv/bin/python -m unittest tests.test_workday_rate_limit -v

No network and no real waiting: `_sleep` / `_clock` are patched.
"""
import unittest
from unittest.mock import patch

import requests

from bot.sources import workday
from bot.sources.ashby import AshbySource
from bot.sources.careersgov import CareersGovSource
from bot.sources.greenhouse import GreenhouseSource
from bot.sources.lever import LeverSource
from bot.sources.workday import PAGE_LIMIT, Tenant, WorkdaySource


def _http(status: int, payload=None, headers=None) -> requests.Response:
    """A real requests.Response, so raise_for_status() raises a real HTTPError."""
    import json as _json
    r = requests.Response()
    r.status_code = status
    r.reason = "x"
    r.url = "https://example/"
    r._content = _json.dumps(payload if payload is not None else {}).encode()
    r.headers.update(headers or {})
    return r


class _Session:
    """Per-tenant scripted list responses. `script[tenant]` is a list of
    statuses consumed per request (last repeats); 200 serves `pages` of postings."""

    def __init__(self, script: dict[str, list], total: dict[str, int] | None = None,
                 retry_after: str | None = "7"):
        self.script = script
        self.total = total or {}
        self.retry_after = retry_after
        self.calls: list[str] = []

    def _tenant(self, url: str) -> str:
        return url.split("//", 1)[1].split(".", 1)[0]

    def post(self, url, json=None, headers=None, timeout=None):
        t = self._tenant(url)
        self.calls.append(t)
        steps = self.script[t]
        status = steps.pop(0) if len(steps) > 1 else steps[0]
        if status == 429:
            hdr = {"Retry-After": self.retry_after} if self.retry_after is not None else {}
            return _http(429, headers=hdr)
        if status != 200:
            return _http(status)
        total = self.total.get(t, 0)
        offset = json["offset"]
        batch = [{"title": "Engineer", "externalPath": f"/job/{i}"}
                 for i in range(offset, min(offset + PAGE_LIMIT, total))]
        return _http(200, {"jobPostings": batch, "total": total})

    def get(self, url, headers=None, timeout=None):
        raise AssertionError("no intern titles -> no detail fetch expected")


class _Clock:
    def __init__(self):
        self.now = 1000.0
        self.sleeps: list[float] = []

    def clock(self):
        return self.now

    def sleep(self, s):
        self.sleeps.append(s)
        self.now += s


def _fetch(tenants, session, delay=0.0, max_pages=workday.MAX_PAGES):
    clk = _Clock()
    with patch.object(workday, "_sleep", clk.sleep), \
         patch.object(workday, "_clock", clk.clock), \
         patch("bot.sources.workday.requests.Session", return_value=session):
        src = WorkdaySource(tenants, request_delay=delay, max_pages=max_pages)
        results = src.fetch_boards()
    return src, {r.board.split("/")[0]: r for r in results}, clk


A = Tenant("dbs", "wd3", "DBS")
B = Tenant("gxs", "wd3", "GXS")
C = Tenant("ocbc", "wd102", "External")


class RetryAfterTest(unittest.TestCase):
    def test_429_then_success_honours_retry_after(self):
        session = _Session({"dbs": [429, 200]}, total={"dbs": 3})
        src, res, clk = _fetch([A], session)
        self.assertTrue(res["dbs"].ok and res["dbs"].complete)
        self.assertIn(7.0, clk.sleeps)
        self.assertEqual(session.calls, ["dbs", "dbs"])
        self.assertEqual(src.errors, [])

    def test_retry_after_parsing(self):
        for header, expected in [(None, 10.0), ("3600", 60.0), ("soon", 10.0),
                                 ("Wed, 21 Oct 2026 07:28:00 GMT", 10.0), ("2", 2.0)]:
            with self.subTest(header=header):
                session = _Session({"dbs": [429, 200]}, retry_after=header)
                _, _, clk = _fetch([A], session)
                self.assertEqual(clk.sleeps, [expected])

    def test_429_twice_fails_tenant_and_skips_rest_of_host(self):
        session = _Session({"dbs": [429], "gxs": [200], "ocbc": [200]},
                           total={"gxs": 1, "ocbc": 1})
        src, res, _ = _fetch([A, B, C], session)

        self.assertFalse(res["dbs"].ok)
        self.assertFalse(res["dbs"].complete)
        self.assertEqual(res["dbs"].error, "workday/dbs: HTTPError 429")

        self.assertFalse(res["gxs"].ok)          # same wd3 host: skipped, not requested
        self.assertIn("skipped", res["gxs"].error)
        self.assertNotIn("gxs", session.calls)

        self.assertTrue(res["ocbc"].ok)          # other host still fetched
        self.assertEqual(session.calls.count("dbs"), 2)
        self.assertEqual(len(src.errors), 2)
        # Skipped tenants still appear in the breakdown: covered, and failed.
        self.assertEqual(src.breakdown["workday:gxs"]["raw"], 0)

    def test_html_429_is_labelled_a_bot_challenge(self):
        class Challenged(_Session):
            def post(self, url, json=None, headers=None, timeout=None):
                self.calls.append(self._tenant(url))
                return _http(429, headers={"Content-Type": "text/html; charset=UTF-8"})

        src, res, _ = _fetch([A, B], Challenged({}))
        self.assertEqual(res["dbs"].error, "workday/dbs: HTTPError 429 (bot challenge)")
        self.assertIn("bot-challenged", res["gxs"].error)
        self.assertTrue(res["gxs"].error.startswith("workday/gxs: "))

    def test_429_on_detail_fetch_fails_the_tenant(self):
        class DetailLimited(_Session):
            def post(self, url, json=None, headers=None, timeout=None):
                return _http(200, {"jobPostings": [
                    {"title": "Data Intern", "externalPath": "/job/1"}], "total": 1})

            def get(self, url, headers=None, timeout=None):
                return _http(429, headers={"Retry-After": "1"})

        src, res, _ = _fetch([A, B], DetailLimited({}))
        self.assertFalse(res["dbs"].ok)
        self.assertEqual(res["dbs"].jobs, [])
        self.assertIn("skipped", res["gxs"].error)


class PacingTest(unittest.TestCase):
    def test_same_host_requests_are_spaced(self):
        session = _Session({"dbs": [200], "gxs": [200]}, total={"dbs": 1, "gxs": 1})
        _, _, clk = _fetch([A, B], session, delay=1.5)
        self.assertEqual(clk.sleeps, [1.5])

    def test_different_hosts_are_not_spaced(self):
        session = _Session({"dbs": [200], "ocbc": [200]}, total={"dbs": 1, "ocbc": 1})
        _, _, clk = _fetch([A, C], session, delay=1.5)
        self.assertEqual(clk.sleeps, [])

    def test_pages_of_one_tenant_are_spaced(self):
        session = _Session({"dbs": [200]}, total={"dbs": PAGE_LIMIT * 3})
        _, _, clk = _fetch([A], session, delay=1.5)
        self.assertEqual(len(session.calls), 3)
        self.assertEqual(clk.sleeps, [1.5, 1.5])


class PageCapTest(unittest.TestCase):
    def test_ocbc_sized_tenant_is_fetched_in_full(self):
        session = _Session({"ocbc": [200]}, total={"ocbc": 1242})
        src, res, _ = _fetch([C], session)
        self.assertEqual(len(session.calls), 63)          # ceil(1242 / 20)
        self.assertTrue(res["ocbc"].ok and res["ocbc"].complete)
        self.assertEqual(src.breakdown["workday:ocbc"]["raw"], 1242)
        self.assertFalse(src.breakdown["workday:ocbc"]["truncated"])

    def test_tenant_above_hard_max_is_incomplete(self):
        session = _Session({"ocbc": [200]}, total={"ocbc": 1242})
        src, res, _ = _fetch([C], session, max_pages=50)
        self.assertEqual(len(session.calls), 50)
        self.assertTrue(res["ocbc"].ok)
        self.assertFalse(res["ocbc"].complete)
        self.assertTrue(src.breakdown["workday:ocbc"]["truncated"])


class StatusCodeInErrorsTest(unittest.TestCase):
    def test_slug_sources(self):
        for cls, target, source in [
            (GreenhouseSource, "bot.sources.greenhouse.requests.get", "greenhouse"),
            (LeverSource, "bot.sources.lever.requests.get", "lever"),
            (AshbySource, "bot.sources.ashby.requests.get", "ashby"),
        ]:
            with self.subTest(source=source), patch(target, return_value=_http(404)):
                src = cls(["plaid"])
                src.fetch_boards()
                self.assertEqual(src.errors, [f"{source}/plaid: HTTPError 404"])

    def test_careersgov(self):
        with patch("bot.sources.careersgov.requests.get", return_value=_http(503)):
            src = CareersGovSource("http://x")
            src.fetch_boards()
        self.assertEqual(src.errors, ["careersgov: HTTPError 503"])

    def test_workday_non_429(self):
        src, res, _ = _fetch([A], _Session({"dbs": [500]}))
        self.assertEqual(src.errors, ["workday/dbs: HTTPError 500"])

    def test_non_http_errors_keep_the_bare_type(self):
        with patch("bot.sources.greenhouse.requests.get",
                   side_effect=requests.Timeout("slow")):
            src = GreenhouseSource(["stripe"])
            src.fetch_boards()
        self.assertEqual(src.errors, ["greenhouse/stripe: Timeout"])


if __name__ == "__main__":
    unittest.main()
