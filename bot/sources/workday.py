"""Workday job source: fetch internships from public Workday (CXS) tenants.

Workday is multi-tenant: every employer is addressed by a *triple* --
tenant / datacenter / site -- not a single slug like Greenhouse or Lever:

    https://<tenant>.<dc>.myworkdayjobs.com/<locale>/<site>

Two endpoints are used, both no-auth:

  list   POST .../wday/cxs/{tenant}/{site}/jobs
         body {"appliedFacets": {}, "limit": 20, "offset": N, "searchText": ""}
         -> {"jobPostings": [...], "total": N, "facets": [...]}
  detail GET  .../wday/cxs/{tenant}/{site}{externalPath}

The listing carries no description and no trustworthy location, so intern-titled
postings get a second request to the detail endpoint. Everything below was
confirmed against live payloads by verify_workday.py -- see that script to
re-audit a tenant before adding it.

searchText is deliberately left empty. It does filter server-side and loses no
intern titles, but only cuts volume ~40% and makes us depend on Workday's
full-text behaviour, which we do not control.
"""
import re
import time
from dataclasses import dataclass

import requests

from bot.sources.base import BoardResult, Job, Source, board_key, describe_error
from bot.sources.careersgov import clean

LIST_URL = "https://{tenant}.{dc}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs"
# externalPath already begins with "/job/", so it is appended verbatim.
# Inserting an extra "/job" first returns HTTP 406.
DETAIL_URL = "https://{tenant}.{dc}.myworkdayjobs.com/wday/cxs/{tenant}/{site}{path}"
PUBLIC_URL = "https://{tenant}.{dc}.myworkdayjobs.com/en-US/{site}{path}"

# `limit` is capped at 20 server-side; anything larger is rejected with a bare
# HTTP 400. Offset paging is the only way past 20.
PAGE_LIMIT = 20
# Paging normally stops at the reported total or a short page. The cap exists so
# a runaway tenant can't hang a run; hitting it means OUR limit cut the sweep
# short, so the result is incomplete. OCBC needs 63 pages (1242 postings).
MAX_PAGES = 100
TIMEOUT = 30      # 30s, not 10s: matches greenhouse.py, slow first byte is common

RETRY_AFTER_DEFAULT = 10.0
RETRY_AFTER_CAP = 60.0

# Indirection so tests can drive pacing and Retry-After without real waits.
_sleep = time.sleep
_clock = time.monotonic

HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
}

INTERN_RE = re.compile(r"\b(intern|internship)\b", re.IGNORECASE)


class RateLimited(Exception):
    """A request was still 429 after one Retry-After wait.

    `challenge` marks a 429 that is really a bot-management page (HTML body,
    no Retry-After) rather than a rate limit. Waiting does not clear those, and
    the health digest should say which one it is.
    """

    def __init__(self, msg: str, challenge: bool = False):
        super().__init__(msg)
        self.challenge = challenge


def _is_challenge(resp) -> bool:
    headers = getattr(resp, "headers", None) or {}
    return "text/html" in str(headers.get("Content-Type", "")).lower()


def rate_host(t: "Tenant") -> str:
    """The unit Workday rate-limits on, for pacing and skip-on-429.

    Not the literal hostname: every tenant has its own subdomain
    (dbs.wd3.myworkdayjobs.com), so per-hostname pacing would never space two
    tenants apart. The 429s cluster by datacenter -- every wd3 tenant failing
    while wd102 is fine -- so that is the key.
    """
    return f"{t.dc.lower()}.myworkdayjobs.com"


def _retry_after(resp) -> float:
    """Seconds to wait from a 429's Retry-After header (delta-seconds form only).

    An HTTP-date or garbage value falls back to the default rather than raising:
    a malformed header must not turn a recoverable 429 into a crash.
    """
    raw = (getattr(resp, "headers", None) or {}).get("Retry-After")
    try:
        return min(max(float(raw), 0.0), RETRY_AFTER_CAP)
    except (TypeError, ValueError):
        return RETRY_AFTER_DEFAULT


@dataclass(frozen=True)
class Tenant:
    tenant: str
    dc: str
    site: str

    @property
    def name(self) -> str:
        return f"{self.tenant}/{self.dc}/{self.site}"


