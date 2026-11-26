"""Grow the board pool from a public ATS directory, keeping only boards with a
Singapore presence.

Read-only with respect to the bot: never touches jobs.db, .env or crontab. It
hits the RAW public endpoints rather than the Source classes, because those
apply the intern filter and here we need every job to judge SG presence.

Data: LastRound AI ATS Company Directory (CC BY 4.0).

    python harvest_boards.py                 # full run (~10k requests)
    python harvest_boards.py --limit 50      # smoke test on the first 50 rows
    python harvest_boards.py --retry-errors  # re-check rows that failed transiently

Interrupt freely: every finished board is appended to harvest_results.csv and
skipped on the next run.
"""
from __future__ import annotations

import argparse
import csv
import os
import re
import sys
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, asdict, fields
from datetime import date, datetime, timezone

import requests

DIRECTORY_URL = (
    "https://datahub.io/lastroundai-hiring-data/lastroundai-hiring-data/_r/-/"
    "ats-directory/lastroundai-ats-company-directory-2026-08.csv"
)
DIRECTORY_CACHE = "lastround_ats_directory.csv"
ATTRIBUTION = (
    "LastRound AI ATS Company Directory (Aug 2026 snapshot), CC BY 4.0, "
    "https://datahub.io/lastroundai-hiring-data/lastroundai-hiring-data"
)

ENDPOINTS = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs",
    "lever": "https://api.lever.co/v0/postings/{slug}?mode=json",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{slug}",
}
USER_AGENT = (
    "intern-diana-jones-harvester/1.0 "
    "(one-off read-only board survey for a Singapore internship alert bot)"
)

SG_RE = re.compile(r"\b(singapore|sg)\b", re.IGNORECASE)
INTERN_RE = re.compile(r"\b(intern|internship|co-op)\b", re.IGNORECASE)

LEGAL_SUFFIXES = {
    "inc", "incorporated", "llc", "ltd", "limited", "pte", "plc", "corp",
    "corporation", "co", "company", "gmbh", "ag", "sa", "bv", "pty", "holdings",
}


@dataclass
class Result:
    ats: str
    slug: str
    company_name: str
    resolved: bool
    http_status: int
    total_jobs: int
    sg_jobs: int
    sg_intern_jobs: int
    error: str
    attempts: int
    elapsed_s: float
    checked_at: str


RESULT_FIELDS = [f.name for f in fields(Result)]


# ---------------------------------------------------------------- locations

def _gh_locations(job: dict) -> list[str]:
    return [(job.get("location") or {}).get("name") or ""]


def _lever_locations(job: dict) -> list[str]:
    cats = job.get("categories") or {}
    return [cats.get("location") or ""] + list(cats.get("allLocations") or [])


def _ashby_locations(job: dict) -> list[str]:
    locs = [job.get("location") or ""]
    for sec in job.get("secondaryLocations") or []:
        # Observed as dicts ({"location": ...}); tolerate bare strings too.
        locs.append(sec.get("location", "") if isinstance(sec, dict) else str(sec))
    return locs


def _extract(ats: str, payload) -> list[tuple[str, list[str]]]:
    """-> [(title, [location strings])] for every job on the board."""
    if ats == "greenhouse":
        return [(j.get("title") or "", _gh_locations(j)) for j in payload.get("jobs", [])]
    if ats == "lever":
        return [(j.get("text") or "", _lever_locations(j)) for j in payload]
    if ats == "ashby":
        return [(j.get("title") or "", _ashby_locations(j)) for j in payload.get("jobs", [])]
    raise ValueError(f"unknown ats {ats!r}")


# ---------------------------------------------------------------- fetching

_local = threading.local()


def _session() -> requests.Session:
    # Sessions aren't guaranteed thread-safe; one per worker keeps connection reuse.
    if not hasattr(_local, "s"):
        _local.s = requests.Session()
        _local.s.headers["User-Agent"] = USER_AGENT
    return _local.s


