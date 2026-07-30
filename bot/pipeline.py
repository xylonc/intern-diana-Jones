import json
import time
from dataclasses import dataclass, field

from bot.db import init_db, get_connection, get_meta, set_meta
from bot.sources.greenhouse import GreenhouseSource
from bot.sources.lever import LeverSource
from bot.sources.ashby import AshbySource
from bot.sources.careersgov import CareersGovSource
from bot.config import (
    GREENHOUSE_BOARDS,
    LEVER_COMPANIES,
    ASHBY_BOARDS,
    CAREERSGOV_ENABLED,
    CAREERSGOV_DATA_URL,
)
from bot.scoring import matches
from bot.sources.base import Job
from bot.telegram import send_message, get_updates

MAX_CHARS = 4000          # safety margin under Telegram's ~4096-char message limit
SEP = "\n\n"              # blank line between jobs in a digest
LOCATION_KEYWORD = "singapore"   # global: keep only roles whose location contains this

MAX_KEYWORDS = 20         # cap on how many comma-separated keywords a user may register
MAX_KEYWORDS_LEN = 200    # cap on total characters in the stored keyword list

RATE_LIMIT = 5            # max /keyword messages accepted per chat, per window
RATE_WINDOW = 60          # rate-limit window length, in seconds


def _location_allowed(job: Job) -> bool:
    """Source-aware location gate.

    Greenhouse / Lever / Ashby are worldwide ATS boards, so we keep only roles
    whose location contains LOCATION_KEYWORD ("singapore"). Careers@Gov is a
    Singapore-native source whose records often have an empty location, so the
    filter is bypassed for it -- but ONLY for it, never globally.
    """
    if job.source == "careersgov":
        return True
    return LOCATION_KEYWORD in job.location.lower()


@dataclass
class FetchResult:
    """A fetch pass plus the counts the health check reports on.

    `fetched` is everything the sources returned; `jobs` is what survived the
    location gate. The gap between them is the filter working, not a fault.
    """
    jobs: list[Job] = field(default_factory=list)
    fetched: int = 0
    per_source: dict[str, dict[str, int]] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


def _fetch_all() -> FetchResult:
    """Fetch + normalize jobs from every configured source.

    Greenhouse / Lever / Ashby are always on; Careers@Gov is appended only when
    CAREERSGOV_ENABLED is true (audit + seed before enabling -- see README)."""
    sources = [
        GreenhouseSource(GREENHOUSE_BOARDS),
        LeverSource(LEVER_COMPANIES),
        AshbySource(ASHBY_BOARDS),
    ]
    if CAREERSGOV_ENABLED:
        sources.append(CareersGovSource(CAREERSGOV_DATA_URL))

    result = FetchResult()
    for src in sources:
        fetched = src.fetch()
        result.errors.extend(getattr(src, "errors", []))
        result.fetched += len(fetched)
        # source-aware location filter (SG-only for worldwide boards, bypass for Careers@Gov)
        kept = [j for j in fetched if _location_allowed(j)]
        result.jobs.extend(kept)
        # Both numbers, because kept alone can't diagnose a source: the worldwide
        # boards legitimately keep 0 most passes, so only the fetched count
        # distinguishes "nothing in Singapore today" from "the board is dead".
        result.per_source[_source_name(src)] = {"fetched": len(fetched), "kept": len(kept)}
    return result


def _source_name(src) -> str:
    return type(src).__name__.replace("Source", "").lower()


HELP_TEXT = (
    "👋 I send alerts for fresh internship roles.\n"
    "Set the keywords you want with, e.g.:\n"
    "/keyword intern, backend, python\n"
    "Send it again any time to update them."
)

