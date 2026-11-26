import json
import time
from dataclasses import dataclass, field

from bot.db import init_db, get_connection, get_meta, set_meta
from bot.sources.greenhouse import GreenhouseSource
from bot.sources.lever import LeverSource
from bot.sources.ashby import AshbySource
from bot.sources.careersgov import CareersGovSource
from bot.sources.workday import WorkdaySource, parse_tenants
from bot.config import (
    GREENHOUSE_BOARDS,
    LEVER_COMPANIES,
    ASHBY_BOARDS,
    CAREERSGOV_ENABLED,
    CAREERSGOV_DATA_URL,
    WORKDAY_ENABLED,
    WORKDAY_TENANTS_FILE,
    WORKDAY_REQUEST_DELAY,
    WORKDAY_MAX_PAGES,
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

# Sources with their own cron entry, left out of a bare `main.py` pass. Polling
# Workday from both meant ~5 sweeps/hour and every wd3 tenant 429ing.
OWN_CADENCE = {"workday"}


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


WORKDAY_SKIPPED_KEY = "workday_skipped"
WORKDAY_SKIPPED_SINCE_KEY = "workday_skipped_since"

# Non-SG interns never reach `jobs`, so they'd otherwise cost a detail GET every
# run forever (Mastercard alone: 27 wasted requests a pass). Remembering them in
# `meta` fixes that, but a requisition CAN be relocated to Singapore, and a path
# remembered permanently would make that move invisible until the req is
# reposted under a new externalPath. So the blob is dropped weekly: the cost is
# one redundant sweep of detail fetches every seven days, against never noticing
# a relocation. The window is fixed, not sliding -- the timestamp is written when
# the blob is cleared, never when paths are appended, or a busy source would keep
# pushing expiry out of reach.
WORKDAY_SKIPPED_TTL_SECONDS = 7 * 24 * 3600


def _load_workday_skips(connection) -> set[str]:
    """Location-gate rejects still inside the TTL, clearing the blob when it expires.

    Every failure path returns an empty set, never a populated one: an unreadable
    blob must degrade to fetching everything (wasted requests) rather than
    skipping everything (missed jobs).
    """
    now = int(time.time())
    try:
        since = int(get_meta(connection, WORKDAY_SKIPPED_SINCE_KEY))
    except (TypeError, ValueError):
        since = 0                    # never set, or corrupt -> force a refresh
    if now - since >= WORKDAY_SKIPPED_TTL_SECONDS:
        set_meta(connection, WORKDAY_SKIPPED_KEY, "[]")
        set_meta(connection, WORKDAY_SKIPPED_SINCE_KEY, str(now))
        connection.commit()
        return set()

    try:
        parsed = json.loads(get_meta(connection, WORKDAY_SKIPPED_KEY) or "[]")
    except ValueError:
        return set()
    if not isinstance(parsed, list):
        return set()
    return {p for p in parsed if isinstance(p, str) and p}


def _record_workday_skips(paths: set[str]) -> None:
    """Remember externalPaths the location gate just dropped."""
    if not paths:
        return
    try:
        connection = get_connection()
    except Exception as e:
        print(f"[workday] skip-cache write failed: {type(e).__name__}: {e}")
        return
    try:
        merged = _load_workday_skips(connection) | paths
        set_meta(connection, WORKDAY_SKIPPED_KEY, json.dumps(sorted(merged)))
        if get_meta(connection, WORKDAY_SKIPPED_SINCE_KEY) is None:
            set_meta(connection, WORKDAY_SKIPPED_SINCE_KEY, str(int(time.time())))
        connection.commit()
        print(f"[workday] location-skipped {len(paths)} new path(s); "
              f"{len(merged)} remembered until the weekly clear")
    except Exception as e:
        print(f"[workday] skip-cache write failed: {type(e).__name__}: {e}")
    finally:
        connection.close()


def _known_workday_ids() -> set[str]:
    """externalPaths WorkdaySource can skip the detail request for.

    Two reasons a path is here: it is already stored in `jobs`, or the location
    gate rejected it recently. Both mean re-fetching its detail payload cannot
    change any outcome. The source stays DB-free on purpose, so both lookups live
    here. A failure yields an empty set: the cost is redundant fetches, never a
    missed job.
    """
    try:
        connection = get_connection()
    except Exception as e:
        print(f"[workday] known-id lookup failed: {type(e).__name__}: {e}")
        return set()
    try:
        rows = connection.execute(
            "SELECT external_id FROM jobs WHERE source = 'workday'"
        ).fetchall()
        return {row["external_id"] for row in rows} | _load_workday_skips(connection)
    except Exception as e:
        print(f"[workday] known-id lookup failed: {type(e).__name__}: {e}")
        return set()
    finally:
        connection.close()


class UnknownSourceError(ValueError):
    """A requested source name is not configured, or its feature flag is off."""


def _source_factories() -> dict[str, callable]:
    """Every source enabled by config, as name -> zero-arg constructor.

    Factories rather than instances: validating a name must not pay the cost of
    building a source we may not run (WorkdaySource reads the tenant file and
    queries the DB). Keys match _source_name() -- tests/test_partial_runs.py
    pins that so the two can't drift.
    """
    factories: dict[str, callable] = {
        "greenhouse": lambda: GreenhouseSource(GREENHOUSE_BOARDS),
        "lever": lambda: LeverSource(LEVER_COMPANIES),
        "ashby": lambda: AshbySource(ASHBY_BOARDS),
    }
    if CAREERSGOV_ENABLED:
        factories["careersgov"] = lambda: CareersGovSource(CAREERSGOV_DATA_URL)
    if WORKDAY_ENABLED:
        factories["workday"] = lambda: WorkdaySource(
            parse_tenants(WORKDAY_TENANTS_FILE), _known_workday_ids(),
            request_delay=WORKDAY_REQUEST_DELAY, max_pages=WORKDAY_MAX_PAGES,
        )
    return factories


def _select_sources(factories: dict[str, callable],
                    only: set[str] | None) -> list[str]:
    """Resolve `only` against what is actually enabled, or raise.

    An unmatched name is an error, never an empty run: "fetched nothing because
    the flag is off" and "fetched nothing because there was nothing" look
    identical downstream, and only one of them is a misconfiguration.
    """
    if only is None:
        return list(factories)
    unknown = sorted(set(only) - set(factories))
    if unknown:
        raise UnknownSourceError(
            f"unknown or disabled source(s): {', '.join(unknown)}. "
            f"Enabled right now: {', '.join(sorted(factories)) or '(none)'}. "
            f"An off-by-default source needs its flag set (e.g. WORKDAY_ENABLED=true)."
        )
    return [name for name in factories if name in only]


def _fetch_all(only: set[str] | None = None) -> FetchResult:
    """Fetch + normalize jobs from every configured source.

    Greenhouse / Lever / Ashby are always on; Careers@Gov and Workday are
    included only when their flags are true (audit + seed before enabling --
    see README). `only` restricts the pass to the named sources so an expensive
    source can run on its own cron cadence; None means every enabled source,
    which is what seed() and a bare `main.py` want."""
    factories = _source_factories()
    result = FetchResult()
    for name in _select_sources(factories, only):
        src = factories[name]()
        fetched = src.fetch()
        result.errors.extend(getattr(src, "errors", []))
        result.fetched += len(fetched)
        # source-aware location filter (SG-only for worldwide boards, bypass for Careers@Gov)
        kept, dropped = [], []
        for job in fetched:
            (kept if _location_allowed(job) else dropped).append(job)
        result.jobs.extend(kept)
        if name == "workday":
            # Workday-specific because only Workday pays a per-posting request to
            # learn a location; the other sources get it free in their listing.
            _record_workday_skips({j.external_id for j in dropped})
        # Three numbers, because none of them alone can diagnose a source:
        #   raw     -- postings SEEN, before cache/intern/location filtering.
        #              This is the liveness signal: Workday drops already-known
        #              postings before returning them, so a healthy tenant
        #              legitimately returns 0 and only `raw` still separates
        #              "nothing new today" from "the board is dead".
        #   fetched -- what the source handed back to the pipeline.
        #   kept    -- survivors of the location gate; the worldwide boards
        #              legitimately keep 0 most passes.
        # Which KEYS are present also records which sources this run covered --
        # health.anomalies() reads that to tell "not run" from "returned zero".
        result.per_source.update(_breakdown(src, name, fetched, kept))
    return result


def _breakdown(src, name: str, fetched: list[Job],
               kept: list[Job]) -> dict[str, dict]:
    """Per-key counters for one source's pass.

    A source may split itself across sub-keys by exposing `breakdown` (what it
    SAW per key, which only it knows) and `report_key` (which key a returned job
    belongs to). Workday does, one key per tenant, so a single dead bank cannot
    hide behind three live ones. Sources that don't opt in report one key -- and
    since they return everything they saw, raw == fetched for them.
    """
    seen = getattr(src, "breakdown", None)
    key_of = getattr(src, "report_key", None)
    # Checked by type, not truthiness: a source that doesn't opt in must fall
    # through to the single-key form rather than produce an empty breakdown,
    # which health.py would read as "this run covered nothing".
    if not isinstance(seen, dict) or not seen or not callable(key_of):
        return {name: {"raw": len(fetched), "fetched": len(fetched), "kept": len(kept)}}

    entries = {
        key: {"raw": info.get("raw", 0), "fetched": 0, "kept": 0,
              **({"truncated": True} if info.get("truncated") else {})}
        for key, info in seen.items()
    }
    for jobs, field_name in ((fetched, "fetched"), (kept, "kept")):
        for job in jobs:
            entry = entries.get(key_of(job))
            if entry is not None:
                entry[field_name] += 1
    return entries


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


def run(only: set[str] | None = None):
    if only is None:
        only = set(_source_factories()) - OWN_CADENCE
    # Validated before ANY side effect -- no DB file, no runs row. A bad source
    # name must not leave an unfinished run behind for the health check to read
    # as "crashing mid-pass".
    _select_sources(_source_factories(), only)

    init_db()
    connection = get_connection()

    # Committed up front, on its own: if this run dies, finished_at stays NULL,
    # which is how the health check tells "crashed mid-run" from "never ran".
    # Leaving it uncommitted wouldn't work -- the per-user rollback below would
    # wipe it when an unrelated user fails.
    run_id = connection.execute("INSERT INTO runs DEFAULT VALUES").lastrowid
    connection.commit()

    fetch = _fetch_all(only)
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