def _check(ats: str, slug: str, company: str, timeout: float) -> Result:
    url = ENDPOINTS[ats].format(slug=requests.utils.quote(slug, safe=""))
    start = time.monotonic()
    status, error, attempts = 0, "", 0

    for attempt in (1, 2):
        attempts = attempt
        try:
            resp = _session().get(url, timeout=timeout)
            status = resp.status_code
        except requests.Timeout:
            status, error = 0, "Timeout"
            continue
        except requests.RequestException as e:
            status, error = 0, type(e).__name__
            continue
        if status >= 500 or status == 429:
            error = f"HTTP {status}"
            if status == 429:
                time.sleep(5)
            continue
        error = ""
        break

    elapsed = round(time.monotonic() - start, 2)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

    def fail(err: str) -> Result:
        return Result(ats, slug, company, False, status, 0, 0, 0, err, attempts, elapsed, now)

    if error:
        return fail(error)
    if status == 404:
        return fail("dead (404)")
    if status != 200:
        return fail(f"HTTP {status}")

    try:
        jobs = _extract(ats, resp.json())
    except (ValueError, AttributeError, TypeError) as e:
        return fail(f"bad payload: {type(e).__name__}")

    sg = [title for title, locs in jobs if any(SG_RE.search(l) for l in locs)]
    sg_intern = sum(1 for title in sg if INTERN_RE.search(title))
    return Result(ats, slug, company, True, status, len(jobs), len(sg), sg_intern,
                  "", attempts, elapsed, now)


def _is_transient(r: dict) -> bool:
    return r["resolved"] != "True" and not r["error"].startswith("dead")


# ---------------------------------------------------------------- io