def _over_rate_limit(connection, chat_id) -> bool:
    now = int(time.time())
    key = f"rl:{chat_id}"
    stored = get_meta(connection, key)
    if stored is None:
        window_start, count = now, 0
    else:
        window_start, count = (int(x) for x in stored.split(":"))
        if now - window_start >= RATE_WINDOW:   # window expired -> open a fresh one
            window_start, count = now, 0

    count += 1
    set_meta(connection, key, f"{window_start}:{count}")

    if count == RATE_LIMIT + 1:                 
        send_message(
            f"⏳ Too many keyword updates — I accept at most {RATE_LIMIT} a minute. "
            "Please try again shortly.",
            chat_id,
        )
    return count > RATE_LIMIT


def _process_registrations(connection) -> None:
    """Self-registration via the bot. /start replies with help; /keyword <list>
    upserts the sender's keywords (the chat id is read straight from their message).
    The last update_id is stored in `meta` so messages aren't processed twice."""
    offset = int(get_meta(connection, "tg_offset") or 0)
    for u in get_updates(offset):
        offset = max(offset, u["update_id"] + 1)
        message = u.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        text = (message.get("text") or "").strip()
        if chat_id is None or not text:
            continue
        chat_id = str(chat_id)
        if text.startswith("/start"):
            send_message(HELP_TEXT, chat_id)
        elif text.startswith("/keyword"):
            if _over_rate_limit(connection, chat_id):
                continue
            kw = text[len("/keyword"):].strip()
            # Normalize the same way the matcher will: split on commas, drop blanks.
            # This is also our "empty-after-strip" guard -- "/keyword  , ,," -> [].
            parts = [k.strip() for k in kw.split(",") if k.strip()]
            cleaned = ", ".join(parts)
            if not parts:
                send_message(
                    "I didn't catch any keywords. Usage: /keyword intern, backend, python",
                    chat_id,
                )
            elif len(parts) > MAX_KEYWORDS:
                send_message(
                    f"That's {len(parts)} keywords, but the limit is {MAX_KEYWORDS}. "
                    "Please send a shorter list.",
                    chat_id,
                )
            elif len(cleaned) > MAX_KEYWORDS_LEN:
                send_message(
                    f"Your keyword list is too long ({len(cleaned)} characters); "
                    f"the limit is {MAX_KEYWORDS_LEN}. Please shorten it.",
                    chat_id,
                )
            else:
                connection.execute(
                    "INSERT INTO users(tele_chat_id, keywords, joined_at_job_id) "
                    "VALUES(?, ?, (SELECT COALESCE(MAX(id), 0) FROM jobs)) "
                    "ON CONFLICT(tele_chat_id) DO UPDATE SET keywords = excluded.keywords",
                    (chat_id, cleaned),
                )
                send_message(f"✅ Registered! You'll get alerts for: {cleaned}", chat_id)
    set_meta(connection, "tg_offset", str(offset))
    connection.commit()

def register():
    init_db()
    connection = get_connection()
    try:
        _process_registrations(connection)   # pick up new /start, /keyword messages
    except Exception as e:
        print(f"[register] skipped: {type(e).__name__}: {e}")
    finally:
        connection.close()