def parse_tenants(path: str) -> list[Tenant]:
    """Read `tenant/dc/site` lines from a file, honouring '# comments' and blanks.

    A malformed line is logged and skipped, never raised: one typo must not stop
    the other tenants being fetched. An unreadable file yields [] for the same
    reason -- the source then contributes nothing rather than sinking the run.
    """
    tenants: list[Tenant] = []
    try:
        with open(path, encoding="utf-8") as fh:
            lines = list(enumerate(fh, 1))
    except OSError as e:
        print(f"[workday] cannot read {path!r}: {type(e).__name__}: {e}")
        return []

    for lineno, line in lines:
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split("/")]
        if len(parts) != 3 or not all(parts):
            print(f"[workday] skipping {path}:{lineno}: expected 'tenant/dc/site', got {line!r}")
            continue
        tenants.append(Tenant(*parts))
    return tenants


def looks_like_intern(title: str) -> bool:
    """Title-only, whole-word intern detection.

    Deliberately NOT base.is_intern_type: jobPostingInfo.timeType reads
    "Full time" on confirmed internships, so the structured field lies. And
    deliberately not the description either -- a manager req can mention
    supervising interns without being one. Same call careersgov makes.
    """
    return INTERN_RE.search(str(title or "")) is not None


def build_location(info: dict) -> str:
    """Normalise a detail payload's location into a Singapore-bearing string.

    BOTH tests are needed; neither alone is complete, and this is not redundant:
      * all 4 UOB survivors read location='Central Region (City Area)' with no
        "Singapore" anywhere -- only country.descriptor rescues them;
      * one OCBC survivor has country absent entirely and location='OCBC
        Singapore' -- only the substring test rescues it.
    Non-SG roles keep their raw location and are dropped later by
    pipeline._location_allowed, which stays untouched.
    """
    location = str(info.get("location") or "").strip()
    country = str((info.get("country") or {}).get("descriptor") or "").strip() \
        if isinstance(info.get("country"), dict) else ""

    # Present only when a req genuinely spans extra sites (1 posting in 58);
    # absence is normal, not an error.
    extras = [str(x).strip() for x in (info.get("additionalLocations") or [])
              if str(x).strip()]

    joined = " | ".join(p for p in [location, *extras] if p)
    if "singapore" in joined.lower():
        return joined
    if country.lower() == "singapore":
        return f"{joined}, Singapore" if joined else "Singapore"
    return joined


def detail_to_job(tenant: Tenant, posting: dict, payload: dict) -> Job | None:
    """Build a Job from a listing entry plus its detail payload, or None."""
    info = payload.get("jobPostingInfo")
    if not isinstance(info, dict):
        return None

    path = str(posting.get("externalPath") or "")
    title = str(info.get("title") or posting.get("title") or "").strip()
    if not title or not path:
        return None

    return Job(
        source="workday",
        # externalPath, NOT jobPostingInfo.id. The opaque id is stable but lives
        # only in the detail payload, so it cannot key a cache whose whole point
        # is skipping that request. Trade-off: editing a req's title can change
        # externalPath and re-alert the job once. A bounded duplicate, never a
        # miss -- consistent with the send-then-log ordering in the README.
        external_id=path,
        title=title,
        company=tenant.tenant,
        url=PUBLIC_URL.format(tenant=tenant.tenant, dc=tenant.dc,
                              site=tenant.site, path=path),
        location=build_location(info),
        description=clean(info.get("jobDescription")),
        employment_type=str(info.get("timeType") or ""),
        raw={
            "externalPath": path,
            "jobPostingId": info.get("id"),
            "jobReqId": info.get("jobReqId"),
            "locationsText": posting.get("locationsText"),
            "postedOn": info.get("postedOn"),
            "country": (info.get("country") or {}).get("descriptor")
            if isinstance(info.get("country"), dict) else None,
        },
    )


