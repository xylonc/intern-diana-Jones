"""Audit Workday tenants WITHOUT touching production.

Read-only: it never opens the SQLite database, never imports the pipeline, and
never sends a Telegram message. It POSTs to each tenant's public CXS job-search
endpoint and reports what actually comes back, so the tenant/dc/site triples and
the payload shape can be confirmed before a real Workday source is written:

    python verify_workday.py
    python verify_workday.py --tenant visa
    python verify_workday.py --compare-search        # is searchText a real filter?
    python verify_workday.py --detail                # what is in the job detail?

Tenants come from `workday.txt`, one `tenant/dc/site` per line (read them off a
company's careers URL: https://<tenant>.<dc>.myworkdayjobs.com/<locale>/<site>).

Exit codes:
    0  every tenant returned 200 with a parseable jobPostings list
    1  any tenant failed to resolve, was blocked, or returned an unparseable
       body -- or --tenant matched nothing
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from typing import Any

import requests

ENDPOINT = "https://{tenant}.{dc}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs"

# externalPath already starts with "/job/...", so it is appended to the site root
# verbatim. Inserting "/job" first (as the CXS docs imply) returns HTTP 406.
DETAIL_ENDPOINT = "https://{tenant}.{dc}.myworkdayjobs.com/wday/cxs/{tenant}/{site}{path}"

# Workday caps `limit` at 20 server-side and rejects anything larger with a bare
# HTTP 400 (verified against mastercard/wd1/Campus). Hardcoded, never raised:
# paging by offset is the only way to get past 20.
PAGE_LIMIT = 20
MAX_PAGES = 50
TIMEOUT = 30

HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
}

# Title-only, whole word. NOT bot.sources.base.is_intern_type: Workday tenants
# routinely label internships "Full time", and a manager req can mention
# supervising interns in its description.
INTERN_RE = re.compile(r"\b(intern|internship)\b", re.I)

# Workday collapses a multi-location req into a count ("2 Locations") instead of
# naming the places, which silently defeats a substring "singapore" filter.
MULTI_LOC_RE = re.compile(r"\d+\s+Locations", re.I)

OK = "OK"
CONNECTION = "CONNECTION"
BLOCKED = "BLOCKED"
NOT_FOUND = "NOT_FOUND"
BAD_SCHEMA = "BAD_SCHEMA"
HTTP_ERROR = "HTTP_ERROR"

FAILURE_LABEL = {
    CONNECTION: "connection/timeout -- host unreachable",
    BLOCKED: "blocked -- 403 or non-JSON body (likely Akamai bot management)",
    NOT_FOUND: "404/422 -- wrong tenant/dc/site triple",
    BAD_SCHEMA: "200 but unexpected schema",
    HTTP_ERROR: "unexpected HTTP status",
}

# Dotted paths probed in every detail payload. Reported verbatim so the source
# class can be written against real field names rather than guesses.
DETAIL_PROBES = (
    "jobPostingInfo.id",
    "jobPostingInfo.jobReqId",
    "jobPostingInfo.jobPostingId",
    "jobPostingInfo.title",
    "jobPostingInfo.jobDescription",
    "jobPostingInfo.location",
    "jobPostingInfo.country.descriptor",
    "jobPostingInfo.jobRequisitionLocation.descriptor",
    "jobPostingInfo.jobRequisitionLocation.country.descriptor",
    "jobPostingInfo.jobRequisitionLocation.country.alpha2Code",
    "jobPostingInfo.additionalLocations",
    "jobPostingInfo.timeType",
    "jobPostingInfo.remoteType",
    "jobPostingInfo.startDate",
    "jobPostingInfo.postedOn",
    "jobPostingInfo.externalUrl",
)


@dataclass
class Tenant:
    tenant: str
    dc: str
    site: str

    @property
    def name(self) -> str:
        return f"{self.tenant}/{self.dc}/{self.site}"

    @property
    def url(self) -> str:
        return ENDPOINT.format(tenant=self.tenant, dc=self.dc, site=self.site)

    def detail_url(self, path: str) -> str:
        return DETAIL_ENDPOINT.format(tenant=self.tenant, dc=self.dc,
                                      site=self.site, path=path)


@dataclass
class TenantResult:
    tenant: Tenant
    search: str = ""
    failure_class: str = OK
    status: int | None = None
    detail: str = ""
    pages: int = 0
    capped: bool = False
    total: int | None = None          # server's own count, from the `total` key
    postings: list[dict] = field(default_factory=list)
    details: list[tuple[dict, dict | None, str]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.failure_class == OK

    @property
    def interns(self) -> list[dict]:
        return [p for p in self.postings
                if INTERN_RE.search(str(p.get("title") or ""))]

    @property
    def multi_location(self) -> list[dict]:
        return [p for p in self.interns
                if MULTI_LOC_RE.search(str(p.get("locationsText") or ""))]

    @property
    def truncated(self) -> bool:
        return self.total is not None and len(self.postings) < self.total


def _dig(obj: Any, dotted: str) -> Any:
    """Walk a dotted path, returning None the moment it stops being a dict."""
    for part in dotted.split("."):
        if not isinstance(obj, dict):
            return None
        obj = obj.get(part)
    return obj


def _parse_tenants(path: str) -> tuple[list[Tenant], list[str]]:
    """Read `tenant/dc/site` lines, honouring '# comments' and blanks.

    Returns (tenants, complaints). A malformed line is a complaint, not a raise:
    one typo must not stop the other tenants from being audited.
    """
    tenants: list[Tenant] = []
    complaints: list[str] = []
    with open(path, encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            parts = [p.strip() for p in line.split("/")]
            if len(parts) != 3 or not all(parts):
                complaints.append(f"{path}:{lineno}: expected 'tenant/dc/site', got {line!r}")
                continue
            tenants.append(Tenant(*parts))
    return tenants, complaints


def _fetch_page(session: requests.Session, t: Tenant, offset: int,
                search: str) -> requests.Response:
    """POST one page. No raise_for_status(): the status code IS the diagnosis."""
    body = {"appliedFacets": {}, "limit": PAGE_LIMIT, "offset": offset,
            "searchText": search}
    return session.post(t.url, json=body, headers=HEADERS, timeout=TIMEOUT)


def _looks_like_html(resp: requests.Response) -> bool:
    ctype = resp.headers.get("Content-Type", "").lower()
    return "html" in ctype or resp.text.lstrip()[:1] == "<"


def _classify(resp: requests.Response) -> tuple[str, list[dict], int | None, str]:
    """Map one response onto a failure class, plus its postings and total when OK.

    The classes are kept apart on purpose -- they mean different things. A 404 is
    a wrong triple (fixable by reading the careers URL again); a 403 or an HTML
    body is bot management (not fixable by editing workday.txt).
    """
    # Each part of a wrong triple fails differently: a bad site 404s, a bad
    # tenant 422s, and a bad dc never resolves in DNS. Same fix for all three.
    if resp.status_code == 404:
        return NOT_FOUND, [], None, "404 -- no such site for this tenant"
    if resp.status_code == 422:
        return NOT_FOUND, [], None, "422 -- tenant name not recognised by this datacenter"
    if resp.status_code == 403:
        hint = " -- served an HTML challenge page" if _looks_like_html(resp) else ""
        return BLOCKED, [], None, f"HTTP 403{hint}"

    try:
        data = resp.json()
    except ValueError:
        # An HTML body can arrive with a 200 status, so this check must come
        # before the status check below -- it is the same block wearing a hat.
        what = "an HTML page" if _looks_like_html(resp) else "not JSON"
        return BLOCKED, [], None, f"HTTP {resp.status_code} but body is {what}"

    if resp.status_code != 200:
        return HTTP_ERROR, [], None, f"HTTP {resp.status_code}"
    if not isinstance(data, dict):
        return BAD_SCHEMA, [], None, f"top-level JSON is {type(data).__name__}, not an object"
    postings = data.get("jobPostings")
    if not isinstance(postings, list):
        keys = ", ".join(sorted(data)) or "(none)"
        return BAD_SCHEMA, [], None, f"no 'jobPostings' list; top-level keys: {keys}"
    total = data.get("total") if isinstance(data.get("total"), int) else None
    return OK, postings, total, ""


def _audit_tenant(session: requests.Session, t: Tenant, max_pages: int,
                  search: str = "") -> TenantResult:
    """Page by offset until a short page or the page cap.

    `total` is recorded but never used as the loop condition: it is the server's
    claim about the corpus, not a promise about what these offsets will serve.
    """
    result = TenantResult(tenant=t, search=search)
    for page in range(max_pages):
        try:
            resp = _fetch_page(session, t, page * PAGE_LIMIT, search)
        except (requests.Timeout, requests.ConnectionError) as e:
            result.failure_class = CONNECTION
            result.detail = f"{type(e).__name__}: {e}"
            return result

        result.status = resp.status_code
        klass, batch, total, detail = _classify(resp)
        if klass != OK:
            result.failure_class = klass
            result.detail = detail
            return result

        if result.total is None:
            result.total = total
        result.pages += 1
        result.postings.extend(batch)
        if len(batch) < PAGE_LIMIT:
            break
    else:
        result.capped = True
    return result


def _fetch_detail(session: requests.Session, t: Tenant,
                  path: str) -> tuple[dict | None, str]:
    """GET one posting's detail payload. Returns (payload, error)."""
    try:
        resp = session.get(t.detail_url(path), headers=HEADERS, timeout=TIMEOUT)
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"
    if resp.status_code != 200:
        return None, f"HTTP {resp.status_code}"
    try:
        data = resp.json()
    except ValueError:
        return None, "body is not JSON"
    if not isinstance(data, dict):
        return None, f"top-level JSON is {type(data).__name__}"
    return data, ""