def run():
    init_db()
    connection = get_connection()

    # Committed up front, on its own: if this run dies, finished_at stays NULL,
    # which is how the health check tells "crashed mid-run" from "never ran".
    # Leaving it uncommitted wouldn't work -- the per-user rollback below would
    # wipe it when an unrelated user fails.
    run_id = connection.execute("INSERT INTO runs DEFAULT VALUES").lastrowid
    connection.commit()

    fetch = _fetch_all()
    changes_before = connection.total_changes
    for j in fetch.jobs:
        connection.execute(
            "INSERT OR IGNORE INTO jobs(source, external_id, title, company, description, url, location) "
            "VALUES(?, ?, ?, ?, ?, ?, ?)",
            (j.source, j.external_id, j.title, j.company, j.description, j.url, j.location),
        )
    connection.commit()
    # Rows IGNOREd as duplicates don't count as changes, so the delta is exactly
    # the number of genuinely new postings.
    inserted = connection.total_changes - changes_before
    notified = 0

    users = connection.execute(
        "SELECT id, tele_chat_id, keywords, joined_at_job_id FROM users"
    ).fetchall()

    for user in users:
        # Isolate each user: a failure here (e.g. send_message raising because this
        # user blocked the bot) must not starve the users after them in the list.
        try:
            # this user's keywords are stored as a comma-string -> clean lowercase list
            user_keywords = [k.strip().lower() for k in user["keywords"].split(",") if k.strip()]
            candidates = connection.execute(
                """
                SELECT id, source, external_id, title, company, description, url
                FROM jobs
                WHERE status = 'new'
                  AND id > ?
                  AND id NOT IN (SELECT job_id FROM notifications WHERE user_id = ?)
                """,
                (user["joined_at_job_id"], user["id"]),
            ).fetchall()

            matched = []
            for row in candidates:
                job = Job(source=row["source"], external_id=row["external_id"], title=row["title"], description=row["description"])
                if matches(job, user_keywords):
                    matched.append(row)
            if not matched:
                continue

            #we add new information into staging, once staging is filled we send into chunks
            #chunks is what we send the user, staging is then cleared and used to psuh information in
            #until limit again then pushed as a new chunk
            chunks = []
            staging = []
            staging_len = 0
            for row in matched:
                snippet = (row["description"] or "").strip().replace("\n", " ").replace("\r", " ")
                if len(snippet) > 200:
                    snippet = snippet[:200].rstrip() + "…"
                blurb = f"🔔 {row['title']}\n🏢 {row['company']}\n🔗 {row['url']}"
                if snippet:
                    blurb += f"\n📝 {snippet}"
                if staging and staging_len + len(blurb) + len(SEP) > MAX_CHARS:
                    chunks.append(staging)
                    staging = []
                    staging_len = 0
                staging.append((row["id"], blurb))
                staging_len += len(blurb) + len(SEP)
            #this staging is to push any last bits not hit to the maximum
            if staging:
                chunks.append(staging)

            # send each chunk to THIS user, THEN log each job in notifications (send-then-log).
            # Commit per chunk so a crash re-sends at most the in-flight chunk.
            for chunk in chunks:
                message = SEP.join(blurb for (job_id, blurb) in chunk)
                send_message(message, user["tele_chat_id"])
                for (job_id, blurb) in chunk:
                    connection.execute(
                        "INSERT OR IGNORE INTO notifications(user_id, job_id) VALUES(?, ?)",
                        (user["id"], job_id),
                    )
                connection.commit()
                notified += len(chunk)   # counted after the commit, so it reflects durable sends
        except Exception as e:
            # roll back any half-built transaction so the next user starts clean;
            # the unsent jobs stay out of `notifications`, so they retry next run.
            connection.rollback()
            print(f"[notify] user {user['id']} failed: {type(e).__name__}: {e}")
            continue

    # Deliberately not in a finally: if we never reach here, finished_at should
    # stay NULL. That's the crash signal, not a bug to paper over.
    connection.execute(
        "UPDATE runs SET finished_at = datetime('now'), fetched = ?, kept = ?, inserted = ?, "
        "notified = ?, source_errors = ?, per_source = ?, error_detail = ? WHERE id = ?",
        (
            fetch.fetched,
            len(fetch.jobs),
            inserted,
            notified,
            len(fetch.errors),
            json.dumps(fetch.per_source),
            json.dumps(fetch.errors) if fetch.errors else None,
            run_id,
        ),
    )
    connection.commit()
    connection.close()


def seed():
    """One-time: record all currently-open jobs as 'seen' (no alerts), so the bot
    only alerts on jobs that appear AFTER setup."""
    init_db()
    connection = get_connection()
    seen = _fetch_all().jobs
    for j in seen:
        connection.execute(
            "INSERT OR IGNORE INTO jobs(source, external_id, title, company, description, url, location, status) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
            (j.source, j.external_id, j.title, j.company, j.description, j.url, j.location, "seen"),
        )
    connection.commit()
    connection.close()