class WorkdaySource(Source):
    """Fetches internship postings from one or more public Workday tenants.

    `known_external_ids` is an optimisation, not a correctness mechanism: any
    externalPath in it is skipped before its detail request and dropped from the
    result, because fetching it again cannot change any outcome. The pipeline
    fills it from two populations -- postings already stored in jobs.db (which
    INSERT OR IGNORE would discard) and postings the location gate recently
    rejected (which would be dropped again) -- and the per-tenant `skipped_known`
    counter below covers both. Pass None/empty to fetch everything (what seed()
    and verify_workday.py want).

    The source never touches the database itself -- the pipeline owns DB access
    and passes the set in. That purity is why verify_boards.py and seed() can
    call sources freely.
    """

    def __init__(self, tenants: list[Tenant], known_external_ids: set[str] | None = None,
                 request_delay: float = 0.0, max_pages: int = MAX_PAGES):
        self.tenants = tenants
        self.known_external_ids = known_external_ids or set()
        self.breakdown: dict[str, dict] = {}
        # Seconds between requests to the same rate_host(). 0 = unpaced; the
        # pipeline passes WORKDAY_REQUEST_DELAY.
        self.request_delay = request_delay
        self.max_pages = max_pages
        self._last_request: dict[str, float] = {}

    @staticmethod
    def report_key(job: Job) -> str:
        """Which breakdown bucket a returned job belongs to (job.company is the
        tenant). Must agree with the keys _record() writes."""
        return f"workday:{job.company}"

    def _record(self, t: Tenant, raw: int, truncated: bool) -> None:
        """Note how many postings a tenant SAW, before any filtering.

        `raw` is the liveness signal: the known-id cache means a healthy tenant
        legitimately *returns* nothing on most runs, so the returned count can no
        longer tell "nothing new today" from "this bank's board is dead". The
        walked count still can. A tenant that raised is recorded at raw 0 rather
        than omitted -- it was covered, and it failed, which is not the same as
        not having run.

        Two triples sharing a tenant name (different sites) merge into one
        bucket, so accumulate rather than overwrite.
        """
        entry = self.breakdown.setdefault(f"workday:{t.tenant}",
                                          {"raw": 0, "truncated": False})
        entry["raw"] += raw
        entry["truncated"] = entry["truncated"] or truncated

    def fetch_boards(self) -> list[BoardResult]:
        """One BoardResult per tenant triple; the triple is the board key."""
        self.errors = []
        self.breakdown = {}
        results: list[BoardResult] = []
        session = requests.Session()      # keep cookies across pages
        # A host that 429s through its retry is left alone for the rest of the
        # pass: hammering the remaining tenants would only extend the penalty.
        limited: dict[str, str] = {}      # host -> why

        def failed(t: Tenant, err: str) -> None:
            self._record(t, raw=0, truncated=False)
            self.errors.append(err)
            try:
                results.append(BoardResult(board_key("workday", t), ok=False, error=err))
            except ValueError:
                pass

        for t in self.tenants:
            host = rate_host(t)
            if host in limited:
                err = f"workday/{t.tenant}: skipped ({host} {limited[host]} this pass)"
                print(f"[workday] {err}")
                failed(t, err)
                continue
            try:
                key = board_key("workday", t)
                jobs, complete = self._fetch_tenant(session, t)
                for job in jobs:
                    job.board = key
                results.append(BoardResult(key, ok=True, complete=complete, jobs=jobs))
            except RateLimited as e:
                limited[host] = "bot-challenged" if e.challenge else "rate-limited"
                print(f"[workday] {t.name!r} {limited[host]} after retry: {e}")
                failed(t, f"workday/{t.tenant}: HTTPError 429"
                          + (" (bot challenge)" if e.challenge else ""))
            except Exception as e:
                # one dead triple must not sink the other tenants
                print(f"[workday] failed to fetch {t.name!r}: {type(e).__name__}: {e}")
                failed(t, f"workday/{t.tenant}: {describe_error(e)}")
        return results

    def _pace(self, host: str) -> None:
        last = self._last_request.get(host)
        if last is not None and self.request_delay > 0:
            gap = self.request_delay - (_clock() - last)
            if gap > 0:
                _sleep(gap)
        self._last_request[host] = _clock()

    def _request(self, session: requests.Session, method: str, url: str,
                 t: Tenant, **kwargs):
        """Paced request; on 429 honour Retry-After once, then give up."""
        host = rate_host(t)
        for attempt in (1, 2):
            self._pace(host)
            resp = getattr(session, method)(url, **kwargs)
            if resp.status_code != 429:
                return resp
            if attempt == 1:
                wait = _retry_after(resp)
                print(f"[workday] {t.name} got 429; waiting {wait:.0f}s before one retry")
                _sleep(wait)
        raise RateLimited(f"{host} still 429 after Retry-After",
                          challenge=_is_challenge(resp))

    def _fetch_tenant(self, session: requests.Session,
                      t: Tenant) -> tuple[list[Job], bool]:
        """-> (jobs, complete).

        Completeness counts only failures that can heal: an exception on a detail
        fetch. A posting with no externalPath or an unbuildable detail payload
        fails identically on every tick, so letting it block completeness would
        keep the tenant unseeded -- and silently swallowing its alerts -- forever.

        Hitting OUR page cap is incomplete: the postings past it exist and were
        never read, so an unseeded tenant must not seed on a partial backlog. A
        tenant larger than max_pages * PAGE_LIMIT therefore never seeds -- raise
        WORKDAY_MAX_PAGES rather than relaxing this. A limit Workday itself
        imposes (a short page before the reported total) ends paging normally
        and counts as complete.

        RateLimited propagates: a tenant cut off mid-sweep is not ok at all.
        """
        postings, total, capped = self._fetch_listing(session, t)
        self._record(t, raw=len(postings), truncated=capped)

        survivors = [p for p in postings if looks_like_intern(p.get("title"))]
        fresh = [p for p in survivors
                 if str(p.get("externalPath") or "") not in self.known_external_ids]

        jobs: list[Job] = []
        detail_failed = 0
        detail_errors = 0
        for posting in fresh:
            path = str(posting.get("externalPath") or "")
            if not path:
                detail_failed += 1
                continue
            try:
                payload = self._fetch_detail(session, t, path)
                job = detail_to_job(t, posting, payload)
            except RateLimited:
                raise
            except Exception as e:
                # a single unreadable posting must not sink its tenant
                detail_failed += 1
                detail_errors += 1
                print(f"[workday] {t.tenant}: detail failed for {path}: "
                      f"{type(e).__name__}: {e}")
                continue
            if job is not None:
                jobs.append(job)
            else:
                detail_failed += 1

        sg = sum(1 for j in jobs if "singapore" in j.location.lower())
        print(
            f"[workday] {t.name} fetched={len(postings)} of total={total} "
            f"intern={len(survivors)} skipped_known={len(survivors) - len(fresh)} "
            f"detail_fetched={len(fresh)} detail_failed={detail_failed} sg={sg}"
        )
        if capped:
            # A truncated fetch that reads like a complete one is the failure
            # mode that already bit the audit once -- say so with the numbers.
            print(f"[workday] WARNING {t.name} TRUNCATED at the {self.max_pages}-page cap: "
                  f"read {len(postings)} of {total} postings; the rest were not seen.")
        return jobs, detail_errors == 0 and not capped

    def _fetch_listing(self, session: requests.Session,
                       t: Tenant) -> tuple[list[dict], int | None, bool]:
        """Page by offset. Returns (postings, server total, hit_page_cap)."""
        url = LIST_URL.format(tenant=t.tenant, dc=t.dc, site=t.site)
        postings: list[dict] = []
        total: int | None = None

        for page in range(self.max_pages):
            body = {"appliedFacets": {}, "limit": PAGE_LIMIT,
                    "offset": page * PAGE_LIMIT, "searchText": ""}
            resp = self._request(session, "post", url, t,
                                 json=body, headers=HEADERS, timeout=TIMEOUT)
            resp.raise_for_status()
            data = resp.json()
            batch = data.get("jobPostings")
            if not isinstance(batch, list):
                raise ValueError("response has no 'jobPostings' list")
            if total is None and isinstance(data.get("total"), int):
                total = data["total"]

            postings.extend(batch)
            # `total` bounds the loop but never replaces the short-page test:
            # it is the server's claim about the corpus, not a promise about
            # what these offsets will actually serve.
            if len(batch) < PAGE_LIMIT or (total is not None and len(postings) >= total):
                return postings, total, False

        return postings, total, True

    def _fetch_detail(self, session: requests.Session, t: Tenant, path: str) -> dict:
        url = DETAIL_URL.format(tenant=t.tenant, dc=t.dc, site=t.site, path=path)
        resp = self._request(session, "get", url, t, headers=HEADERS, timeout=TIMEOUT)
        resp.raise_for_status()
        return resp.json()
