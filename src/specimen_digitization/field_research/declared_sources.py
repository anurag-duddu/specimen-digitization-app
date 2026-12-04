"""Lookup boundaries and optional authorities for declared text fields."""

import re
import unicodedata

from specimen_digitization.application.domain import LookupStatus
from specimen_digitization.application.lookup import GBIF_SCOPE, GbifScope

from .checks import taxon_query_grounded
from .collection_sources import SOURCE_TABLE
from .sources import ApprovedSources

TABLE = {source.id: source for source in SOURCE_TABLE}
TAXON_SOURCES = frozenset({"gbif", "paleobiodb", "worms"})


class DeclaredSources(ApprovedSources):
    """Supply the pinned scope to the adapter constructed by the GBIF verifier.

    The context is local to its worker thread and reset even after a failed
    request. All sending, retries, capture and support stay in ApprovedSources.
    """

    def __init__(self, *, gbif_scope, **kwargs):
        super().__init__(**kwargs)
        self.gbif_scope = GbifScope(**gbif_scope.model_dump()) if gbif_scope else None

    def _verify(self, query, loop):
        if self.gbif_scope is None:
            raise ValueError("GBIF needs the declared profile's scope")
        token = GBIF_SCOPE.set(self.gbif_scope)
        try:
            return super()._verify(query, loop)
        finally:
            GBIF_SCOPE.reset(token)


def _name(text):
    return " ".join(text.casefold().split())


def _whole(text):
    start, end = 0, len(text)
    def edge(char):
        return char.isspace() or unicodedata.category(char).startswith("P")
    while start < end and edge(text[start]):
        start += 1
    while end > start and edge(text[end - 1]):
        end -= 1
    return text[start:end].casefold()


# A candidate's detail that marks a record for a broader name than the one asked. A
# collection source writes the record's URL first, then "; FALLBACK: ..."
# (collection_sources.base.Candidate.source_candidate); the mark is read at either place.
FALLBACK = re.compile(r"(?:^|;[ \t]*)FALLBACK\b")


def deciding_answer(spec, answer, received):
    """The cited answer that can attach this authority, without settling text."""
    if not answer.authority_id or not answer.literal:
        return None
    for found in received:
        row = found.evidence
        if (found.source_id not in spec.sources or row is None
                or row.id not in answer.source_evidence_ids
                or found.status != LookupStatus.SUCCESS or len(found.candidates) != 1):
            continue
        if found.source_id != "gbif" and TABLE[found.source_id].role != "decides":
            continue
        [candidate] = found.candidates
        if (FALLBACK.search(candidate.detail or "")
                or candidate.authority_id != answer.authority_id
                or _name(candidate.name) != _name(found.query)):
            continue
        grounded = (taxon_query_grounded(found.query, answer.literal)
                    if found.source_id in TAXON_SOURCES
                    else _whole(found.query) == _whole(answer.literal))
        if (grounded and row.source == found.source_id and row.kind == "authority"
                and row.locator == answer.authority_id and answer.authority_id in row.excerpt):
            return found
    return None
