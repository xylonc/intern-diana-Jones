"""Audit the Careers@Gov dataset WITHOUT touching production.

Read-only: it never opens the SQLite database and never sends a Telegram
message. Run it before enabling the source (and before seeding) to eyeball how
many internships it would surface and whether the reconstructed links look sane:

    python verify_careersgov.py

It reuses the bot's own source helpers (build_job_url / looks_like_intern /
record_to_job) so its counts match what the live pipeline would ingest.

Exit codes:
    0  dataset fetched, is a list, and produced at least one valid URL
    1  dataset could not be fetched, or was not a JSON list, or zero valid URLs
       were built despite internship candidates existing
"""
from __future__ import annotations

import sys
from collections import Counter

import requests

from bot.config import CAREERSGOV_DATA_URL
from bot.sources.careersgov import (
    build_job_url,
    looks_like_intern,
    record_to_job,
)

SAMPLE_LIMIT = 15


def main() -> int:
    print(f"Fetching Careers@Gov dataset:\n  {CAREERSGOV_DATA_URL}\n", file=sys.stderr)
    try:
        resp = requests.get(CAREERSGOV_DATA_URL, timeout=30)
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        print(f"[careersgov] fetch failed: {type(e).__name__}: {e}")
        return 1

    if not isinstance(data, list):
        print("[careersgov] error: response body is not a JSON list")
        return 1

    total = len(data)
    candidates = 0
    valid = 0
    skipped_invalid = 0

    by_platform: Counter[str] = Counter()
    by_agency: Counter[str] = Counter()
    samples: list[tuple[str, str, str, str]] = []

    for raw in data:
        if not isinstance(raw, dict) or not looks_like_intern(raw):
            continue
        candidates += 1
        try:
            job = record_to_job(raw)
        except Exception:
            job = None
        if job is None:
            skipped_invalid += 1
            continue
        valid += 1
        by_platform[str(raw.get("platform") or "?").lower()] += 1
        by_agency[job.company or "(no agency)"] += 1
        if len(samples) < SAMPLE_LIMIT:
            samples.append(
                (job.title, job.company, job.employment_type, job.url)
            )

    print("=== Careers@Gov audit ===")
    print(f"total records in dataset : {total}")
    print(f"internship candidates    : {candidates}")
    print(f"valid normalised jobs    : {valid}")
    print(f"skipped invalid records  : {skipped_invalid}  (missing title or unbuildable URL)")

    print("\n--- counts by underlying platform ---")
    for platform, count in by_platform.most_common():
        print(f"  {platform:<12} {count}")

    print("\n--- counts by agency (top 20) ---")
    for agency, count in by_agency.most_common(20):
        print(f"  {count:>4}  {agency}")

    print(f"\n--- sample jobs (up to {SAMPLE_LIMIT}) ---")
    for title, agency, employment_type, url in samples:
        print(f"  • {title}")
        print(f"      agency: {agency}")
        print(f"      type  : {employment_type or '(none)'}")
        print(f"      url   : {url}")

    # A dataset with internship candidates but zero buildable URLs almost
    # certainly means the platform/URL logic has drifted from the data schema --
    # fail loudly rather than silently enabling a source that surfaces nothing.
    if candidates > 0 and valid == 0:
        print(
            "\n[careersgov] error: internship candidates exist but zero valid "
            "URLs were constructed -- URL builder may be out of date."
        )
        return 1

    print("\nOK: dataset looks usable. Seed before enabling (see README).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
