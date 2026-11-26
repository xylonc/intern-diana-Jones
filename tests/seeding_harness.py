"""Test scaffolding for the seeded_boards gate. No network, real SQLite file.

    class MyTest(SeedingTestCase):
        def test_x(self):
            self.script("greenhouse", {"acme": [ok(job("g1")), ok(job("g1"), job("g2"))]})
            self.add_user("100", "intern")
            self.tick()                      # pipeline.run(), tick 1
            self.tick()                      # tick 2 -> each board's next step
            self.sent_to("100")              # messages that user received

Each board's script is a list of steps consumed one per tick; the last step
repeats forever. Steps: ok(*jobs), incomplete(*jobs), fail(error).

Scripted sources implement fetch_boards() and inherit fetch() from Source, so
they work against pipeline.run() both before and after the per-board change.
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import bot.db
from bot import pipeline
from bot.sources.base import BoardResult, Job, Source, board_key


class SimulatedCrash(BaseException):
    """BaseException, like a real kill: per-board `except Exception` won't swallow it."""


def job(external_id: str, title: str = "Software Intern", location: str = "Singapore",
        source: str = "greenhouse", description: str = "") -> Job:
    return Job(source=source, external_id=external_id, title=title,
               location=location, url=f"https://example/{external_id}",
               description=description)


def ok(*jobs: Job) -> tuple:
    return ("ok", list(jobs))


def incomplete(*jobs: Job) -> tuple:
    return ("incomplete", list(jobs))


def fail(error: str = "Timeout") -> tuple:
    return ("fail", error)


class ScriptedSource(Source):
    def __init__(self, source: str, script: dict[str, list[tuple]]):
        self.source = source
        self.script = script
        self.tick = 0
        self.errors = []

    def fetch_boards(self) -> list[BoardResult]:
        self.errors = []
        results = []
        for board, steps in self.script.items():
            kind, payload = steps[min(self.tick, len(steps) - 1)]
            key = board_key(self.source, board)
            if kind == "fail":
                err = f"{self.source}/{board}: {payload}"
                self.errors.append(err)
                results.append(BoardResult(key, ok=False, error=err))
                continue
            jobs = [Job(**{**j.__dict__, "source": self.source, "company": board,
                           "board": key}) for j in payload]
            results.append(BoardResult(key, ok=True, complete=(kind == "ok"), jobs=jobs))
        self.tick += 1
        return results


class _CrashingConnection:
    """Delegates to a real connection; raises SimulatedCrash on matching SQL."""

    def __init__(self, conn: sqlite3.Connection, harness: "SeedingTestCase"):
        self._conn = conn
        self._harness = harness

    def execute(self, sql, *args):
        pattern = self._harness._crash_on
        if pattern and pattern.lower() in " ".join(sql.split()).lower():
            self._harness._crash_on = None
            raise SimulatedCrash(f"simulated crash on: {sql.strip()[:60]}")
        return self._conn.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._conn, name)


class SeedingTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "jobs.db")
        self._crash_on: str | None = None
        self._open: list[sqlite3.Connection] = []
        self.sent: list[tuple[str, str]] = []
        self.sources: dict[str, ScriptedSource] = {}

        real_get_connection = bot.db.get_connection

        def get_connection():
            conn = real_get_connection()
            self._open.append(conn)
            return _CrashingConnection(conn, self)

        patches = [
            patch.object(bot.db, "DB_PATH", self.db_path),
            patch.object(pipeline, "get_connection", get_connection),
            patch.object(pipeline, "send_message",
                         lambda text, chat_id: self.sent.append((str(chat_id), text))),
            patch.object(pipeline, "_source_factories",
                         lambda: {name: (lambda s=s: s) for name, s in self.sources.items()}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self._close_all)
        bot.db.init_db()

    def _close_all(self):
        for conn in self._open:
            try:
                conn.rollback()
                conn.close()
            except sqlite3.Error:
                pass
        self._tmp.cleanup()

    # ---- arrange

    def script(self, source: str, boards: dict[str, list[tuple]]) -> ScriptedSource:
        self.sources[source] = ScriptedSource(source, boards)
        return self.sources[source]

    def legacy_config(self, **lists: list[str]):
        """Patch the env-var board lists the migration backfills from, e.g.
        legacy_config(greenhouse=["acme"]). Patches the names pipeline imported;
        if your migration reads config from somewhere else, patch that too."""
        names = {"greenhouse": "GREENHOUSE_BOARDS", "lever": "LEVER_COMPANIES",
                 "ashby": "ASHBY_BOARDS"}
        for source, boards in lists.items():
            p = patch.object(pipeline, names[source], list(boards))
            p.start()
            self.addCleanup(p.stop)

    def add_user(self, chat_id: str, keywords: str):
        with self.fresh() as conn:
            conn.execute("INSERT INTO users(tele_chat_id, keywords, joined_at_job_id) "
                         "VALUES(?, ?, 0)", (chat_id, keywords))

    def crash_on(self, sql_substring: str):
        """The next pipeline execute() whose SQL contains this substring raises
        SimulatedCrash instead of running (whitespace-normalised, case-insensitive)."""
        self._crash_on = sql_substring

    # ---- act

    def tick(self):
        pipeline.run()

    def seed(self):
        pipeline.seed()

    # ---- assert helpers

    def fresh(self) -> sqlite3.Connection:
        """A brand-new connection: sees only what was COMMITTED.
        Use as `with self.fresh() as c:` -- commits on exit, does not close."""
        conn = sqlite3.connect(self.db_path, timeout=5)
        conn.row_factory = sqlite3.Row
        self._open.append(conn)
        return conn

    def sent_to(self, chat_id: str) -> list[str]:
        return [text for cid, text in self.sent if cid == chat_id]

    def seeded(self) -> set[tuple[str, str]]:
        return {(r["source"], r["slug"])
                for r in self.fresh().execute("SELECT source, slug FROM seeded_boards")}

    def job_status(self, source: str, external_id: str) -> str | None:
        row = self.fresh().execute(
            "SELECT status FROM jobs WHERE source = ? AND external_id = ?",
            (source, external_id)).fetchone()
        return row["status"] if row else None
