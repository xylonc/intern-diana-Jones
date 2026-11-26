"""Unit tests for per-source (partial) pipeline runs and their health fallout.

Dependency-free (stdlib unittest). Run from the repo root:
    .venv/bin/python -m unittest tests.test_partial_runs -v

No network: source classes are patched out, and the CLI exit-code cases are
driven through a subprocess that fails before any fetch or DB access.
"""
import json
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from bot import pipeline
from bot.health import _per_source, anomalies, format_report
from bot.pipeline import (
    UnknownSourceError,
    _fetch_all,
    _select_sources,
    _source_factories,
    _source_name,
)
from bot.sources.workday import Tenant as WorkdayTenant

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _fake_sources(**fetch_returns):
    """Patch every source class; each fetch() returns [] unless overridden."""
    patches = {}
    for attr in ("GreenhouseSource", "LeverSource", "AshbySource",
                 "CareersGovSource", "WorkdaySource"):
        p = patch.object(pipeline, attr)
        mock = p.start()
        mock.return_value.fetch.return_value = fetch_returns.get(attr, [])
        mock.return_value.errors = []
        # Explicit: a bare Mock answers every getattr, so without this the
        # sub-key path would be taken by sources that don't implement it.
        mock.return_value.breakdown = {}
        patches[attr] = mock
    return patches


class SourceFactoryTest(unittest.TestCase):
    def tearDown(self):
        patch.stopall()

    def test_factory_keys_match_source_name(self):
        # The per_source keys come from the factory dict, not from the instance,
        # so a rename of a source class must not silently desync the two.
        with patch.object(pipeline, "CAREERSGOV_ENABLED", True), \
             patch.object(pipeline, "WORKDAY_ENABLED", True), \
             patch.object(pipeline, "WORKDAY_REQUEST_DELAY", 0), \
             patch.object(pipeline, "parse_tenants", return_value=[]), \
             patch.object(pipeline, "_known_workday_ids", return_value=set()):
            for name, factory in _source_factories().items():
                self.assertEqual(name, _source_name(factory()), name)

    def test_disabled_flags_keep_sources_out_of_the_registry(self):
        with patch.object(pipeline, "CAREERSGOV_ENABLED", False), \
             patch.object(pipeline, "WORKDAY_ENABLED", False):
            names = set(_source_factories())
        self.assertEqual(names, {"greenhouse", "lever", "ashby"})

    def test_select_none_returns_everything(self):
        factories = {"greenhouse": lambda: None, "workday": lambda: None}
        self.assertEqual(set(_select_sources(factories, None)), set(factories))

    def test_select_unknown_name_raises_naming_both_sides(self):
        factories = {"greenhouse": lambda: None}
        with self.assertRaises(UnknownSourceError) as ctx:
            _select_sources(factories, {"workday"})
        message = str(ctx.exception)
        self.assertIn("workday", message)        # what was asked for
        self.assertIn("greenhouse", message)     # what is available


