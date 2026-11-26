"""Health reads each source's latest pass, and flags sources not polled recently.

    .venv/bin/python -m unittest tests.test_health_per_source -v

Real SQLite file with backdated `runs` rows; no network, nothing sent.
"""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import bot.db
from bot import pipeline
from bot.health import anomalies, collect, format_report


def _c(raw, fetched=None, kept=0, truncated=False):
    entry = {"raw": raw, "fetched": raw if fetched is None else fetched, "kept": kept}
    if truncated:
        entry["truncated"] = True
    return entry


GH_ONLY = {"greenhouse": _c(40, 3, 1), "lever": _c(5), "ashby": _c(9)}


class HealthPerSourceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for p in (patch.object(bot.db, "DB_PATH", os.path.join(tmp.name, "jobs.db")),
                  patch.object(pipeline, "WORKDAY_ENABLED", True),
                  patch.object(pipeline, "CAREERSGOV_ENABLED", False)):
            p.start()
            self.addCleanup(p.stop)
        bot.db.init_db()

    def _run(self, minutes_ago, per_source, errors=()):
        conn = bot.db.get_connection()
        when = f"-{minutes_ago} minutes"
        conn.execute(
            "INSERT INTO runs(started_at, finished_at, per_source, error_detail) "
            "VALUES(datetime('now', ?), datetime('now', ?), ?, ?)",
            (when, when, json.dumps(per_source), json.dumps(list(errors)) if errors else None),
        )
        conn.commit()
        conn.close()

    def _snap(self):
        conn = bot.db.get_connection()
        try:
            return collect(conn)
        finally:
            conn.close()

    def _codes(self, snap):
        return {code: text for code, text in anomalies(snap)}

    # ---- latest per source

    def test_workday_errors_survive_a_later_non_workday_run(self):
        self._run(40, {"workday:ocbc": _c(1242), "workday:mastercard": _c(0)},
                  errors=["workday/mastercard: HTTPError 429"])
        self._run(5, GH_ONLY, errors=["lever/plaid: HTTPError 404"])
        snap = self._snap()
        self.assertEqual(sorted(snap["errors"]),
                         ["lever/plaid: HTTPError 404", "workday/mastercard: HTTPError 429"])
        self.assertIn("workday/mastercard: HTTPError 429", self._codes(snap)["source_errors"])

    def test_a_newer_clean_pass_clears_that_sources_old_errors(self):
        self._run(120, {"workday:ocbc": _c(0)}, errors=["workday/ocbc: Timeout"])
        self._run(50, {"workday:ocbc": _c(1242)})
        self._run(5, GH_ONLY)
        self.assertEqual(self._snap()["errors"], [])

    def test_workday_truncation_and_dark_reach_the_digest(self):
        self._run(100, {"workday:ocbc": _c(1242), "workday:mastercard": _c(16)})
        self._run(40, {"workday:ocbc": _c(2000, truncated=True), "workday:mastercard": _c(0)})
        self._run(5, GH_ONLY)
        codes = self._codes(self._snap())
        self.assertIn("workday:ocbc", codes["source_truncated"])
        self.assertIn("workday:mastercard", codes["source_dark"])

    def test_report_marks_keys_from_an_older_run(self):
        self._run(40, {"workday:ocbc": _c(1242, 0, 0)})
        self._run(5, GH_ONLY)
        snap = self._snap()
        lines = format_report(snap, anomalies(snap)).splitlines()
        self.assertIn("  workday:ocbc 1242→0→0 (40 min ago)", lines)
        self.assertIn("  greenhouse 40→3→1", lines)

    def test_funnel_line_still_describes_the_last_run(self):
        self._run(40, {"workday:ocbc": _c(1242)})
        self._run(5, GH_ONLY)
        report = format_report(self._snap(), [])
        self.assertIn("Last run (ashby, greenhouse, lever only):", report)

    # ---- staleness

    def test_workday_past_its_threshold_is_stale(self):
        self._run(4 * 60, {"workday:ocbc": _c(1242)})
        self._run(5, GH_ONLY)
        text = self._codes(self._snap()).get("source_stale", "")
        self.assertIn("workday 4h", text)
        self.assertNotIn("greenhouse", text)

    def test_workday_within_threshold_is_not_stale(self):
        self._run(2 * 60, {"workday:ocbc": _c(1242)})
        self._run(5, GH_ONLY)
        self.assertNotIn("source_stale", self._codes(self._snap()))

    def test_fast_source_past_one_hour_is_stale(self):
        # e.g. flock -n skipping every */15 tick: no runs rows at all for it,
        # while the hourly Workday pass keeps the overall last run fresh.
        self._run(90, GH_ONLY)
        self._run(10, {"workday:ocbc": _c(1242)})
        text = self._codes(self._snap())["source_stale"]
        for name in ("greenhouse", "lever", "ashby"):
            self.assertIn(f"{name} 1h 30m ago", text)
        self.assertNotIn("workday", text)

    def test_enabled_source_never_polled(self):
        self._run(5, GH_ONLY)
        self.assertIn("workday never", self._codes(self._snap())["source_stale"])

    def test_disabled_source_is_never_stale(self):
        with patch.object(pipeline, "WORKDAY_ENABLED", False):
            self._run(5, GH_ONLY)
            self.assertNotIn("source_stale", self._codes(self._snap()))

    def test_whole_pipeline_stale_is_one_problem_not_many(self):
        self._run(5 * 60, GH_ONLY)
        codes = self._codes(self._snap())
        self.assertIn("stale", codes)
        self.assertNotIn("source_stale", codes)


if __name__ == "__main__":
    unittest.main()
