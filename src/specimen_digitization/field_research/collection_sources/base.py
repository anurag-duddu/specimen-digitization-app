"""What every collection source adapter shares.

An adapter is one async function, `lookup(query, fetch) -> Outcome`. It builds its
requests and reads the answers; it never sends a request itself. `fetch(url, params)`
is field_research.sources.ApprovedSources' bounded GET (the source's allow-list, 15 s,
three attempts with backoff, no redirect, every 200 body stored once) and returns the
HTTP status and the body for an answer (ANSWER_CODES). A refusal (401, 403), a rate
limit, a redirect, a server error or no answer at all never reaches the adapter: the
lookup ends there with that status and its plain note.

An adapter returns a typed Outcome:
- SUCCESS: exactly one candidate, never a fallback, decides (ApprovedSources enforces it);
- NO_MATCH: the source holds no record of the name asked. A fallback candidate (a genus
  for a species the source does not hold) may come with it, marked `fallback`;
- AMBIGUOUS: more than one record answers the name;
- MALFORMED: a 200 whose body is not the answer the adapter knows.
"""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field

from specimen_digitization.application.domain import LookupStatus
from specimen_digitization.field_research.contracts import SourceCandidate

# What `fetch` gives back: the HTTP status and the body.
Fetch = Callable[[str, Mapping[str, str]], Awaitable[tuple[int, bytes]]]

# The HTTP statuses an adapter reads as an answer. WoRMS answers 204 with no body
# for a name it does not hold; no other source answers 204, and its adapter reads one
# as an unreadable answer. A 404 is never an answer: a moved endpoint must read as
# unavailable, never as "the source holds no such name".
ANSWER_CODES = frozenset({200, 204})

# The most candidates one answer lists.
MAX_CANDIDATES = 10


@dataclass(frozen=True)
class Candidate:
    """One record a source returned, in the source's own words.

    `record_id` is the source's own id for the record ("2232", "txn:21502"), and `url`
    the record's canonical public page, so a value can settle by its authority id.
    `accepted_name` and `accepted_id` are set when the source says the name is not the
    one it uses and points to another (PBDB's accepted name, WoRMS's valid name).
    `fallback` marks a record for a broader name than the one asked (a genus for a
    species the source does not hold): it never decides the name asked."""

    name: str
    record_id: str
    url: str
    kind: str | None = None
    detail: str | None = None
    accepted_name: str | None = None
    accepted_id: str | None = None
    fallback: bool = False

    def source_candidate(self, prefix: str) -> SourceCandidate:
        """The candidate as an expert sees it: authority id `<prefix>:<record_id>`,
        and a detail that starts with the record's URL, then says whether it is a
        fallback and which name the source points to instead, then the adapter's detail."""
        parts = [self.url]
        if self.fallback:
            parts.append("FALLBACK: a broader name than the one asked; it does not confirm that name")
        if self.accepted_name:
            accepted = f" ({prefix}:{self.accepted_id})" if self.accepted_id else ""
            parts.append(f"not the name the source uses; it points to {self.accepted_name}{accepted}")
        if self.detail:
            parts.append(self.detail)
        return SourceCandidate(
            name=self.name,
            authority_id=f"{prefix}:{self.record_id}",
            kind=self.kind,
            detail="; ".join(parts),
        )


@dataclass(frozen=True)
class Outcome:
    """What an adapter found. `record` holds anything more the stored evidence must
    keep (a bundled table's version and digest, the rows matched)."""

    status: LookupStatus
    note: str
    candidates: tuple[Candidate, ...] = ()
    record: Mapping[str, object] = field(default_factory=dict)

    def deciding(self) -> Candidate | None:
        """The one candidate a success decides on: the only candidate that is not a
        fallback. None when there is not exactly one."""
        firm = [item for item in self.candidates if not item.fallback]
        return firm[0] if len(firm) == 1 else None


class Unreadable(ValueError):
    """A 200 body that is not the answer the adapter knows."""


def read_json(body: bytes):
    """A body as JSON, refusing duplicate keys and non-finite numbers."""

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise Unreadable("duplicate key")
            result[key] = value
        return result

    def nonfinite(value):
        raise Unreadable("non-finite number")

    try:
        return json.loads(body, object_pairs_hook=unique, parse_constant=nonfinite)
    except (ValueError, RecursionError) as error:
        raise Unreadable(str(error)) from None


def fold(text: str) -> str:
    """A name as two names are compared: NFKC, accents dropped, case folded,
    whitespace collapsed."""
    bare = "".join(
        character
        for character in unicodedata.normalize("NFKD", text)
        if not unicodedata.combining(character)
    )
    return " ".join(unicodedata.normalize("NFKC", bare).casefold().split())


def malformed(name: str) -> Outcome:
    return Outcome(LookupStatus.MALFORMED, f"{name}'s answer could not be read")