def _print_posting(p: dict) -> None:
    print(f"  - {p.get('title') or '(no title)'}")
    print(f"      locationsText: {p.get('locationsText')!r}")
    print(f"      postedOn     : {p.get('postedOn')!r}")
    print(f"      externalPath : {p.get('externalPath')!r}")


def _print_report(r: TenantResult) -> None:
    print(f"\n=== {r.tenant.name} ===")
    print(f"endpoint: {r.tenant.url}")

    if not r.ok:
        status = r.status if r.status is not None else "-"
        print(f"HTTP {status}  FAILED [{r.failure_class}] {FAILURE_LABEL[r.failure_class]}")
        print(f"  detail: {r.detail}")
        if r.failure_class == CONNECTION and "resolve" in r.detail:
            print("  note  : DNS did not resolve -- the 'dc' part (wd<N>) is the "
                  "likely culprit.")
        if r.failure_class == BLOCKED:
            print("  note  : this is bot management, not a bad triple -- editing "
                  "workday.txt will not fix it.")
        if r.postings:
            print(f"  (failed mid-run after {r.pages} page(s), {len(r.postings)} postings)")
        return

    print(f"HTTP {r.status}  body: JSON object with a 'jobPostings' list")

    total_str = r.total if r.total is not None else "unknown"
    print(f"\nfetched {len(r.postings)} of {total_str}  (over {r.pages} page(s))")
    if r.truncated:
        print(f"*** TRUNCATED: {r.total - len(r.postings)} postings past offset "
              f"{len(r.postings)} were never seen. Raise --max-pages to "
              f"{-(-r.total // PAGE_LIMIT)} to read them all. ***")
    if r.capped and not r.truncated:
        print(f"WARNING: hit the {r.pages}-page cap.")

    if r.postings:
        print("\n--- FIRST posting, complete raw dict (real field names) ---")
        print(json.dumps(r.postings[0], indent=2, default=str, ensure_ascii=False))
    else:
        print("\n(no postings returned at all)")

    interns = r.interns
    multi = r.multi_location
    print(f"\nintern survivors       : {len(interns)}  (title-only \\b(intern|internship)\\b)")
    print(f"MULTI-LOCATION INTERNS : {len(multi)} of {len(interns)}  "
          f"-- locationsText is a count like '2 Locations', so a substring "
          f"'singapore' filter would silently drop these")

    if interns:
        print(f"\n--- intern survivors ({len(interns)}) ---")
        for p in interns:
            _print_posting(p)

    if multi:
        print(f"\n--- of those, multi-location ({len(multi)}) ---")
        for p in multi:
            _print_posting(p)