class FetchAllSelectionTest(unittest.TestCase):
    def tearDown(self):
        patch.stopall()

    def test_only_constructs_just_the_requested_source(self):
        mocks = _fake_sources()
        with patch.object(pipeline, "CAREERSGOV_ENABLED", False), \
             patch.object(pipeline, "WORKDAY_ENABLED", False):
            result = _fetch_all(only={"greenhouse"})
        mocks["GreenhouseSource"].assert_called_once()
        mocks["LeverSource"].assert_not_called()
        mocks["AshbySource"].assert_not_called()
        # Only the covered source appears -- absence is the coverage record.
        self.assertEqual(set(result.per_source), {"greenhouse"})

    def test_workday_only_run_touches_no_other_source(self):
        mocks = _fake_sources()
        with patch.object(pipeline, "CAREERSGOV_ENABLED", False), \
             patch.object(pipeline, "WORKDAY_ENABLED", True), \
             patch.object(pipeline, "WORKDAY_REQUEST_DELAY", 0), \
             patch.object(pipeline, "parse_tenants", return_value=[]), \
             patch.object(pipeline, "_known_workday_ids", return_value=set()):
            result = _fetch_all(only={"workday"})
        mocks["WorkdaySource"].assert_called_once()
        for attr in ("GreenhouseSource", "LeverSource", "AshbySource"):
            mocks[attr].assert_not_called()
        self.assertEqual(set(result.per_source), {"workday"})

    def test_bare_fetch_all_is_unchanged(self):
        mocks = _fake_sources()
        with patch.object(pipeline, "CAREERSGOV_ENABLED", False), \
             patch.object(pipeline, "WORKDAY_ENABLED", False):
            result = _fetch_all()
        for attr in ("GreenhouseSource", "LeverSource", "AshbySource"):
            mocks[attr].assert_called_once()
        self.assertEqual(set(result.per_source), {"greenhouse", "lever", "ashby"})

    def test_seed_style_no_argument_call_still_works(self):
        _fake_sources()
        with patch.object(pipeline, "CAREERSGOV_ENABLED", False), \
             patch.object(pipeline, "WORKDAY_ENABLED", False):
            self.assertEqual(set(_fetch_all().per_source),
                             {"greenhouse", "lever", "ashby"})

    def test_unknown_name_raises_before_any_source_is_built(self):
        mocks = _fake_sources()
        with patch.object(pipeline, "CAREERSGOV_ENABLED", False), \
             patch.object(pipeline, "WORKDAY_ENABLED", False):
            with self.assertRaises(UnknownSourceError):
                _fetch_all(only={"nope"})
        for attr in ("GreenhouseSource", "LeverSource", "AshbySource"):
            mocks[attr].assert_not_called()

    def test_disabled_workday_is_an_error_not_an_empty_run(self):
        mocks = _fake_sources()
        with patch.object(pipeline, "CAREERSGOV_ENABLED", False), \
             patch.object(pipeline, "WORKDAY_ENABLED", False):
            with self.assertRaises(UnknownSourceError):
                _fetch_all(only={"workday"})
        mocks["WorkdaySource"].assert_not_called()


class _ListOnlyResponse:
    """Enough of a response for the listing loop; no intern titles, so the
    detail endpoint is never reached."""

    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class _TenantSession:
    """Serves each tenant a fixed number of non-intern postings."""

    def __init__(self, totals: dict[str, int]):
        self.totals = totals

    def post(self, url, json=None, headers=None, timeout=None):
        tenant = url.split("//", 1)[1].split(".", 1)[0]
        total = self.totals[tenant]
        offset = json["offset"]
        batch = [{"title": f"VP Role {i}", "externalPath": f"/job/{tenant}/{i}"}
                 for i in range(offset, min(offset + json["limit"], total))]
        return _ListOnlyResponse({"jobPostings": batch, "total": total})