def _load_directory(path: str | None) -> list[tuple[str, str, str]]:
    if path is None:
        path = DIRECTORY_CACHE
        if not os.path.exists(path):
            print(f"downloading directory -> {path}", file=sys.stderr)
            resp = requests.get(DIRECTORY_URL, timeout=60, headers={"User-Agent": USER_AGENT})
            resp.raise_for_status()
            with open(path, "wb") as fh:
                fh.write(resp.content)

    rows, seen = [], set()
    with open(path, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            ats = (row.get("ats_vendor") or "").strip().lower()
            slug = (row.get("board_slug") or "").strip()
            if ats not in ENDPOINTS or not slug or (ats, slug) in seen:
                continue
            seen.add((ats, slug))
            rows.append((ats, slug, (row.get("company_name") or "").strip()))
    return rows


def _load_results(path: str) -> dict[tuple[str, str], dict]:
    """Later rows win, so a --retry-errors pass simply appends the new outcome."""
    done: dict[tuple[str, str], dict] = {}
    if os.path.exists(path):
        with open(path, newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                done[(row["ats"], row["slug"])] = row
    return done


def _normalise_company(name: str) -> str:
    words = re.sub(r"[^a-z0-9 ]", " ", name.lower()).split()
    while len(words) > 1 and words[-1] in LEGAL_SUFFIXES:
        words.pop()
    return " ".join(words)


# ---------------------------------------------------------------- main

def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--csv", help="local copy of the directory CSV (default: download)")
    p.add_argument("--limit", type=int, help="only consider the first N directory rows")
    p.add_argument("--workers", type=int, default=8)
    p.add_argument("--timeout", type=float, default=30)
    p.add_argument("--retry-errors", action="store_true",
                   help="re-check rows that previously failed with a non-404 error")
    p.add_argument("--results", default="harvest_results.csv")
    p.add_argument("--report", default="harvest_report.csv")
    p.add_argument("--boards", default="boards.txt")
    args = p.parse_args()

    directory = _load_directory(args.csv)
    if args.limit:
        directory = directory[: args.limit]

    done = _load_results(args.results)
    pending = [
        row for row in directory
        if (row[0], row[1]) not in done
        or (args.retry_errors and _is_transient(done[(row[0], row[1])]))
    ]
    print(f"{len(directory)} boards in scope, {len(directory) - len(pending)} already "
          f"checked, {len(pending)} to fetch with {args.workers} workers", file=sys.stderr)

    new_file = not os.path.exists(args.results)
    started = time.monotonic()
    with open(args.results, "a", newline="", encoding="utf-8") as fh, \
            ThreadPoolExecutor(max_workers=args.workers) as pool:
        writer = csv.DictWriter(fh, fieldnames=RESULT_FIELDS)
        if new_file:
            writer.writeheader()
        futures = [pool.submit(_check, ats, slug, co, args.timeout) for ats, slug, co in pending]
        try:
            for i, fut in enumerate(as_completed(futures), 1):
                r = fut.result()
                row = {k: str(v) for k, v in asdict(r).items()}
                writer.writerow(row)
                fh.flush()
                done[(r.ats, r.slug)] = row
                if i % 100 == 0 or i == len(futures):
                    rate = i / max(time.monotonic() - started, 1e-6)
                    eta = (len(futures) - i) / rate if rate else 0
                    print(f"  {i}/{len(futures)}  {rate:.1f}/s  eta {eta/60:.0f} min",
                          file=sys.stderr)
        except KeyboardInterrupt:
            print("\ninterrupted -- progress saved, re-run to resume", file=sys.stderr)
            pool.shutdown(wait=False, cancel_futures=True)
            return 130

    _write_outputs(directory, done, args)
    return 0


def _write_outputs(directory, done, args) -> None:
    rows = [done[(ats, slug)] for ats, slug, _ in directory if (ats, slug) in done]

    with open(args.report, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=RESULT_FIELDS)
        writer.writeheader()
        writer.writerows(sorted(rows, key=lambda r: (-int(r["sg_jobs"]), r["ats"], r["slug"])))

    resolved = [r for r in rows if r["resolved"] == "True"]
    sg_active = [r for r in resolved if int(r["sg_jobs"]) > 0]

    # A company on two ATSs would be fetched twice and, since `source` is part of
    # the jobs dedup key, alerted twice. Keep the board with the most SG roles.
    by_company: dict[str, list[dict]] = defaultdict(list)
    for r in sg_active:
        by_company[_normalise_company(r["company_name"]) or r["slug"].lower()].append(r)
    keep, drops = [], []
    for company, group in by_company.items():
        group.sort(key=lambda r: (-int(r["sg_jobs"]), -int(r["total_jobs"]), r["ats"]))
        keep.append(group[0])
        for loser in group[1:]:
            drops.append((company, group[0], loser))

    with open(args.boards, "w", encoding="utf-8") as fh:
        fh.write(f"# Generated by harvest_boards.py on {date.today().isoformat()}\n")
        fh.write(f"# Boards with >=1 Singapore role at harvest time ({len(keep)} boards).\n")
        fh.write(f"# Source: {ATTRIBUTION}\n")
        for line in sorted(f"{r['ats']}:{r['slug']}" for r in keep):
            fh.write(line + "\n")

    for company, kept, lost in sorted(drops):
        print(f"multi-ATS: {company!r} keep {kept['ats']}:{kept['slug']} "
              f"(sg={kept['sg_jobs']}), drop {lost['ats']}:{lost['slug']} "
              f"(sg={lost['sg_jobs']})", file=sys.stderr)

    errors = Counter(r["error"] for r in rows if r["resolved"] != "True")
    dead = errors.pop("dead (404)", 0)
    per_ats = Counter(r["ats"] for r in keep)
    unchecked = len(directory) - len(rows)

    print()
    print(f"checked           {len(rows)}" + (f"  ({unchecked} unchecked)" if unchecked else ""))
    print(f"resolved          {len(resolved)}")
    print(f"dead (404)        {dead}")
    print(f"other errors      {sum(errors.values())}  {dict(errors) if errors else ''}")
    print(f"sg-active         {len(sg_active)}")
    print(f"sg-intern-active  {sum(1 for r in sg_active if int(r['sg_intern_jobs']) > 0)}")
    print(f"multi-ATS drops   {len(drops)}")
    print(f"-> {args.boards}: {len(keep)} boards  {dict(per_ats)}")
    print(f"-> {args.report}: {len(rows)} rows")

    slow = [r for r in rows if r["error"] == "Timeout"]
    if slow:
        print(f"timed out twice: {', '.join(r['ats'] + ':' + r['slug'] for r in slow[:20])}"
              + (" ..." if len(slow) > 20 else ""))


if __name__ == "__main__":
    raise SystemExit(main())
