import sqlite3

from bot.config import DB_PATH


def get_connection() -> sqlite3.Connection:
    """Open a connection to the SQLite database.

    row_factory = sqlite3.Row lets us read columns by name (row["title"])
    instead of by numeric position (row[3]) -- more readable and robust to
    column-order changes.
    """
    conn = sqlite3.connect(DB_PATH,timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON") # enforices FKs + on delete cascade 
    return conn

def init_db() -> None:
    conn = get_connection(
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS meta(
            key TEXT PRIMARY KEY, 
            value TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS jobs (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            source      TEXT NOT NULL,
            external_id TEXT NOT NULL,
            title       TEXT NOT NULL,
            company     TEXT,
            description TEXT,
            url         TEXT,
            location    TEXT,
            fetched_at  TEXT NOT NULL DEFAULT (datetime('now')),
            status TEXT NOT NULL DEFAULT('new') CHECK(status IN ('new','scored','notified','skipped','seen')),
            UNIQUE(source, external_id)     
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tele_chat_id TEXT NOT NULL UNIQUE,
            keywords TEXT NOT NULL,
            joined_at_job_id INTEGER NOT NULL DEFAULT 0
        )
        """
    )

    user_cols = [r["name"] for r in conn.execute("PRAGMA table_info(users)")]
    if "joined_at_job_id" not in user_cols:
        conn.execute(
            "ALTER TABLE users ADD COLUMN joined_at_job_id INTEGER NOT NULL DEFAULT 0"
        )
    # One row per pipeline pass. finished_at IS NULL means the run started but
    # never completed -- the signal that separates "crashed" from "never ran".
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS runs (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at    TEXT NOT NULL DEFAULT (datetime('now')),
            finished_at   TEXT,
            fetched       INTEGER NOT NULL DEFAULT 0,
            kept          INTEGER NOT NULL DEFAULT 0,
            inserted      INTEGER NOT NULL DEFAULT 0,
            notified      INTEGER NOT NULL DEFAULT 0,
            source_errors INTEGER NOT NULL DEFAULT 0,
            per_source    TEXT,
            error_detail  TEXT
        )
        """
    )
    run_cols = [r["name"] for r in conn.execute("PRAGMA table_info(runs)")]
    if "seeded" not in run_cols:
        conn.execute("ALTER TABLE runs ADD COLUMN seeded INTEGER NOT NULL DEFAULT 0")
    # A row here means: this board's full backlog is in `jobs`, so its future
    # postings are genuinely new. Keys come from sources.base.board_key().
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS seeded_boards (
            source    TEXT NOT NULL,
            slug      TEXT NOT NULL,
            seeded_at TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (source, slug)
        )
        """
    )
    # Boards that fetched ok but incomplete and are not yet seeded. Cleared when
    # the board seeds; the health digest flags rows older than 24h.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS board_incomplete (
            source              TEXT NOT NULL,
            slug                TEXT NOT NULL,
            first_incomplete_at TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (source, slug)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS notifications (
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
            sent_at TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (user_id, job_id)
        )
        """
    )
    conn.commit()
    conn.close()

def get_meta(conn, key):
    row = conn.execute("SELECT value FROM meta WHERE key = ?",(key,)).fetchone()
    return row["value"] if row else None

def set_meta(conn, key, value):
    conn.execute(
        """
        INSERT INTO meta(key,value) VALUES(?,?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (key,value)
    )