class WorkdayPerTenantKeysTest(unittest.TestCase):
    """The source's breakdown must survive into per_source as one key per tenant."""

    def tearDown(self):
        patch.stopall()

    def _fetch(self, totals, tenants):
        session = _TenantSession(totals)
        with patch.object(pipeline, "CAREERSGOV_ENABLED", False), \
             patch.object(pipeline, "WORKDAY_ENABLED", True), \
             patch.object(pipeline, "WORKDAY_REQUEST_DELAY", 0), \
             patch.object(pipeline, "parse_tenants", return_value=tenants), \
             patch.object(pipeline, "_known_workday_ids", return_value=set()), \
             patch("bot.sources.workday.requests.Session", return_value=session):
            return _fetch_all(only={"workday"})

    def test_each_tenant_gets_its_own_key_with_its_own_raw_count(self):
        result = self._fetch(
            {"ocbc": 45, "uobgroup": 7},
            [WorkdayTenant("ocbc", "wd102", "External"),
             WorkdayTenant("uobgroup", "wd3", "UOBExternal")],
        )
        self.assertEqual(set(result.per_source), {"workday:ocbc", "workday:uobgroup"})
        self.assertEqual(result.per_source["workday:ocbc"]["raw"], 45)
        self.assertEqual(result.per_source["workday:uobgroup"]["raw"], 7)

    def test_a_dead_tenant_is_recorded_at_raw_zero_not_omitted(self):
        # Omitting it would read downstream as "not covered by this run", which
        # is exactly the wrong story for a tenant that ran and failed.
        session = _TenantSession({"ocbc": 45})
        real_post = session.post

        def post(url, **kwargs):
            if "dead" in url:
                raise RuntimeError("boom")
            return real_post(url, **kwargs)

        session.post = post
        with patch.object(pipeline, "CAREERSGOV_ENABLED", False), \
             patch.object(pipeline, "WORKDAY_ENABLED", True), \
             patch.object(pipeline, "WORKDAY_REQUEST_DELAY", 0), \
             patch.object(pipeline, "parse_tenants", return_value=[
                 WorkdayTenant("ocbc", "wd102", "External"),
                 WorkdayTenant("dead", "wd3", "Nope")]), \
             patch.object(pipeline, "_known_workday_ids", return_value=set()), \
             patch("bot.sources.workday.requests.Session", return_value=session):
            result = _fetch_all(only={"workday"})

        self.assertEqual(result.per_source["workday:dead"]["raw"], 0)
        self.assertEqual(result.per_source["workday:ocbc"]["raw"], 45)
        # And it is judged dead, by its own key, without touching the live one.
        snap = _snap(per_source=result.per_source,
                     best_24h={"workday:ocbc": 45, "workday:dead": 30})
        found = dict(anomalies(snap))
        self.assertIn("workday:dead", found["source_dark"])
        self.assertNotIn("workday:ocbc", found["source_dark"])

    def test_other_sources_still_report_raw_equal_to_fetched(self):
        _fake_sources()
        with patch.object(pipeline, "CAREERSGOV_ENABLED", False), \
             patch.object(pipeline, "WORKDAY_ENABLED", False):
            result = _fetch_all(only={"greenhouse"})
        entry = result.per_source["greenhouse"]
        self.assertEqual(entry["raw"], entry["fetched"])
        self.assertNotIn("truncated", entry)


class CliExitCodeTest(unittest.TestCase):
    """`main.py <name>` must fail loudly. These abort before DB/network."""

    def _main(self, *args, **env):
        environment = {**os.environ, **env}
        return subprocess.run(
            [sys.executable, "main.py", *args],
            cwd=REPO_ROOT, capture_output=True, text=True, env=environment,
        )

    def test_unknown_source_exits_non_zero(self):
        proc = self._main("definitelynotasource", WORKDAY_ENABLED="false")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("definitelynotasource", proc.stderr)

    def test_workday_with_flag_false_exits_non_zero(self):
        proc = self._main("workday", WORKDAY_ENABLED="false")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("workday", proc.stderr)
        self.assertIn("WORKDAY_ENABLED", proc.stderr)

    def test_failure_writes_no_run_row(self):
        # Validation happens before init_db(), so a bad invocation must not even
        # create the database file -- an unfinished run row would read as a crash.
        db = os.path.join(REPO_ROOT, "tests", "_should_not_exist.db")
        self.addCleanup(lambda: os.path.exists(db) and os.unlink(db))
        proc = self._main("nope", WORKDAY_ENABLED="false", DB_PATH=db)
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(os.path.exists(db))


def _counts(raw, fetched=None, kept=0, truncated=False):
    entry = {"raw": raw, "fetched": raw if fetched is None else fetched, "kept": kept}
    if truncated:
        entry["truncated"] = True
    return entry