def _print_search_comparison(pairs: list[tuple[TenantResult, TenantResult]],
                             term: str) -> None:
    """Side-by-side: does searchText filter server-side, and does it lose roles?"""
    print(f"\n\n########## searchText comparison ('' vs {term!r}) ##########")
    header = (f"{'TENANT':<28}{'BASE tot':<10}{'BASE fetch':<12}{'BASE int':<10}"
              f"{'SRCH tot':<10}{'SRCH fetch':<12}{'SRCH int':<10}MISSED")
    print(header)
    print("-" * len(header))

    for base, srch in pairs:
        if not base.ok or not srch.ok:
            state = base.failure_class if not base.ok else srch.failure_class
            print(f"{base.tenant.name:<28}{state:<64}-")
            continue
        base_paths = {p.get("externalPath") for p in base.interns}
        srch_paths = {p.get("externalPath") for p in srch.interns}
        missed = base_paths - srch_paths
        print(f"{base.tenant.name:<28}"
              f"{str(base.total):<10}{len(base.postings):<12}{len(base.interns):<10}"
              f"{str(srch.total):<10}{len(srch.postings):<12}{len(srch.interns):<10}"
              f"{len(missed)}")

    for base, srch in pairs:
        if not (base.ok and srch.ok):
            continue
        by_path = {p.get("externalPath"): p for p in base.interns}
        missed = set(by_path) - {p.get("externalPath") for p in srch.interns}
        if missed:
            print(f"\n  {base.tenant.name}: searchText={term!r} MISSED "
                  f"{len(missed)} intern title(s) the unfiltered pass found:")
            for path in sorted(missed):
                print(f"    - {by_path[path].get('title')}")


