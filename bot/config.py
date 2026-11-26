"""Configuration loaded from environment / .env.

Every tunable lives here so the rest of the code never calls os.getenv
directly. load_dotenv() reads a local .env file (gitignored) into the
process environment, keeping secrets out of the repo.
"""
import os
import sys

from dotenv import load_dotenv

from bot.sources.base import board_key

load_dotenv()


def _list(name: str) -> list[str]:
    raw = os.getenv(name, "")

    companies_pre_stripped = raw.split(",")
    companies = []
    for s in companies_pre_stripped:
        s = s.strip()
        if s != "":
            companies.append(s)
    return companies


def _int(name: str, default: int) -> int:
    """Parse an int env var, falling back to `default` if unset or malformed."""
    try:
        return int(os.getenv(name, "").strip())
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "").strip())
    except ValueError:
        return default


def _bool(name: str, default: bool = False) -> bool:
    """Parse a boolean env var from common true-ish spellings (1/true/yes/on).

    Anything else -- including unset -- is False (via `default`), so a source
    stays OFF unless explicitly switched on.
    """
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _merge_boards_file(boards: dict[str, list[str]], path: str) -> None:
    """Append `ats:slug` lines from `path` onto the env-var lists, in place,
    skipping duplicates. Malformed lines are reported, never fatal."""
    with open(path, encoding="utf-8") as fh:
        for n, line in enumerate(fh, 1):
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            ats, sep, slug = line.partition(":")
            ats, slug = ats.strip().lower(), slug.strip()
            if not sep or not slug or ats not in boards:
                print(f"[config] {path}:{n}: skipping malformed line {line!r}",
                      file=sys.stderr)
                continue
            if board_key(ats, slug) not in {board_key(ats, s) for s in boards[ats]}:
                boards[ats].append(slug)


TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
GREENHOUSE_BOARDS = _list("GREENHOUSE_BOARDS")
LEVER_COMPANIES = _list("LEVER_COMPANIES")
ASHBY_BOARDS = _list("ASHBY_BOARDS")

# Optional shared board pool produced by harvest_boards.py, merged with the env
# vars above. Unset -> behaviour is exactly the env-only lists.
BOARDS_FILE = os.getenv("BOARDS_FILE", "").strip()
if BOARDS_FILE:
    _boards = {"greenhouse": GREENHOUSE_BOARDS, "lever": LEVER_COMPANIES,
               "ashby": ASHBY_BOARDS}
    if os.path.exists(BOARDS_FILE):
        _merge_boards_file(_boards, BOARDS_FILE)
    else:
        # Set-but-missing must be loud: silently falling back to the env lists
        # would look exactly like a quiet market.
        print(f"[config] BOARDS_FILE={BOARDS_FILE!r} not found -- using env vars only",
              file=sys.stderr)
    # Same slug on two ATSs is usually one company -> every SG role alerted twice,
    # because `source` is part of the jobs dedup key.
    _seen: dict[str, str] = {}
    for _ats, _slugs in _boards.items():
        for _slug in _slugs:
            if _slug.lower() in _seen:
                print(f"[config] warning: {_slug!r} is on both {_seen[_slug.lower()]} "
                      f"and {_ats} -- likely double alerts", file=sys.stderr)
            _seen[_slug.lower()] = _ats
    print("[config] boards: " + ", ".join(f"{a}={len(s)}" for a, s in _boards.items()),
          file=sys.stderr)
KEYWORDS = [k.lower() for k in _list("KEYWORDS")]
DB_PATH = os.getenv("DB_PATH", "jobs.db")

# Health check. STALE_HOURS: how long without a completed run before the daily
# report flags it (should comfortably exceed the pipeline's cron interval).
HEALTH_STALE_HOURS = _int("HEALTH_STALE_HOURS", 3)
HEALTH_RETENTION_DAYS = _int("HEALTH_RETENTION_DAYS", 30)
# Per-source: flag an enabled source whose latest completed pass is older than
# this. Catches a cron line that stopped firing, or flock -n skipping every
# tick -- neither writes a runs row, so nothing else would notice.
HEALTH_SOURCE_STALE_HOURS = _float("HEALTH_SOURCE_STALE_HOURS", 1.0)
HEALTH_WORKDAY_STALE_HOURS = _float("HEALTH_WORKDAY_STALE_HOURS", 3.0)
# Timestamps are stored UTC; shift them for display so the report reads in local time.
HEALTH_TZ_OFFSET_HOURS = _int("HEALTH_TZ_OFFSET_HOURS", 8)

# Careers@Gov (Singapore public-service internships). OFF by default: the source
# must be audited (verify_careersgov.py) and seeded before it is enabled, or the
# first pipeline run would blast the entire open backlog to every subscriber.
CAREERSGOV_ENABLED = _bool("CAREERSGOV_ENABLED", False)
CAREERSGOV_DATA_URL = os.getenv(
    "CAREERSGOV_DATA_URL",
    "https://raw.githubusercontent.com/"
    "opengovsg/careersgovsg-jobs-data/"
    "main/data/job-listings.json",
)

# Workday. OFF by default for the same reason as Careers@Gov, only more so: a
# single Workday tenant carries 1000+ open postings, so an un-seeded first run
# would blast its entire intern backlog to every subscriber. Audit with
# verify_workday.py, then seed, then enable.
#
# Tenants are triples (tenant/dc/site), not single-token slugs, so they live in
# a file rather than a comma-separated env var. Read them off a company's
# careers URL: https://<tenant>.<dc>.myworkdayjobs.com/<locale>/<site>
WORKDAY_ENABLED = _bool("WORKDAY_ENABLED", False)
WORKDAY_TENANTS_FILE = os.getenv("WORKDAY_TENANTS_FILE", "workday.txt")
# Seconds between requests to the same Workday datacenter. Every wd3 tenant was
# 429ing on every pass before this existed.
WORKDAY_REQUEST_DELAY = _float("WORKDAY_REQUEST_DELAY", 1.5)
# Hard page cap per tenant (20 postings a page). Hitting it marks the tenant
# incomplete, so it must comfortably exceed the largest tenant (OCBC: 63).
WORKDAY_MAX_PAGES = _int("WORKDAY_MAX_PAGES", 100)