def _snap(per_source, best_24h, errors=(), unfinished=0, hours_ago=0.1):
    return {
        "last": {"hours_ago": hours_ago},
        "per_source": per_source,
        "best_24h": best_24h,
        "errors": list(errors),
        "unfinished": unfinished,
    }


def _codes(snap):
    return {code for code, _ in anomalies(snap)}


class SourceDarkTest(unittest.TestCase):
    def test_partial_run_does_not_flag_uncovered_sources(self):
        # The regression partial runs introduce: a Workday-only run must not
        # make greenhouse/lever/ashby look dead just by not mentioning them.
        snap = _snap(
            per_source={"workday:ocbc": _counts(1030, fetched=4, kept=2)},
            best_24h={"greenhouse": 12, "lever": 5, "ashby": 3, "workday:ocbc": 1030},
        )
        self.assertNotIn("source_dark", _codes(snap))

    def test_covered_source_seeing_nothing_is_still_flagged(self):
        # The check must not be defanged: present-and-zero is the real anomaly.
        snap = _snap(
            per_source={"greenhouse": _counts(0), "lever": _counts(5, kept=1)},
            best_24h={"greenhouse": 12, "lever": 5},
        )
        found = dict(anomalies(snap))
        self.assertIn("source_dark", found)
        self.assertIn("greenhouse", found["source_dark"])
        self.assertNotIn("lever", found["source_dark"])

    def test_absent_and_zero_are_distinguished_in_one_snapshot(self):
        snap = _snap(
            per_source={"greenhouse": _counts(0)},          # ran, saw nothing
            best_24h={"greenhouse": 12, "workday:ocbc": 4},  # workday absent
        )
        found = dict(anomalies(snap))
        self.assertIn("greenhouse", found["source_dark"])
        self.assertNotIn("workday", found["source_dark"])

    def test_empty_per_source_flags_nothing(self):
        snap = _snap(per_source={}, best_24h={"greenhouse": 12})
        self.assertNotIn("source_dark", _codes(snap))

    def test_source_with_no_24h_history_is_not_flagged(self):
        snap = _snap(per_source={"greenhouse": _counts(0)}, best_24h={"greenhouse": 0})
        self.assertNotIn("source_dark", _codes(snap))


class WarmCacheLivenessTest(unittest.TestCase):
    """`raw`, not `fetched`, is the liveness signal once the cache is warm."""

    def test_warm_cache_tenant_is_not_flagged(self):
        # The false alarm this change exists to kill: uobgroup walked 1037
        # postings and returned 0 because every one was already known.
        snap = _snap(
            per_source={"workday:uobgroup": _counts(1037, fetched=0, kept=0)},
            best_24h={"workday:uobgroup": 1037},
        )
        self.assertNotIn("source_dark", _codes(snap))

    def test_tenant_seeing_nothing_is_flagged(self):
        snap = _snap(
            per_source={"workday:uobgroup": _counts(0)},
            best_24h={"workday:uobgroup": 1037},
        )
        found = dict(anomalies(snap))
        self.assertIn("workday:uobgroup", found["source_dark"])

    def test_one_dead_tenant_among_live_ones_is_flagged_by_its_own_key(self):
        # The point of per-tenant keys: a dead bank cannot hide behind live ones.
        snap = _snap(
            per_source={
                "workday:ocbc": _counts(1030, fetched=0),
                "workday:uobgroup": _counts(0),                # dead
                "workday:gxs": _counts(7, fetched=0),
                "workday:mastercard": _counts(46, fetched=1),
            },
            best_24h={"workday:ocbc": 1030, "workday:uobgroup": 1037,
                      "workday:gxs": 7, "workday:mastercard": 46},
        )
        found = dict(anomalies(snap))
        self.assertIn("workday:uobgroup", found["source_dark"])
        for alive in ("workday:ocbc", "workday:gxs", "workday:mastercard"):
            self.assertNotIn(alive, found["source_dark"])

    def test_historical_row_without_raw_does_not_raise_or_read_as_dead(self):
        # Rows written before `raw` existed carry only fetched/kept.
        parsed = _per_source(json.dumps({"greenhouse": {"fetched": 12, "kept": 3}}))
        self.assertEqual(parsed["greenhouse"]["raw"], 12)
        snap = _snap(per_source=parsed, best_24h={"greenhouse": 12})
        self.assertNotIn("source_dark", _codes(snap))

    def test_ancient_scalar_row_still_parses(self):
        parsed = _per_source(json.dumps({"greenhouse": 12}))
        self.assertEqual(parsed["greenhouse"], {"fetched": 12, "kept": 12, "raw": 12})

    def test_malformed_per_source_blob_is_empty_not_fatal(self):
        self.assertEqual(_per_source("not json"), {})
        self.assertEqual(_per_source(None), {})


