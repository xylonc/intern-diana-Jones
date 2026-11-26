"""A bare `main.py` pass must not poll Workday; `main.py workday` must.

    .venv/bin/python -m unittest tests.test_default_pass -v
"""
import unittest

from bot import pipeline
from tests.seeding_harness import SeedingTestCase, job, ok


class DefaultPassExcludesWorkdayTest(SeedingTestCase):
    def test_bare_run_never_fetches_workday(self):
        gh = self.script("greenhouse", {"acme": [ok(job("g1"))]})
        wd = self.script("workday", {"dbs/wd3/DBS": [ok()]})
        self.tick()                                   # == `main.py`
        self.assertEqual(gh.tick, 1)
        self.assertEqual(wd.tick, 0)

    def test_workday_pass_still_fetches_workday(self):
        gh = self.script("greenhouse", {"acme": [ok()]})
        wd = self.script("workday", {"dbs/wd3/DBS": [ok()]})
        pipeline.run(only={"workday"})                # == `main.py workday`
        self.assertEqual((gh.tick, wd.tick), (0, 1))


if __name__ == "__main__":
    unittest.main()
