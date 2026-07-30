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


class Source(ABC):
    # Populated by fetch(). Lets the caller tell "0 jobs because nothing matched"
    # apart from "0 jobs because the API failed" -- both otherwise look identical.
    errors: list[str]

    @abstractmethod
    def fetch(self) -> list[Job]:
        pass
