import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field


# compare after normalizing to letters-only lowercase ("full-time"->"fulltime").
INTERN_TYPES = {"intern", "internship", "contract", "parttime", "temporary"}


def is_intern_type(employment_type: str) -> bool:
    """True if this employment type is intern/short-term (spelling-agnostic)."""
    normalized = re.sub(r"[^a-z]", "", (employment_type or "").lower())
    return normalized in INTERN_TYPES


@dataclass
class Job:
    source: str
    external_id: str
    title: str
    company: str = ""
    url: str = ""
    location: str = ""
    description: str = ""
    employment_type: str = ""
    raw: dict = field(default_factory=dict)
    board: str = ""     # debugging only; BoardResult.board is authoritative

    def __post_init__(self):
        # ATS APIs return null for fields they merely *have*, and `.get(k, "")`
        # only defaults when the key is ABSENT -- a present-but-null key yields
        # None. One such posting used to kill the whole run on .location.lower().
        # Normalize once, here, so no consumer has to remember.
        self.title = self.title or ""
        self.company = self.company or ""
        self.url = self.url or ""
        self.location = self.location or ""
        self.description = self.description or ""
        self.employment_type = self.employment_type or ""


SLUG_SOURCES = {"greenhouse", "lever", "ashby"}


def describe_error(e: Exception) -> str:
    """Exception type plus HTTP status when there is one: "HTTPError 429".

    The bare type made a rate-limit indistinguishable from a dead slug in the
    health digest. The "<source>/<board>: " prefix callers add is unchanged.
    """
    status = getattr(getattr(e, "response", None), "status_code", None)
    return f"{type(e).__name__} {status}" if status is not None else type(e).__name__


def board_key(source: str, configured) -> str:
    """The one canonical spelling of a board, for seeded_boards and BoardResult.

    Every writer of a board key must go through here: a key that differs by case
    between the migration and a tick makes a seeded board look unseeded.
    `configured` is a slug string, or a workday Tenant / "tenant/dc/site" string.
    """
    if source in SLUG_SOURCES:
        return str(configured).strip().lower()
    if source == "workday":
        parts = (
            [configured.tenant, configured.dc, configured.site]
            if hasattr(configured, "site")
            else str(configured).split("/")
        )
        parts = [p.strip() for p in parts]
        if len(parts) != 3 or not all(parts):
            return ""
        # Hostname parts are case-insensitive; the site is a URL path segment.
        return f"{parts[0].lower()}/{parts[1].lower()}/{parts[2]}"
    if source == "careersgov":
        return "feed"
    raise ValueError(f"unknown source {source!r}")


@dataclass
class BoardResult:
    """The outcome of fetching ONE configured board.

    ok       -- the board's listing was retrieved and parsed. False = learn nothing.
    complete -- every posting that should have been read was read. A board can be
                ok but incomplete (e.g. a transient Workday detail failure).
    jobs     -- post intern-filter, PRE location gate; may be empty when ok.
    """
    board: str
    ok: bool
    complete: bool = True
    jobs: list[Job] = field(default_factory=list)
    error: str | None = None

    def __post_init__(self):
        if not isinstance(self.board, str) or not self.board.strip():
            raise ValueError("BoardResult needs a non-empty board key")
        if not self.ok:
            self.complete = False
            self.jobs = []


class Source(ABC):
    # Populated by fetch_boards(). Lets the caller tell "0 jobs because nothing
    # matched" apart from "0 jobs because the API failed".
    errors: list[str]

    @abstractmethod
    def fetch_boards(self) -> list[BoardResult]:
        """One result per configured board, ok or not, in config order."""

    def fetch(self) -> list[Job]:
        """Flat view of fetch_boards(), for callers that don't care per board."""
        return [job for r in self.fetch_boards() if r.ok for job in r.jobs]


def fetch_slug_boards(source: str, slugs: list[str], fetch_one) -> tuple[list[BoardResult], list[str]]:
    """Shared per-board loop for the single-token ATS sources.

    Everything that can fail for one board -- the HTTP call, parsing, and an
    unbuildable board key -- happens inside that board's try, so one bad entry is
    one error, never a crashed source. A key too broken to build even a failed
    BoardResult still lands in `errors`, so health output always sees it.
    """
    results: list[BoardResult] = []
    errors: list[str] = []
    for slug in slugs:
        try:
            key = board_key(source, slug)
            jobs = fetch_one(slug)
            for job in jobs:
                job.board = key
            results.append(BoardResult(key, ok=True, complete=True, jobs=jobs))
        except Exception as e:
            err = f"{source}/{slug}: {describe_error(e)}"
            errors.append(err)
            print(f"[{source}] failed to fetch {slug!r}: {type(e).__name__}: {e}")
            try:
                results.append(BoardResult(board_key(source, slug), ok=False, error=err))
            except ValueError:
                pass
    return results, errors
