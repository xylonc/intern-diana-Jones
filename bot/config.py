"""Configuration loaded from environment / .env.

Every tunable lives here so the rest of the code never calls os.getenv
directly. load_dotenv() reads a local .env file (gitignored) into the
process environment, keeping secrets out of the repo.
"""
import os

from dotenv import load_dotenv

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


def _bool(name: str, default: bool = False) -> bool:
    """Parse a boolean env var from common true-ish spellings (1/true/yes/on).

    Anything else -- including unset -- is False (via `default`), so a source
    stays OFF unless explicitly switched on.
    """
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
GREENHOUSE_BOARDS = _list("GREENHOUSE_BOARDS")
LEVER_COMPANIES = _list("LEVER_COMPANIES")
ASHBY_BOARDS = _list("ASHBY_BOARDS")
KEYWORDS = [k.lower() for k in _list("KEYWORDS")]
DB_PATH = os.getenv("DB_PATH", "jobs.db")

# Health check. STALE_HOURS: how long without a completed run before the daily
# report flags it (should comfortably exceed the pipeline's cron interval).
HEALTH_STALE_HOURS = _int("HEALTH_STALE_HOURS", 3)
HEALTH_RETENTION_DAYS = _int("HEALTH_RETENTION_DAYS", 30)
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