def _print_detail_findings(results: list[TenantResult]) -> None:
    """What the per-job detail endpoint adds over the listing."""
    print("\n\n########## job detail payload ##########")

    for r in results:
        if not r.details:
            continue
        first = next((d for _, d, err in r.details if d and not err), None)
        if first is None:
            continue
        print(f"\n--- {r.tenant.name}: FIRST intern survivor, complete raw detail dict ---")
        print(json.dumps(first, indent=2, default=str, ensure_ascii=False))

    rows = [(r, post, det) for r in results for post, det, err in r.details
            if det and not err]
    errors = [(r, post, err) for r in results for post, det, err in r.details if err]

    print(f"\n--- field probe across {len(rows)} intern survivor(s) ---")
    if errors:
        print(f"({len(errors)} detail fetch(es) failed)")
        for r, post, err in errors:
            print(f"  ! {r.tenant.tenant}: {post.get('title')} -- {err}")

    for probe in DETAIL_PROBES:
        present = [v for _, _, d in rows if (v := _dig(d, probe)) is not None]
        if not present:
            print(f"  {probe:<52} ABSENT in all {len(rows)}")
            continue
        sample = present[0]
        if isinstance(sample, str):
            shown = sample if len(sample) <= 48 else sample[:45] + "..."
            shown = repr(shown.replace("\n", " "))
        else:
            shown = json.dumps(sample, ensure_ascii=False)[:48]
        print(f"  {probe:<52} {len(present)}/{len(rows)}  e.g. {shown}")

    desc_key = "jobPostingInfo.jobDescription"
    descs = [v for _, _, d in rows if isinstance(v := _dig(d, desc_key), str)]
    if descs:
        html = sum(1 for s in descs if "<" in s and ">" in s)
        print(f"\ndescription : {desc_key}")
        print(f"  present in {len(descs)}/{len(rows)}; {html} contain HTML tags; "
              f"lengths {min(len(s) for s in descs)}-{max(len(s) for s in descs)} chars")

    print("\n--- location: does the detail name Singapore where the listing did not? ---")
    for r, post, det in rows:
        listing_loc = str(post.get("locationsText") or "")
        country = _dig(det, "jobPostingInfo.country.descriptor")
        alpha2 = _dig(det, "jobPostingInfo.jobRequisitionLocation.country.alpha2Code")
        rescued = "singapore" not in listing_loc.lower() and str(country).lower() == "singapore"
        flag = "  <-- RESCUED" if rescued else ""
        print(f"  {r.tenant.tenant:<12} {str(post.get('title'))[:44]:<46}")
        print(f"      listing locationsText          : {listing_loc!r}")
        print(f"      jobPostingInfo.location        : {_dig(det, 'jobPostingInfo.location')!r}")
        print(f"      jobPostingInfo.country.descriptor: {country!r} "
              f"(alpha2 {alpha2!r}){flag}")

    multi = [(r, post, det) for r, post, det in rows
             if MULTI_LOC_RE.search(str(post.get("locationsText") or ""))]
    print(f"\n--- multi-location survivors ({len(multi)}): does the detail name the places? ---")
    for r, post, det in multi:
        print(f"  {r.tenant.tenant}: {post.get('title')}")
        print(f"      listing locationsText   : {post.get('locationsText')!r}")
        print(f"      detail location         : {_dig(det, 'jobPostingInfo.location')!r}")
        print(f"      detail additionalLocations: "
              f"{_dig(det, 'jobPostingInfo.additionalLocations')!r}")
    if not multi:
        print("  (none in this run)")


