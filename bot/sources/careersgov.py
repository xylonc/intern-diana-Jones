"""Careers@Gov job source: Singapore public-service internships.

Unlike Greenhouse / Lever / Ashby (one live JSON API per company), Careers@Gov
is served as one big published JSON snapshot maintained by OpenGovSG:

    https://raw.githubusercontent.com/opengovsg/careersgovsg-jobs-data/main/data/job-listings.json

It is a bare JSON array (~10-15 MB). Every listing carries a `platform` field
naming the *underlying* ATS the government agency actually posted on (hrp,
greenhouse, workable, ...). We never hit those ATSs directly; instead we
reconstruct the canonical jobs.careers.gov.sg (or apply.workable.com) link from
the identifiers in the record. A record whose link cannot be built is dropped,
because a Telegram alert with no application URL is useless.

Careers@Gov is treated as a Singapore-native source: many valid records have an
empty `location`, so the pipeline bypasses the Singapore location filter for
this source only (see bot/pipeline._location_allowed).
"""
import html
import re

import requests

from bot.sources.base import BoardResult, Job, Source, board_key, describe_error

# Careers@Gov's own "Internship" employment-type code. Present on records the
# platform itself has already classified as internships.
INTERN_EMPLOYMENT_CODE = "0005"


def clean(text) -> str:
    """Entity-escaped HTML -> plain text (mirrors greenhouse._clean_html).

    Order matters: unescape FIRST (&lt;p&gt; -> <p>), then strip tags, then
    collapse whitespace. Handles None/non-str safely.
    """
    text = html.unescape(str(text) if text is not None else "")
    text = re.sub(r"<[^>]+>", " ", text)          # drop HTML tags
    return re.sub(r"\s+", " ", text).strip()      # collapse whitespace runs


def build_description(raw: dict) -> str:
    """Combine the three body fields into one cleaned description string.

    Used by the keyword matcher and shown as a shortened Telegram snippet, so it
    must be plain text with no HTML and no null-field crashes.
    """
    return " ".join(
        part
        for part in (
            clean(raw.get("jobDescription")),
            clean(raw.get("jobResponsibilities")),
            clean(raw.get("jobRequirements")),
        )
        if part
    )


def looks_like_intern(raw: dict) -> bool:
    """True only for genuine internship records.

    Deliberately NARROWER than base.INTERN_TYPES, which treats every contract /
    temporary / part-time role as intern-like -- the public service posts a huge
    volume of those. We accept a record only when the platform itself flags it as
    an internship, or the title literally says "intern"/"internship" as a whole
    word.

    We do NOT scan the description for "internship": a lecturer/manager role can
    mention supervising interns or running an internship programme without being
    one.
    """
    employment_type = str(raw.get("employmentType") or "")
    employment_code = str(raw.get("employmentTypeCode") or "")
    title = str(raw.get("jobTitle") or "")

    normalized_type = re.sub(r"[^a-z]", "", employment_type.lower())

    return (
        employment_code == INTERN_EMPLOYMENT_CODE
        or normalized_type in {"intern", "internship"}
        or re.search(r"\b(intern|internship)\b", title, re.IGNORECASE) is not None
    )


def build_job_url(raw: dict) -> str:
    """Reconstruct the canonical application URL from the record's identifiers.

    The link shape depends on the underlying `platform`. Returns "" when the
    platform is unknown or the identifiers needed for that platform are missing;
    the caller drops such records (Telegram alerts require a real link).
    """
    platform = str(raw.get("platform") or "").strip().lower()
    job_id = str(raw.get("jobId") or "").strip()
    posting_no = str(raw.get("postingNo") or "").strip()

    if platform == "hrp":
        # HRP needs both the numeric jobId and the posting UUID.
        if job_id and posting_no:
            return f"https://jobs.careers.gov.sg/jobs/hrp/{job_id}/{posting_no}"
        return ""

    if platform == "greenhouse":
        # Greenhouse listings key on jobId; postingNo is empty here.
        if job_id:
            return f"https://jobs.careers.gov.sg/jobs/greenhouse/{job_id}?gh_jid={job_id}"
        return ""

    if platform == "workable":
        # For Workable, jobId is the account (e.g. "psd-sg"), NOT the job; the
        # individual posting is identified by postingNo on apply.workable.com.
        # (This is WorkABLE -- do not confuse it with the future Workday source.)
        if posting_no:
            return f"https://apply.workable.com/j/{posting_no}"
        return ""

    return ""


def build_external_id(raw: dict) -> str:
    """Documented combined identifier: platform:jobId:postingNo.

    Feeds the UNIQUE(source, external_id) dedup key. Each part is normalised to a
    string; a part may legitimately be empty for a given platform (e.g. postingNo
    for greenhouse, jobId semantics for workable).
    """
    platform = str(raw.get("platform") or "").strip()
    job_id = str(raw.get("jobId") or "").strip()
    posting_no = str(raw.get("postingNo") or "").strip()
    return f"{platform}:{job_id}:{posting_no}"


def record_to_job(raw: dict) -> Job | None:
    """Convert one raw Careers@Gov record into a Job, or None if it can't be used.

    A record is unusable (returns None) when it has no title or no constructible
    application URL. Both gates matter: an alert needs something to show and
    something to click.
    """
    title = str(raw.get("jobTitle") or "").strip()
    if not title:
        return None

    url = build_job_url(raw)
    if not url:
        return None

    return Job(
        source="careersgov",
        external_id=build_external_id(raw),
        title=title,
        company=raw.get("agency") or "",
        url=url,
        location=raw.get("location") or "",
        description=build_description(raw),
        employment_type=raw.get("employmentType") or "",
        raw=raw,
    )


class CareersGovSource(Source):
    """Fetches internship listings from the published Careers@Gov snapshot."""

    def __init__(self, data_url: str):
        self.data_url = data_url

    def fetch_boards(self) -> list[BoardResult]:
        """Download the snapshot; the whole feed is ONE board, "feed".

        Any top-level failure (network, HTTP status, bad JSON, non-list body) is
        logged with a token-free message and yields ok=False so Greenhouse, Lever
        and Ashby still complete. A malformed record fails the same way on every
        fetch, so skipping it does not make the feed incomplete.
        """
        self.errors = []
        key = board_key("careersgov", self.data_url)

        def failed(err: str) -> list[BoardResult]:
            self.errors.append(err)
            return [BoardResult(key, ok=False, error=err)]

        try:
            resp = requests.get(self.data_url, timeout=30)
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            print(f"[careersgov] fetch failed: {type(e).__name__}: {e}")
            return failed(f"careersgov: {describe_error(e)}")

        if not isinstance(data, list):
            print("[careersgov] fetch failed: response body is not a JSON list")
            return failed("careersgov: body is not a JSON list")

        total = len(data)
        candidates = 0
        retained = 0
        skipped_invalid = 0
        jobs: list[Job] = []

        for raw in data:
            if not isinstance(raw, dict) or not looks_like_intern(raw):
                continue
            candidates += 1
            try:
                job = record_to_job(raw)
            except Exception:
                # a single weird record must not sink the whole source
                job = None
            if job is None:
                skipped_invalid += 1
                continue
            job.board = key
            jobs.append(job)
            retained += 1

        print(
            f"[careersgov] fetched={total} internship_candidates={candidates} "
            f"retained={retained} skipped_invalid={skipped_invalid}"
        )
        return [BoardResult(key, ok=True, complete=True, jobs=jobs)]
