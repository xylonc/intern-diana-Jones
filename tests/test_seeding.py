"""Behaviour of the seeded_boards gate. Arrange/act is scaffolded; the
assertions -- and the decision about what "correct" means -- are yours.

Remove each @skip as you implement. Several of these SHOULD fail against the
current pipeline; seeing them fail first is the point.

    .venv/bin/python -m unittest tests.test_seeding -v
"""
import unittest

from tests.seeding_harness import (
    SeedingTestCase, SimulatedCrash, fail, incomplete, job, ok,
)

TODO = "assertions not written yet"


class FirstSightTest(SeedingTestCase):
    @unittest.skip(TODO)
    def test_board_seen_for_the_first_time_sends_nothing(self):
        self.script("greenhouse", {"acme": [ok(job("g1"), job("g2"))]})
        self.add_user("100", "intern")
        self.tick()
        # ASSERT: no messages; g1/g2 status; acme seeded

    @unittest.skip(TODO)
    def test_quiet_board_still_seeds(self):
        """Your #1: ok with zero jobs must seed, or the first real role is swallowed."""
        self.script("greenhouse", {"acme": [ok(), ok(job("g1"))]})
        self.add_user("100", "intern")
        self.tick()
        self.tick()
        # ASSERT: after tick 1 acme is seeded; after tick 2 user got g1

    @unittest.skip(TODO)
    def test_failed_then_succeeded_sends_nothing(self):
        self.script("greenhouse", {"acme": [fail(), ok(job("g1"))]})
        self.add_user("100", "intern")
        self.tick()
        # ASSERT: nothing seeded, nothing in jobs
        self.tick()
        # ASSERT: no messages, g1 'seen', acme seeded


class SeededBoardTest(SeedingTestCase):
    @unittest.skip(TODO)
    def test_new_job_on_seeded_board_is_notified(self):
        self.script("greenhouse", {"acme": [ok(job("g1")), ok(job("g1"), job("g2"))]})
        self.add_user("100", "intern")
        self.tick()
        self.tick()
        # ASSERT: exactly one message, containing g2 and not g1


class IncompleteTest(SeedingTestCase):
    @unittest.skip(TODO)
    def test_incomplete_inserts_seen_but_does_not_seed(self):
        self.script("workday", {"acme/wd1/Ext": [incomplete(job("w1")),
                                                 ok(job("w1"), job("w2"))]})
        self.add_user("100", "intern")
        self.tick()
        # ASSERT: w1 'seen', not seeded, board_incomplete row exists
        self.tick()
        # ASSERT: no messages, w2 'seen', seeded, board_incomplete row cleared


class CrashTest(SeedingTestCase):
    @unittest.skip(TODO)
    def test_crash_between_insert_and_commit_leaves_nothing(self):
        self.script("greenhouse", {"acme": [ok(job("g1"))]})
        # Pick the statement your implementation runs LAST before commit for a
        # seeding board -- crashing there proves the earlier writes roll back.
        self.crash_on("INSERT INTO seeded_boards")
        with self.assertRaises(SimulatedCrash):
            self.tick()
        # ASSERT via self.fresh(): no jobs rows, no seeded_boards row
        # Then: does the NEXT tick seed acme cleanly with no messages?


class MigrationTest(SeedingTestCase):
    @unittest.skip(TODO)
    def test_existing_deployment_backfills_legacy_boards_only(self):
        # Simulate a pre-change DB: a jobs row exists, no seeded_boards rows,
        # no migration flag. Insert it with self.fresh() before the first tick.
        self.legacy_config(greenhouse=["acme"])
        self.script("greenhouse", {"acme": [ok(job("g1"))],
                                   "harvested": [ok(job("h1"))]})
        self.add_user("100", "intern")
        self.tick()
        # ASSERT: acme backfilled -> g1 notified; harvested auto-seeded -> h1 not

    @unittest.skip(TODO)
    def test_fresh_install_backfills_nothing(self):
        self.legacy_config(greenhouse=["acme"])
        self.script("greenhouse", {"acme": [ok(job("g1"))]})
        self.add_user("100", "intern")
        self.tick()
        # ASSERT: no messages, flag set, acme seeded by the normal path

    @unittest.skip(TODO)
    def test_migration_runs_once(self):
        """The flag, not table emptiness, decides."""


class PruneTest(SeedingTestCase):
    @unittest.skip(TODO)
    def test_removed_board_is_pruned_and_reseeds_on_return(self):
        """Your #6. Also: an empty-config source must not suppress pruning of the
        others -- and decide what a DISABLED source's seeded row should do."""


class SeedCommandTest(SeedingTestCase):
    @unittest.skip(TODO)
    def test_seed_never_touches_seeded_boards(self):
        self.script("greenhouse", {"acme": [ok(job("g1")), ok(job("g1"), job("g2"))]})
        self.add_user("100", "intern")
        self.tick()                 # acme seeds
        # seed() raises SystemExit on non-ok boards per your #5; none here.
        self.seed()                 # g2 appears here: must stay alertable
        self.tick()
        # ASSERT: g2 is 'new' (not 'seen') after seed, and the tick notifies it


if __name__ == "__main__":
    unittest.main()