class TruncationAnomalyTest(unittest.TestCase):
    def test_truncated_sweep_raises_the_anomaly_naming_tenant_and_total(self):
        snap = _snap(
            per_source={"workday:ocbc": _counts(1200, fetched=3, truncated=True)},
            best_24h={"workday:ocbc": 1200},
        )
        found = dict(anomalies(snap))
        self.assertIn("source_truncated", found)
        self.assertIn("workday:ocbc", found["source_truncated"])
        self.assertIn("1200", found["source_truncated"])

    def test_complete_sweep_raises_nothing(self):
        snap = _snap(
            per_source={"workday:ocbc": _counts(1030, fetched=3)},
            best_24h={"workday:ocbc": 1030},
        )
        self.assertNotIn("source_truncated", _codes(snap))

    def test_truncation_is_independent_of_source_dark(self):
        snap = _snap(
            per_source={"workday:ocbc": _counts(1200, fetched=0, truncated=True)},
            best_24h={"workday:ocbc": 1200},
        )
        codes = _codes(snap)
        self.assertIn("source_truncated", codes)
        self.assertNotIn("source_dark", codes)


class ReportFormatTest(unittest.TestCase):
    def _last(self):
        return {"hours_ago": 0.1, "finished_local": "23/08 10:00",
                "fetched": 4, "kept": 2, "inserted": 1, "notified": 1}

    def test_partial_run_funnel_is_labelled(self):
        snap = _snap(per_source={"workday:ocbc": _counts(1030, fetched=4, kept=2)},
                     best_24h={"greenhouse": 12, "workday:ocbc": 1030})
        snap["last"] = self._last()
        snap.update({"started_24h": 5, "totals": {"fetched": 9, "inserted": 2, "notified": 2},
                     "subscribers": 3})
        report = format_report(snap, [])
        self.assertIn("Last run (workday only):", report)

    def test_full_run_funnel_is_unlabelled(self):
        snap = _snap(per_source={"greenhouse": _counts(12, kept=2)},
                     best_24h={"greenhouse": 12})
        snap["last"] = self._last()
        snap.update({"started_24h": 5, "totals": {"fetched": 9, "inserted": 2, "notified": 2},
                     "subscribers": 3})
        report = format_report(snap, [])
        self.assertIn("Last run: fetched", report)
        self.assertNotIn("only)", report)

    def test_per_source_breakdown_is_one_line_per_key(self):
        snap = _snap(
            per_source={"workday:ocbc": _counts(1030, fetched=1, kept=1),
                        "workday:uobgroup": _counts(1037, fetched=0, truncated=True)},
            best_24h={"workday:ocbc": 1030, "workday:uobgroup": 1037},
        )
        snap["last"] = self._last()
        snap.update({"started_24h": 5, "totals": {"fetched": 9, "inserted": 2, "notified": 2},
                     "subscribers": 3})
        lines = format_report(snap, []).splitlines()
        self.assertIn("  workday:ocbc 1030→1→1", lines)
        self.assertIn("  workday:uobgroup 1037→0→0 ⚠️ truncated", lines)


if __name__ == "__main__":
    unittest.main()