def main() -> int:
    ap = argparse.ArgumentParser(description="Audit Workday tenants (read-only).")
    ap.add_argument("--file", default="workday.txt",
                    help="tenant file, one 'tenant/dc/site' per line (default: workday.txt)")
    ap.add_argument("--tenant", help="restrict to one tenant by name (the part before the first '/')")
    ap.add_argument("--max-pages", type=int, default=MAX_PAGES,
                    help=f"page cap per tenant (default: {MAX_PAGES})")
    ap.add_argument("--search", default="",
                    help="populate searchText in the request body (default: empty)")
    ap.add_argument("--compare-search", nargs="?", const="intern", default=None,
                    metavar="TERM",
                    help="also run a second pass with searchText=TERM (default: intern) "
                         "and print a side-by-side comparison")
    ap.add_argument("--detail", action="store_true",
                    help="fetch the per-job detail payload for every intern survivor")
    args = ap.parse_args()

    try:
        tenants, complaints = _parse_tenants(args.file)
    except OSError as e:
        print(f"cannot read tenant file: {type(e).__name__}: {e}")
        return 1

    for c in complaints:
        print(f"WARNING: skipping malformed line -- {c}", file=sys.stderr)

    if args.tenant:
        tenants = [t for t in tenants if t.tenant == args.tenant]
        if not tenants:
            print(f"--tenant {args.tenant!r} matched nothing in {args.file}")
            return 1
    if not tenants:
        print(f"no tenants found in {args.file}")
        return 1

    print(f"Auditing {len(tenants)} Workday tenant(s) from {args.file}; "
          f"limit={PAGE_LIMIT}, max_pages={args.max_pages}, "
          f"searchText={args.search!r}", file=sys.stderr)

    session = requests.Session()   # keep cookies across pages
    results: list[TenantResult] = []
    for t in tenants:
        print(f"  checking {t.name} ...", file=sys.stderr)
        try:
            results.append(_audit_tenant(session, t, args.max_pages, args.search))
        except Exception as e:
            # One dead triple must not abort the rest of the run.
            results.append(TenantResult(tenant=t, failure_class=CONNECTION,
                                        detail=f"{type(e).__name__}: {e}"))

    if args.detail:
        for r in results:
            for post in r.interns:
                path = post.get("externalPath")
                if not isinstance(path, str) or not path:
                    r.details.append((post, None, "no externalPath"))
                    continue
                print(f"  detail {r.tenant.tenant}{path} ...", file=sys.stderr)
                det, err = _fetch_detail(session, r.tenant, path)
                r.details.append((post, det, err))

    pairs: list[tuple[TenantResult, TenantResult]] = []
    if args.compare_search is not None:
        term = args.compare_search
        for r in results:
            print(f"  searching {r.tenant.name} for {term!r} ...", file=sys.stderr)
            try:
                pairs.append((r, _audit_tenant(session, r.tenant, args.max_pages, term)))
            except Exception as e:
                pairs.append((r, TenantResult(tenant=r.tenant, search=term,
                                              failure_class=CONNECTION,
                                              detail=f"{type(e).__name__}: {e}")))

    for r in results:
        _print_report(r)

    if pairs:
        _print_search_comparison(pairs, args.compare_search)
    if args.detail:
        _print_detail_findings(results)

    print("\n\n=== summary ===")
    header = (f"  {'TENANT':<28}{'STATE':<12}{'FETCHED':<10}{'TOTAL':<10}"
              f"{'INTERNS':<10}{'MULTI-LOC':<10}")
    print(header)
    print("  " + "-" * (len(header) - 2))
    for r in results:
        if not r.ok:
            # A tenant we could not read must never print as a zero: "not
            # readable" and "nothing found" are different facts downstream.
            print(f"  {r.tenant.name:<28}{r.failure_class:<12}"
                  f"{'-':<10}{'-':<10}{'-':<10}{'-':<10}")
            continue
        fetched = f"{len(r.postings)}{'+' if r.truncated else ''}"
        print(f"  {r.tenant.name:<28}{'ok':<12}{fetched:<10}"
              f"{str(r.total if r.total is not None else '?'):<10}"
              f"{len(r.interns):<10}{len(r.multi_location):<10}")

    truncated = [r for r in results if r.ok and r.truncated]
    if truncated:
        print("\nTRUNCATED (counts above are lower bounds): "
              + ", ".join(f"{r.tenant.name} {len(r.postings)}/{r.total}" for r in truncated))

    failed = [r for r in results if not r.ok]
    if complaints:
        print(f"skipped {len(complaints)} malformed line(s) in {args.file}")
    if failed:
        print("FAILED: " + ", ".join(f"{r.tenant.name} [{r.failure_class}]" for r in failed))
        return 1
    print("OK: every tenant returned 200 with a parseable jobPostings list.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
