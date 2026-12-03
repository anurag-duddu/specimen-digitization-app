"""The approved sources one record's field experts may ask (FIELD_RESEARCH.md, Sources).

One instance serves one record and starts empty. Each distinct query is sent
once and answered from the cache after, so experts asking the same thing at the
same time share one request. Every request is bounded (15 s, three attempts
with backoff and jitter, a Retry-After of at most 10 s honoured), GEOLocate
keeps its 3 s spacing, and the process sends at most two requests at a time to
each of Getty TGN, Wikidata and NGA (SOURCE_SLOTS). Every response that comes back is stored once and
becomes one Evidence.

The rules that decide an answer stay where they are: GBIF's in
application.taxonomy_tool.verify_taxon, GEOLocate's in research_harness.sources
and the historical gazetteers' in research_harness.historical_gazetteers. A
source problem is an answer with a plain note, never an exception; only a blob
store failure raises. A county's or a province's Wikidata lookup
(LEVEL_FIELDS) also reads, in at most CLASS_READS more requests, the
subclass chains of its places' classes, and a place whose chains reach
Wikidata's second-level administrative division (and not its first-level
one) has that class among its kinds, one whose chains reach the first-level
one that class (ApprovedSources._levels); that answer is cached apart from
other fields' answers to the same query. When Getty TGN's SPARQL endpoint refuses (401, 403)
the request for the records of the places its reconciliation service found, those records
are read from the reconciliation service's data extension, a form POSTed to its approved URL
(georef_tgn.extend_params), and the note says so. When Getty TGN's reconciliation service refuses a
request or cannot be reached, TGN is searched through Getty's SPARQL endpoint
instead (historical_gazetteers), and the note says so and that this search
does not match accents or word stems; its answer is then never a success, and
a search that found nothing is ambiguous, never no match. Each request a
source leaves unanswered is logged in one WARNING line with its source, host
and HTTP status or error, and who sent the response (its Server and Via
headers with the query's words cut out, whether it is an HTML page, the start
of its body unless a word of the query is in it), never its query.
"""

from __future__ import annotations

import asyncio
import codecs
import concurrent.futures
import dataclasses
import hashlib
import html
import json
import logging
import re
import threading
import time
import unicodedata
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import cache
from urllib.parse import parse_qsl, unquote, unquote_plus, urlencode, urlsplit

import httpx

from specimen_digitization.application import georef_tgn
from specimen_digitization.application import georef_wikidata as wikidata
from specimen_digitization.application.domain import Evidence, Lookup, LookupStatus
from specimen_digitization.application.georef_places import Place, Ref
from specimen_digitization.application.harness_tools import SourceCall
from specimen_digitization.application.lookup import parse_json
from specimen_digitization.application.reliability import retry_after, retry_delay
from specimen_digitization.application.storage import BlobStore
from specimen_digitization.application.taxonomy_tool import COL_URL, Verification, verify_taxon
from specimen_digitization.research_harness import historical_gazetteers
from specimen_digitization.research_harness.contracts import FieldKey, SourceQuery
from specimen_digitization.research_harness.source_readiness import (
    COLLECTION_SOURCE_READINESS,
    SOURCE_READINESS,
)
from specimen_digitization.research_harness.sources import (
    _USA,
    COLLECTION_PACER,
    COLLECTION_REQUEST_INTERVAL_SECONDS,
    GEOLOCATE_ENDPOINT,
    SOURCE_PACER,
    SOURCE_REQUEST_INTERVAL_SECONDS,
    GeolocateInterpretation,
    RequestPacer,
    SourcePolicy,
    SourceRegistry,
    _fold_words,
    collections_registry,
    geolocate_interpretation,
    geolocate_verdict,
    insects_registry,
    validate_destination,
)

from . import collection_sources
from .contracts import PLACE_SOURCES, PlaceRef, SourceAnswer, SourceCandidate

LOGGER = logging.getLogger(__name__)
SOURCES = ("gbif", *PLACE_SOURCES)
NAMES = {
    "gbif": "GBIF",
    "geolocate": "GEOLocate",
    "tgn": "Getty TGN",
    "wikidata": "Wikidata",
    "nga": "NGA GEOnet Names Server",
    # The museum-named collection sources (collection_sources.SOURCE_TABLE). A
    # record asks them only when its `sources` name them; the default, SOURCES,
    # does not.
    **{row.id: row.name for row in collection_sources.SOURCE_TABLE},
}
# The collection sources, apart from SOURCES so an insect record's sources stay those five.
COLLECTION_SOURCES = collection_sources.SOURCE_IDS
SUPPORT = {"col": "Catalogue of Life", "gnv": "Global Names Verifier"}
# Where verify_taxon asks GBIF (application.lookup.GbifTaxonomy), for its log line.
GBIF_MATCH_URL = "https://api.gbif.org/v2/species/match"
REQUEST_TIMEOUT_SECONDS = 15.0
ATTEMPTS = 3
RETRY_AFTER_LIMIT_SECONDS = 10
# verify_taxon's own bound on a body when it makes its requests itself.
TAXONOMY_MAX_BYTES = 1024 * 1024
QUERY_LIMIT = 500  # research_harness.contracts.SourceQuery's bound
EXCERPT_LIMIT = 2_000
NOTE_LIMIT = 300  # of the note that heads an excerpt
MAX_TAXA = 10
MAX_KINDS = 3
# The fields whose Wikidata lookups read their places' class chains
# (ApprovedSources._levels): a county's, since 2026-10-12, and a province's or
# state's, since 19f0f1f6's "Bahia" (2026-10-18), whose Wikidata kind "federative
# unit of Brazil" names no first-level kind agreement.PLACE_LEVELS knows,
# while its class chain reaches the first-level administrative division.
LEVEL_FIELDS = frozenset({FieldKey.COUNTY, FieldKey.PROVINCE_STATE})
# How many requests a county's or a province's Wikidata lookup may spend reading its
# places' classes (ApprovedSources._levels): a Guatemalan municipio's class reaches the
# second-level administrative division in one, a US county's in two (probed
# 2026-10-12), and Brazil's "federative unit" the first-level one in two (2026-10-18).
CLASS_READS = 2
# Each read of classes is sent once, never retried (_get's ATTEMPTS), so a
# county's lookup sends at most CLASS_READS more requests (Codex's review of
# #325 at 9f5319ca: a refused read was sent three times).
CLASS_READ_ATTEMPTS = 1
# A response that was no answer, as its log line shows it (_Sender): the first
# BODY_READ bytes of the body are read, BODY_EXCERPT characters of them logged,
# or BODY_WITHHELD when they may hold a word of the query (_body_excerpt), and
# at most HEADER_EXCERPT of the Server and Via headers.
BODY_READ = 8192
BODY_EXCERPT = 200
BODY_WITHHELD = "[body withheld]"
# How many times a body's percent-encoding is read again before its words are
# compared with the query's: a body may echo a request encoded twice.
DECODE_ROUNDS = 3
HEADER_EXCERPT = 100
HTML_PAGE = re.compile(r"<!doctype\s+html|<html", re.IGNORECASE)
# The string literals and TGN ids of a SPARQL query georef_tgn wrote: the only
# parts of it that come from a reading (`_query_words`).
SPARQL_LITERAL = re.compile(r'"((?:[^"\\]|\\.)*)"', re.DOTALL)
SPARQL_TGN_ID = re.compile(r"\btgn:([0-9]+)")
# The response headers a GET keeps: for its retries and its log line.
KEPT_HEADERS = ("retry-after", "server", "via", "content-type")
# What research_harness.sources.BoundedHTTPTransport sends.
HEADERS = {
    "Accept": "application/json",
    "Accept-Encoding": "identity",
    "User-Agent": "FieldMuseumSpecimenResearch/1.0 "
    "(https://github.com/anurag-duddu/specimen-digitization-app)",
}
# A response with one of these statuses came back and is kept as evidence.
ANSWERED = frozenset(
    {
        LookupStatus.SUCCESS,
        LookupStatus.NO_MATCH,
        LookupStatus.AMBIGUOUS,
        LookupStatus.EMPTY,
        LookupStatus.MALFORMED,
    }
)
REFUSED = {
    401: LookupStatus.AUTHENTICATION,
    403: LookupStatus.AUTHORIZATION,
    429: LookupStatus.RATE_LIMITED,
}
# A request that ended with no usable response: no answer in time, the host
# could not be reached, or it kept failing (HTTP 5xx). For Getty TGN's
# reconciliation request, the search then goes through the SPARQL endpoint,
# except when the last request was not sent for a busy slot (_Unanswered.busy):
# the SPARQL request would wait for the same slots.
SEARCH_UNREACHED = frozenset({LookupStatus.TIMEOUT, LookupStatus.PROVIDER})


@cache
def approved_registry() -> SourceRegistry:
    """The committed source registry, built as research_harness.committed_pins
    builds it: the owner's registry with the committed readiness rows."""
    present = {policy.id for policy in insects_registry().policies}
    return insects_registry(
        qualification_overrides={
            source_id: dict(row)
            for source_id, row in SOURCE_READINESS.items()
            if source_id in present
        }
    )


@cache
def collection_registry() -> SourceRegistry:
    """The collection sources' registry (research_harness.sources.collections_registry)
    with their committed readiness rows (source_readiness.COLLECTION_SOURCE_READINESS)."""
    present = {policy.id for policy in collections_registry().policies}
    return collections_registry(
        qualification_overrides={
            source_id: dict(row)
            for source_id, row in COLLECTION_SOURCE_READINESS.items()
            if source_id in present
        }
    )


@cache
def taxonomy_policies() -> tuple[SourcePolicy, ...]:
    """Where verify_taxon may send its requests: GBIF, Global Names Verifier and
    Catalogue of Life as the committed registry approves them. verify_taxon
    asks COL's name match (taxonomy_tool.COL_URL), a path the committed pattern,
    written for the six specialists' name search, does not name."""
    registry = approved_registry()
    col = registry.get("catalogue_of_life")
    col = col.model_copy(
        update={
            "allowed_path_patterns": (
                *col.allowed_path_patterns,
                re.escape(urlsplit(COL_URL).path),
            )
        }
    )
    return registry.get("gbif"), registry.get("global_names_verifier"), col


def cache_key(source_id: str, query: str, field_key: str) -> str:
    """A query as the cache compares it: NFC, whitespace collapsed, casefolded
    except for GBIF, where case is part of a scientific name ("apis" names no
    genus, and verify_taxon reads them apart). A GEOLocate query is its JSON
    object with sorted keys, and its field too, because geolocate_verdict
    checks the claimed value against the field. A county's or a province's
    Wikidata query (LEVEL_FIELDS) carries its field too: only its answer
    reads the classes' levels (ApprovedSources._levels)."""
    text = query
    if source_id == "geolocate":
        try:
            parsed = parse_json(query)
        except (ValueError, RecursionError):
            parsed = None
        if isinstance(parsed, dict):
            text = json.dumps(parsed, sort_keys=True, ensure_ascii=False)
        text = f"{field_key}\n{text}"
    elif source_id == "wikidata" and field_key in LEVEL_FIELDS:
        text = f"{field_key}\n{text}"
    text = " ".join(unicodedata.normalize("NFC", text).split())
    return text if source_id == "gbif" else text.casefold()


def interpretation(query: str, field_key: FieldKey) -> str:
    """The GEOLocate interpretation a query names, as the JSON object
    research_harness.sources.geolocate_interpretation reads; a JSON object is
    taken as written. Otherwise the query is place words, comma separated, from
    the field's own place out to its country ("Yepocapa, Chimaltenango,
    Guatemala"; "Evanston, Cook, Illinois, USA"): the first part is the place
    GEOLocate looks for, the last its country, the part before the country its
    state or province and the part before that its county. The value checked
    is the field's own part: the country for country, the state for
    province_state and the county for county when the query names them, and
    the place otherwise. geolocate_interpretation then checks it as it checks
    any interpretation."""
    if query.lstrip().startswith("{"):
        return query
    parts = [part.strip() for part in query.split(",")]
    if not 2 <= len(parts) <= 4 or not all(parts):
        raise ValueError(
            "GEOLocate takes a place and its country, comma separated, "
            "with at most a state and a county between them"
        )
    place, country = parts[0], parts[-1]
    state = parts[-2] if len(parts) >= 3 else ""
    county = parts[-3] if len(parts) == 4 else ""
    value = {
        FieldKey.COUNTRY: country,
        FieldKey.PROVINCE_STATE: state or place,
        FieldKey.COUNTY: county or place,
    }.get(field_key, place)
    return json.dumps(
        {
            "country": country,
            "state": state,
            "county": county,
            "locality": place,
            "place": place,
            "value": value,
        },
        ensure_ascii=False,
    )


def geolocate_parents(place: GeolocateInterpretation, admin: str) -> tuple[PlaceRef, ...]:
    """Where a GEOLocate match lies, as the request and the match give it: the
    match's admin unit (the county inside the USA, the first-level unit outside
    it), the queried state inside the USA, where GEOLocate confines its search
    to that state, and the queried country, the only one GEOLocate searches
    (research_harness.sources: _geolocate_agrees, SourceBroker's request)."""
    usa = _fold_words(place.country) in _USA
    names = [admin, place.state if usa else "", place.country]
    return tuple(PlaceRef(name) for name in dict.fromkeys(name for name in names if name))


def place_name(query: str) -> str:
    """The name a gazetteer is searched for: the query up to its first comma,
    so "Yepocapa, Chimaltenango, Guatemala" searches "Yepocapa". The larger
    units stay with the expert, to compare with each candidate's parents."""
    return query.split(",", 1)[0].strip()


def excerpt(note: str, candidates: Sequence[SourceCandidate]) -> str:
    """The note, then each candidate verbatim on its own line as
    "name | authority_id | kind | detail", in at most EXCERPT_LIMIT characters.
    Only details are cut; a name never is, so a list whose names alone exceed
    the limit is kept whole."""
    head = note if len(note) <= NOTE_LIMIT else note[: NOTE_LIMIT - 3] + "..."
    if not candidates:
        return head
    fixed = [
        f"{item.name} | {item.authority_id or '-'} | {item.kind or '-'} | "
        for item in candidates
    ]
    budget = EXCERPT_LIMIT - len(head) - sum(map(len, fixed)) - len(fixed)
    details = _fit([item.detail or "" for item in candidates], budget)
    return "\n".join([head, *(line + detail for line, detail in zip(fixed, details, strict=True))])


def _fit(details: list[str], budget: int) -> list[str]:
    """Each detail cut to a fair share of `budget`, shortest first, so what a
    short one leaves goes to the others; a cut detail ends with "..."."""
    caps = [0] * len(details)
    left = max(0, budget)
    order = sorted(range(len(details)), key=lambda index: len(details[index]))
    for position, index in enumerate(order):
        caps[index] = min(len(details[index]), left // (len(order) - position))
        left -= caps[index]
    return [
        detail
        if len(detail) <= cap
        else detail[: cap - 3] + "..."
        if cap > 3
        else detail[:cap]
        for detail, cap in zip(details, caps, strict=True)
    ]


def _answer(
    source_id: str,
    query: str,
    status: LookupStatus,
    note: str,
    candidates: Sequence[SourceCandidate] = (),
    evidence: Evidence | None = None,
    taxonomy_lookup: Lookup | None = None,
) -> SourceAnswer:
    return SourceAnswer(
        source_id=source_id,
        query=query,
        status=status,
        candidates=tuple(candidates),
        evidence=evidence,
        note=note,
        taxonomy_lookup=taxonomy_lookup,
    )


def _evidence(
    source_id: str,
    status: LookupStatus,
    note: str,
    candidates: Sequence[SourceCandidate],
    raw_ref: str,
    digest: str,
    deciding: SourceCandidate | None = None,
) -> Evidence:
    """A stored response as evidence. Its locator is the deciding candidate's
    authority id, set only for a success that one candidate decides."""
    if deciding is None and len(candidates) == 1:
        deciding = candidates[0]
    return Evidence(
        kind="authority" if candidates else "lookup",
        source=source_id,
        locator=deciding.authority_id
        if status == LookupStatus.SUCCESS and deciding is not None
        else None,
        excerpt=excerpt(note, candidates),
        raw_ref=raw_ref,
        digest=digest,
    )


@dataclass(frozen=True)
class _Sender:
    """Who sent a response that was no answer, as its log line says: the
    response's Server and Via headers, whether its body is an HTML page (as a
    block page is), and the start of the body on one line: the headers with
    the request's query words cut out, the body BODY_WITHHELD when one of
    them is in it (`_sender`)."""

    server: str | None
    via: str | None
    html_page: bool
    body: str | None


def _sender(url: str, headers: Mapping[str, str], body: bytes) -> _Sender:
    """A response's sender, read from its headers and the first BODY_READ bytes
    of its body: the headers with the request's query words (`_query_words`)
    cut out (`_without_query`), and the body only when none of those words is
    in it (`_body_excerpt`)."""
    hidden = _query_words(url)
    text = _plain(unquote_plus(body[:BODY_READ].decode("utf-8", errors="replace")))
    content_type = (headers.get("content-type") or "").lower()
    return _Sender(
        server=_without_query(headers.get("server"), hidden, HEADER_EXCERPT),
        via=_without_query(headers.get("via"), hidden, HEADER_EXCERPT),
        html_page="html" in content_type or bool(HTML_PAGE.search(text[:1024])),
        body=_body_excerpt(body, hidden),
    )


def _body_excerpt(body: bytes, hidden: frozenset[str]) -> str | None:
    """The start of a body for the log line: its first BODY_READ bytes as
    `_plain` text on one line, cut to BODY_EXCERPT characters; None when it is
    blank. It is BODY_WITHHELD instead when it may hold a word of the query
    (`hidden`): when it is not UTF-8 (a Latin-1 page, whose words cannot be
    compared), or when any of those words is in it anywhere, compared case-
    and accent-blind with every space removed, so a short word run into
    others ("sanjose" for "San Jose", "lima2") counts too; the body is
    compared as written and with its percent-encoding read up to
    DECODE_ROUNDS times, and its HTML entities and JSON escapes each time."""
    head = body[:BODY_READ]
    if not head.strip():
        return None
    try:
        # A body cut at BODY_READ may end inside a character.
        text = codecs.getincrementaldecoder("utf-8")().decode(head, final=len(body) <= BODY_READ)
    except UnicodeDecodeError:
        return BODY_WITHHELD
    forms = [_plain(text)]
    for _ in range(DECODE_ROUNDS):
        read = _plain(unquote_plus(forms[-1]))
        if read == forms[-1]:
            break
        forms.append(read)
    if any(word in "".join(form.split()) for form in forms for word in hidden):
        return BODY_WITHHELD
    return " ".join(_plain(unquote_plus(text)).split())[:BODY_EXCERPT] or None


def _plain(text: str) -> str:
    """Text as the log compares it with a query: HTML entities and JSON
    \\uXXXX escapes read, accents dropped, case folded."""
    text = re.sub(
        r"\\u([0-9a-fA-F]{4})", lambda escape: chr(int(escape[1], 16)), html.unescape(text)
    )
    # JSON writes a character past U+FFFF as two escapes, a surrogate pair:
    # join each pair into its character, as a body that writes it raw has it
    # (Codex's review of #320 at 2bfd7530). A lone surrogate becomes U+FFFD.
    text = text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    bare = "".join(
        character
        for character in unicodedata.normalize("NFKD", text)
        if not unicodedata.combining(character)
    )
    return bare.casefold()


def _query_words(url: str) -> frozenset[str]:
    """The words (runs of letters and digits) a URL carries that the log must
    not show. For a query to Getty TGN's SPARQL endpoint as georef_tgn writes
    one (its only parameter, `query`, starts with georef_tgn.PREFIXES), the
    words of its string literals, where `search_params` puts a reading's name,
    and its TGN ids, not the words of the query's fixed text (SELECT, PREFIX,
    the vocabularies' addresses). For any other URL every word of its query
    parameters and of its path, where Global Names Verifier carries a name."""
    parts = urlsplit(url)
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    if (
        f"{parts.scheme}://{parts.netloc}{parts.path}" == georef_tgn.SPARQL
        and [key for key, _ in pairs] == ["query"]
        and pairs[0][1].startswith(georef_tgn.PREFIXES)
    ):
        query = pairs[0][1]
        texts = [*SPARQL_LITERAL.findall(query), *SPARQL_TGN_ID.findall(query)]
    else:
        texts = [unquote(parts.path), *(value for _, value in pairs)]
    return frozenset(word for text in texts for word in re.findall(r"[^\W_]+", _plain(text)))


def _without_query(text: str | None, hidden: frozenset[str], limit: int) -> str | None:
    """A header (`text`) on one line, at most `limit` characters, with each of
    the query's words replaced by "[query]": a word of five characters or more
    wherever it appears, even run into other words, a shorter one where it
    stands as a word of its own (so "type" leaves "doctype" whole)."""
    if not text:
        return None
    plain = _plain(text)
    long = sorted((re.escape(word) for word in hidden if len(word) >= 5), key=len, reverse=True)
    short = sorted((re.escape(word) for word in hidden if len(word) < 5), key=len, reverse=True)
    if long:
        plain = re.sub("|".join(long), "[query]", plain)
    if short:
        plain = re.sub(r"(?<![^\W_])(?:" + "|".join(short) + r")(?![^\W_])", "[query]", plain)
    return " ".join(plain.split())[:limit] or None


def _log_unanswered(
    source_id: str,
    url: str,
    *,
    attempt: int,
    http_status: int | None = None,
    error: str | None = None,
    retry_after: bool = False,
    sender: _Sender | None = None,
) -> None:
    """One WARNING line for a lookup a source left unanswered, as the worker
    logs a failed step (workflow._log_step_failure: key=value pairs): the
    source id, the host, the HTTP status or the error's class, whether the
    source sent a Retry-After, the attempt the request ended on, and who sent
    the last response that was no answer (`_Sender`: server, via, html_page and
    body, the two headers and the body quoted as JSON strings). Never the
    query or a parameter: the headers with the query's words (`_query_words`)
    cut out (`_without_query`), the body only when none of them is in it
    (`_body_excerpt`)."""
    values = {
        "step": "field_research",
        "source": source_id,
        "host": urlsplit(url).hostname,
        "http_status": http_status,
        "error": error,
        "retry_after": "present" if retry_after else "absent",
        "attempt": attempt,
        "server": None if sender is None or sender.server is None else json.dumps(sender.server),
        "via": None if sender is None or sender.via is None else json.dumps(sender.via),
        "html_page": None if sender is None else "yes" if sender.html_page else "no",
        "body": None if sender is None or sender.body is None else json.dumps(sender.body),
    }
    LOGGER.warning(
        "Field research lookup unanswered: %s",
        " ".join(f"{key}={'-' if value is None else value}" for key, value in values.items()),
    )


def _geolocate_found_nothing(payload) -> bool:
    """Whether a GEOLocate answer says it found nothing: its count of results
    is the integer 0 and it carries no result set, or one with no features."""
    if not isinstance(payload, dict):
        return False
    count = payload.get("numResults")
    if type(count) is not int or count != 0:
        return False
    result_set = payload.get("resultSet")
    return result_set is None or (isinstance(result_set, dict) and result_set.get("features") in (None, []))


def _log_unreadable(source_id: str, url: str, *, status: LookupStatus, error: str) -> None:
    """One WARNING line for a 200 answer that could not be read, in
    _log_unanswered's form: the source id, the host, the status it was read
    as and the error's class. Never the query, a parameter or a body."""
    values = {
        "step": "field_research",
        "source": source_id,
        "host": urlsplit(url).hostname,
        "http_status": 200,
        "read_as": status.value,
        "error": error,
    }
    LOGGER.warning(
        "Field research lookup unreadable: %s",
        " ".join(f"{key}={value}" for key, value in values.items()),
    )


class _Unanswered(Exception):
    """No usable answer came back: the status to return and its plain note.
    `busy` when the last request was not sent because no slot or turn came
    free in time (SlotBusy, _get)."""

    def __init__(self, status: LookupStatus, note: str, *, busy: bool = False):
        super().__init__(note)
        self.status = status
        self.note = note
        self.busy = busy


@dataclass(frozen=True)
class _Fetched:
    """One final response to a GET. A 200 body is stored, once."""

    url: str
    status_code: int
    body: bytes
    raw_ref: str | None = None
    digest: str | None = None
    # The form of a POST (only Getty TGN's data extension is one), None for a GET.
    form: tuple[tuple[str, str], ...] | None = None


def _forget_failure(cache: dict, key, task: asyncio.Future, keep: tuple = ()) -> None:
    # A storage failure is not an answer: the next lookup tries again. A
    # source that did not answer (`keep`) stays answered for this record.
    if task.cancelled() or (
        task.exception() is not None and not isinstance(task.exception(), keep)
    ):
        if cache.get(key) is task:
            del cache[key]


@dataclass(eq=False)
class _Waiter:
    """A request waiting for a slot, on its own event loop."""

    loop: asyncio.AbstractEventLoop
    future: asyncio.Future = field(init=False)
    granted: bool = False  # It was given a slot.
    gone: bool = False  # It stopped waiting without using one.

    def __post_init__(self):
        self.future = self.loop.create_future()

    def wake(self) -> None:
        if not self.future.done():
            self.future.set_result(None)


# How long a request waits for a slot (SourceSlots) before its lookup gives
# up unsent. A request holds its slot only while it is read, at most
# REQUEST_TIMEOUT_SECONDS (_read), so in two such bounds each slot of a
# source frees at least twice: with two slots, a request with up to three
# others waiting ahead of it is sent in time. It is a fifth of an expert's
# 150 s (experts.make_resolver's field_timeout_seconds), so a field whose
# lookup gives up still has the time to decide with its other sources.
# GEOLocate's turn under its 3 s spacing (SOURCE_PACER) has the same bound:
# a request with up to ten others ahead of it is sent in time (_get).
SLOT_WAIT_SECONDS = 2 * REQUEST_TIMEOUT_SECONDS


class SlotBusy(Exception):
    """A request waited its SourceSlots' wait_seconds and got no slot."""


class SourceSlots:
    """At most `limits[source_id]` requests in flight to each source at once;
    a source with no limit is not held.

    The process's (SOURCE_SLOTS) is shared by every record's sources, as
    SOURCE_PACER's spacing is. Each record researches on an event loop of its
    own (FieldResearchStep.run's asyncio.run), maybe in a thread of its own,
    and an asyncio.Semaphore belongs to one loop, so the count is kept under a
    threading lock and a waiting request is woken on its own loop, first come
    first served. A request cancelled while it waits takes no slot, or passes
    on the one it was just given. A request that waits `wait_seconds` (None:
    no bound) without a slot stops waiting the same way and raises SlotBusy."""

    def __init__(self, limits: Mapping[str, int], wait_seconds: float | None = SLOT_WAIT_SECONDS):
        self.limits = dict(limits)
        self.wait_seconds = wait_seconds
        self._lock = threading.Lock()
        self._busy: dict[str, int] = {}
        self._waiting: dict[str, deque[_Waiter]] = {}

    def in_flight(self, source_id: str) -> int:
        with self._lock:
            return self._busy.get(source_id, 0)

    @asynccontextmanager
    async def slot(self, source_id: str) -> AsyncIterator[None]:
        limit = self.limits.get(source_id)
        if not limit:
            yield
            return
        await self._acquire(source_id, limit)
        try:
            yield
        finally:
            self._release(source_id)

    async def _acquire(self, source_id: str, limit: int) -> None:
        with self._lock:
            waiting = self._waiting.setdefault(source_id, deque())
            if self._busy.get(source_id, 0) < limit and not waiting:
                self._busy[source_id] = self._busy.get(source_id, 0) + 1
                return
            waiter = _Waiter(asyncio.get_running_loop())
            waiting.append(waiter)
        wait = asyncio.timeout(self.wait_seconds)
        try:
            async with wait:
                await waiter.future
        except BaseException as error:
            with self._lock:
                granted, waiter.gone = waiter.granted, True
                if not granted:
                    waiting.remove(waiter)
            if granted:
                self._release(source_id)
            # Only this wait's own bound; a cancellation stays one.
            if isinstance(error, TimeoutError) and wait.expired():
                raise SlotBusy(source_id) from None
            raise

    def _release(self, source_id: str) -> None:
        with self._lock:
            waiting = self._waiting.get(source_id)
            if not waiting:
                self._busy[source_id] -= 1
                return
            # The slot passes to the first waiter; the count stays.
            waiter = waiting.popleft()
            waiter.granted = True
        try:
            waiter.loop.call_soon_threadsafe(waiter.wake)
        except RuntimeError:
            # Its loop has closed: unless its task passed the slot on as it
            # was cancelled, the slot passes on from here.
            with self._lock:
                orphaned, waiter.gone = not waiter.gone, True
            if orphaned:
                self._release(source_id)


# Getty TGN, Wikidata and NGA each answer at most two of the process's
# requests at a time. GEOLocate keeps its 3 s spacing instead (SOURCE_PACER).
SOURCE_CONCURRENCY = {"tgn": 2, "wikidata": 2, "nga": 2}
SOURCE_SLOTS = SourceSlots(SOURCE_CONCURRENCY)


class _LoopTransport(httpx.BaseTransport):
    """verify_taxon's synchronous requests, sent by the record's AsyncClient on
    its event loop, so they share its transport and connection pool. Once the
    record's sources are closed a request fails at once, as one in flight then
    does: verify_taxon reads both as a request that could not be made."""

    def __init__(self, sources: ApprovedSources, loop):
        self._sources = sources
        self._loop = loop

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        sources = self._sources
        ended = httpx.RequestError("the record's lookups have ended", request=request)
        if sources.closed:
            raise ended
        future = sources._on_loop(self._loop, sources._send_taxonomy(request))
        try:
            return future.result(timeout=REQUEST_TIMEOUT_SECONDS + 5)
        except TimeoutError as error:
            future.cancel()
            raise httpx.ReadTimeout("no answer in time", request=request) from error
        except concurrent.futures.CancelledError:
            raise ended from None
        finally:
            sources._running.discard(future)


class ApprovedSources:
    """The approved sources of one record (contracts.SourceTools).

    A "gbif" query is a taxon name; a "geolocate" query is place words from the
    field's place out to its country, or the JSON interpretation itself
    (`interpretation`); a "tgn", "wikidata" or "nga" query is a place name,
    searched up to its first comma (`place_name`). A county's or a
    province's Wikidata answer (LEVEL_FIELDS) also gives each place whose
    classes reach the second or the first level that level's kind
    (`_levels`).

    `blobs` is the application's blob store (application.storage.BlobStore),
    `client` the AsyncClient every request goes through. `place_text` is the
    record's place-field literals and unassigned locality text, which a taxon
    request never carries (verify_taxon, PLAN 4.8). GEOLocate's spacing is the
    process's (research_harness.sources.SOURCE_PACER), so it holds across
    records; a test's own clock and sleep get a pacer of their own. At most two
    requests are in flight to Getty TGN, Wikidata and NGA each across the
    process (SOURCE_SLOTS, unless `slots` gives others).

    `close()` ends the record's lookups when its research ends.
    """

    def __init__(
        self,
        *,
        blobs: BlobStore,
        client: httpx.AsyncClient,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        sources: Sequence[str] = SOURCES,
        place_text: Sequence[str] = (),
        slots: SourceSlots | None = None,
    ):
        if isinstance(place_text, str):
            raise TypeError("place_text is a sequence of texts, not one string")
        self.blobs = blobs
        self.client = client
        self.sources = tuple(sources)
        self._sleep = sleep
        self._clock = clock
        self._place_text = tuple(place_text)
        self._registry = approved_registry()
        self._pacer = (
            SOURCE_PACER
            if sleep is asyncio.sleep and clock is time.monotonic
            else RequestPacer(SOURCE_REQUEST_INTERVAL_SECONDS, clock=clock, sleep=sleep)
        )
        self._collection_pacer = (
            COLLECTION_PACER
            if sleep is asyncio.sleep and clock is time.monotonic
            else RequestPacer(COLLECTION_REQUEST_INTERVAL_SECONDS, clock=clock, sleep=sleep)
        )
        self._slots = SOURCE_SLOTS if slots is None else slots
        self._answers: dict[tuple[str, str], asyncio.Task[SourceAnswer]] = {}
        # A GET by its URL, a POST by its URL and form.
        self._responses: dict[str | tuple[str, tuple[tuple[str, str], ...]], asyncio.Task[_Fetched]] = {}
        # verify_taxon's requests and waits on the loop, from its worker threads.
        self._running: set[concurrent.futures.Future] = set()
        # Per host, who sent verify_taxon's last response that was no answer,
        # for GBIF's log line (_log_unanswered).
        self._senders: dict[str, _Sender] = {}
        self.closed = False

    def close(self) -> None:
        """End this record's lookups: its research is over. A GBIF verification
        still running in its worker thread gets no more requests or waits and
        ends at once, instead of holding the step: asyncio.run waits for every
        worker thread before it returns."""
        self.closed = True
        for future in list(self._running):
            future.cancel()

    def _on_loop(self, loop, coroutine) -> concurrent.futures.Future:
        """Run a coroutine on the record's loop from a worker thread, cancelled
        by close()."""
        future = asyncio.run_coroutine_threadsafe(coroutine, loop)
        self._running.add(future)
        if self.closed:
            future.cancel()
        return future

    async def lookup(self, source_id: str, query: str, *, field_key: str) -> SourceAnswer:
        if source_id not in self.sources or source_id not in (*SOURCES, *COLLECTION_SOURCES):
            return _answer(
                source_id,
                query,
                LookupStatus.POLICY,
                f"{source_id!r} is not an approved source for this record; nothing was sent",
            )
        try:
            query.encode("utf-8")
        except UnicodeEncodeError:
            return _answer(
                source_id,
                query,
                LookupStatus.POLICY,
                f"The query holds characters that cannot be sent; nothing was sent to {NAMES[source_id]}",
            )
        key = (source_id, cache_key(source_id, query, field_key))
        task = self._answers.get(key)
        if task is None:
            task = asyncio.ensure_future(self._ask(source_id, query, field_key))
            self._answers[key] = task
            task.add_done_callback(
                lambda done, key=key: _forget_failure(self._answers, key, done)
            )
        # Shielded: one caller's cancellation leaves the shared request running.
        answer = await asyncio.shield(task)
        return answer if answer.query == query else dataclasses.replace(answer, query=query)

    async def _ask(self, source_id: str, query: str, field_key: str) -> SourceAnswer:
        if source_id in COLLECTION_SOURCES:
            return await self._collection(collection_registry().get(source_id), query)
        policy = self._registry.get(source_id)
        if not policy.ready:
            return _answer(
                source_id,
                query,
                LookupStatus.POLICY,
                f"{NAMES[source_id]} is not qualified for use; nothing was sent",
            )
        if source_id == "gbif":
            return await self._taxon(query)
        if source_id == "geolocate":
            return await self._geolocate(policy, query, field_key)
        return await self._gazetteer(policy, query, field_key)

    # --- GBIF, with Catalogue of Life and Global Names Verifier alongside ---

    async def _taxon(self, query: str) -> SourceAnswer:
        # verify_taxon is synchronous; it runs in a worker thread and its
        # requests and waits come back to this loop.
        loop = asyncio.get_running_loop()
        verification = await asyncio.to_thread(self._verify, query, loop)
        decided, result = verification.gbif, verification.result
        asked = [call for call in result.sub_calls if call.source == "gbif"]
        status = decided.status
        if status not in ANSWERED:
            # verify_taxon made and retried GBIF's requests: its last call says
            # how it ended, as a status (no HTTP code reaches this far).
            last = asked[-1] if asked else None
            _log_unanswered(
                "gbif",
                GBIF_MATCH_URL,
                attempt=last.attempt if last else 0,
                error=status.value,
                retry_after=last is not None and last.retry_after_seconds is not None,
                sender=self._senders.get(urlsplit(GBIF_MATCH_URL).hostname or ""),
            )
            return _answer(
                "gbif", query, status, _taxon_failure(status, asked), taxonomy_lookup=decided
            )
        candidates = _taxa(decided) if status != LookupStatus.MALFORMED else ()
        note = _taxon_note(verification, candidates)
        evidence = None
        # A name with nothing it may send makes no request: nothing came back.
        if asked and decided.raw_ref and decided.digest:
            evidence = _evidence(
                "gbif",
                status,
                note,
                candidates,
                decided.raw_ref,
                decided.digest,
                deciding=candidates[0] if candidates else None,
            )
        return _answer("gbif", query, status, note, candidates, evidence, decided)

    def _verify(self, query: str, loop: asyncio.AbstractEventLoop) -> Verification:
        def sleep(seconds: float) -> None:
            if self.closed:
                return
            future = self._on_loop(loop, self._sleep(seconds))
            try:
                future.result()
            except concurrent.futures.CancelledError:
                pass  # Closed: the next request fails at once.
            finally:
                self._running.discard(future)

        with httpx.Client(
            transport=_LoopTransport(self, loop),
            headers=HEADERS,
            follow_redirects=False,
        ) as client:
            return verify_taxon(
                query,
                blobs=self.blobs,
                client=client,
                sleep=sleep,
                clock=self._clock,
                place_text=self._place_text,
            )

    async def _send_taxonomy(self, request: httpx.Request) -> httpx.Response:
        """One of verify_taxon's requests: to an approved destination only,
        within 15 s and its own 1 MiB bound. verify_taxon retries it."""
        url = str(request.url)
        if not any(_approved(policy, url) for policy in taxonomy_policies()):
            raise httpx.RequestError("destination is not an approved source", request=request)
        given = request.extensions.get("timeout")
        given = given if isinstance(given, dict) else {}
        request.extensions["timeout"] = {
            part: min(REQUEST_TIMEOUT_SECONDS, given.get(part) or REQUEST_TIMEOUT_SECONDS)
            for part in ("connect", "read", "write", "pool")
        }
        body = bytearray()
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
                response = await self.client.send(request, stream=True, follow_redirects=False)
                try:
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > TAXONOMY_MAX_BYTES:
                            break  # A cut body reads as malformed, as verify_taxon's bound makes it.
                finally:
                    await response.aclose()
        except TimeoutError as error:
            raise httpx.ReadTimeout("no answer in time", request=request) from error
        if response.status_code != 200:
            self._senders[request.url.host] = _sender(url, response.headers, bytes(body))
        kept = {
            name: value
            for name in ("content-type", "retry-after")
            if (value := response.headers.get(name)) is not None
        }
        return httpx.Response(
            response.status_code, headers=kept, content=bytes(body[:TAXONOMY_MAX_BYTES])
        )

    # --- GEOLocate ---

    async def _geolocate(self, policy: SourcePolicy, query: str, field_key: str) -> SourceAnswer:
        try:
            key = FieldKey(field_key)
        except ValueError:
            return _answer(
                "geolocate",
                query,
                LookupStatus.POLICY,
                f"GEOLocate checks a record field, and {field_key!r} is none; nothing was sent",
            )
        try:
            text = interpretation(query, key)
            if len(text) > QUERY_LIMIT:
                raise ValueError(f"a GEOLocate query is at most {QUERY_LIMIT} characters")
            place = geolocate_interpretation(text, key)
        except ValueError as error:
            return _answer(
                "geolocate", query, LookupStatus.POLICY, f"Nothing was sent to GEOLocate: {error}"
            )
        if place.latitude is not None:
            return _answer(
                "geolocate",
                query,
                LookupStatus.POLICY,
                "Nothing was sent to GEOLocate: omit latitude, longitude and radius_km; "
                "a placement is the derivation worker's",
            )
        # The request SourceBroker._execute sends: the place text only, never coordinates.
        url = (
            GEOLOCATE_ENDPOINT
            + "?"
            + urlencode(
                {
                    "Country": place.country,
                    "State": place.state,
                    "County": place.county,
                    "Locality": place.locality,
                    "hwyX": "false",
                    "enableH2O": "false",
                    "doUncert": "true",
                    "doPoly": "false",
                    "displacePoly": "false",
                    "languageKey": "0",
                    "fmt": "json",
                }
            )
        )
        try:
            fetched = await self._response(policy, url)
        except _Unanswered as failure:
            return _answer("geolocate", query, failure.status, failure.note)
        if fetched.status_code != 200:
            return _refused("geolocate", query, fetched.status_code)
        try:
            payload = parse_json(fetched.body)
        except (ValueError, RecursionError):
            payload = None
        try:
            status, found, _count, note = geolocate_verdict(
                policy,
                SourceQuery(source_id="geolocate", field_key=key, query_text=text),
                payload,
            )
        except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError, RecursionError) as error:
            # GEOLocate's answer that it found nothing is no match, not an
            # outage: asked about a country it does not know ("Central
            # America"), it answers {"numResults": 0} with no result set. Any
            # other answer that cannot be read stays unreadable, an outage, as
            # for every other source: a body that is not GEOLocate's answer (an
            # HTML page, a cut body), and an answer that reports a match the
            # parser cannot read, so a reader's text GEOLocate found is never
            # ruled out as no match (G20, G32).
            nothing = _geolocate_found_nothing(payload)
            status = LookupStatus.NO_MATCH if nothing else LookupStatus.MALFORMED
            found = []
            note = ("GEOLocate found no match (it answered no results)" if nothing
                    else "GEOLocate's answer could not be read")
            _log_unreadable("geolocate", fetched.url, status=status, error=type(error).__name__)
        candidates = tuple(
            SourceCandidate(
                name=item["value"],
                authority_id=item["authority_id"],
                detail=f"GEOLocate matched {item['match_name']} in "
                + ", ".join(parent.name for parent in geolocate_parents(place, item["match_admin"]))
                + f"; precision {item['match_precision']}, score {item['match_score']}; "
                f"{item['decimal_latitude']:.6f}, {item['decimal_longitude']:.6f}",
                parents=geolocate_parents(place, item["match_admin"]),
            )
            for item in found
        )
        evidence = _evidence(
            "geolocate", status, note, candidates, fetched.raw_ref, fetched.digest
        )
        return _answer("geolocate", query, status, note, candidates, evidence)

    # --- Getty TGN, Wikidata and NGA ---

    async def _gazetteer(self, policy: SourcePolicy, query: str, field_key: str) -> SourceAnswer:
        source_id, name = policy.id, NAMES[policy.id]
        searched = place_name(query)
        fetched: list[_Fetched] = []
        # Why Getty TGN's search went through its SPARQL endpoint, if it did.
        fallback: list[str] = []

        async def fetch(url: str, params: dict[str, str]) -> tuple[int, bytes]:
            try:
                response = await self._response(policy, url + "?" + urlencode(params))
            except _Unanswered as failure:
                if url == georef_tgn.RECONCILE and failure.status in SEARCH_UNREACHED and not failure.busy:
                    reason = failure.note.removeprefix(f"{name} ")
                    fallback.append(reason)
                    raise historical_gazetteers.SearchUnanswered(reason) from failure
                raise
            fetched.append(response)
            if (
                url == georef_tgn.RECONCILE
                and response.status_code in historical_gazetteers.SEARCH_REFUSALS
            ):
                fallback.append(f"refused the request (HTTP {response.status_code})")
            return response.status_code, response.body

        async def post(url: str, params: dict[str, str]) -> tuple[int, bytes]:
            # Getty TGN's data extension (historical_gazetteers._tgn_extension):
            # a request that got no response ends the records' reading as the
            # SPARQL endpoint's refusal left it.
            try:
                response = await self._response(policy, url, form=tuple(params.items()))
            except _Unanswered as failure:
                reason = failure.note.removeprefix(f"{name} ")
                raise historical_gazetteers.SearchUnanswered(reason) from failure
            fetched.append(response)
            return response.status_code, response.body

        try:
            outcome = await historical_gazetteers.lookup(source_id, searched, fetch, post)
        except _Unanswered as failure:
            note = _searched_instead(name, fallback[0] if fallback else None, failure.note)
            return _answer(source_id, query, failure.status, note)
        status, places = outcome.status, outcome.places
        if status == LookupStatus.SUCCESS:
            # One place is a success only from the reconciliation service: the
            # SPARQL endpoint's search (outcome.fallback) does not match accents
            # or word stems, so the place the name means may be missing from it
            # (historical_gazetteers.SPARQL_FOUND_NOTHING).
            status = (
                LookupStatus.NO_MATCH
                if not places
                else LookupStatus.SUCCESS
                if len(places) == 1 and outcome.fallback is None
                else LookupStatus.AMBIGUOUS
            )
        note = _searched_instead(
            name, outcome.fallback, _gazetteer_note(name, searched, status, outcome, fetched)
        )
        note = _records_instead(name, outcome.extension, note)
        if status not in ANSWERED or not fetched:
            return _answer(source_id, query, status, note)
        levels: Mapping[str, frozenset[str]] = {}
        if source_id == "wikidata" and field_key in LEVEL_FIELDS and places:
            levels = await self._levels(policy, places, fetched)
        candidates = tuple(
            _place(source_id, place, levels.get(place.record_id, frozenset())) for place in places
        )
        # Up to three responses answer one query, and for a county's or a
        # province's Wikidata lookup up to CLASS_READS more (`_levels`): one record names each
        # stored response and its digest, and that record is the evidence.
        record = json.dumps(
            {
                "source": source_id,
                "query": query,
                "searched": searched,
                "status": status.value,
                "exchanges": [
                    {
                        "url": item.url,
                        "http_status": item.status_code,
                        "raw_ref": item.raw_ref,
                        "sha256": item.digest,
                        # A POST's form (TGN ids and property names only) is part of
                        # what was asked; a GET's url holds all of it.
                        **({} if item.form is None else {"form": dict(item.form)}),
                    }
                    for item in fetched
                ],
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        raw_ref = await asyncio.to_thread(self.blobs.put, record)
        evidence = _evidence(
            source_id, status, note, candidates, raw_ref, hashlib.sha256(record).hexdigest()
        )
        return _answer(source_id, query, status, note, candidates, evidence)

    async def _levels(
        self, policy: SourcePolicy, places: Sequence[Place], fetched: list[_Fetched]
    ) -> dict[str, frozenset[str]]:
        """The level classes (georef_wikidata.levels_reached: the first-level
        and the second-level administrative division) each Wikidata place's
        instance-of classes reach through their subclass-of chains, read in
        at most CLASS_READS requests of up to 50 classes each, the classes
        nearest the places first (georef_wikidata.unread_classes). A chain
        longer than that is not followed. Each response read is appended to
        `fetched`, so the answer's evidence names it. A request that gets no
        usable answer ends the reading, and the places keep only what was
        read before it: a level is never inferred, and the lookup itself
        stands."""
        kinds = {place.record_id: [kind.id for kind in place.kinds] for place in places}
        superclasses: dict[str, tuple[str, ...]] = {}
        for _ in range(CLASS_READS):
            wanted = wikidata.unread_classes(
                [kind for found in kinds.values() for kind in found], superclasses
            )[: wikidata.MAX_IDS]
            if not wanted:
                break
            url = wikidata.API + "?" + urlencode(wikidata.classes_params(wanted))
            try:
                response = await self._response(policy, url, attempts=CLASS_READ_ATTEMPTS)
            except _Unanswered:
                break
            if response.status_code != 200:
                break
            outcome, read = wikidata.parse_superclasses(response.status_code, response.body)
            if outcome not in (LookupStatus.SUCCESS, LookupStatus.NO_MATCH):
                break
            fetched.append(response)
            # A class asked and not returned (missing) has no superclass to read.
            superclasses |= dict.fromkeys(wanted, ()) | read
        return {
            record: wikidata.levels_reached(found, superclasses) for record, found in kinds.items()
        }

    # --- The museum-named collection sources (collection_sources) ---

    async def _collection(self, policy: SourcePolicy, query: str) -> SourceAnswer:
        """One collection source's lookup: its adapter builds the requests and reads
        the answers (collection_sources.base); this sends them under the source's
        policy (_response: its allow-list, 15 s, ATTEMPTS with backoff, no redirect,
        every 200 body stored once), and keeps one record naming every request it
        sent and the final answer to each, or for a bundled table its version and the
        rows matched, as the evidence. As for the insect sources, an attempt retried
        after a timeout, a 429 or a server error is not an exchange of its own: the
        record names the request once, with the answer it finally read.

        A refusal (401, 403), a redirect or any other status outside
        collection_sources.ANSWER_CODES ends the lookup with no evidence, as
        `_refused` words it. A success is exactly one candidate that is not a
        fallback (Outcome.deciding); an adapter's success that is not becomes
        ambiguous, so a value never settles on a fallback or on one of several."""
        source_id, name = policy.id, NAMES[policy.id]
        row = collection_sources.SOURCES[source_id]
        if not policy.ready:
            why = row.not_ready or f"{name} is not qualified for use"
            return _answer(source_id, query, LookupStatus.POLICY, f"{why}; nothing was sent")
        searched = " ".join(query.split())
        if not searched or len(searched) > QUERY_LIMIT:
            return _answer(
                source_id,
                query,
                LookupStatus.POLICY,
                f"A {name} query is one name of 1 to {QUERY_LIMIT} characters; nothing was sent",
            )
        fetched: list[_Fetched] = []

        async def fetch(url: str, params: Mapping[str, str]) -> tuple[int, bytes]:
            if source_id in collection_sources.LOCAL:
                raise _Unanswered(LookupStatus.POLICY, f"{name} is a bundled table; nothing was sent")
            target = url + ("?" + urlencode(dict(params)) if params else "")
            response = await self._response(policy, target)
            fetched.append(response)
            if response.status_code not in collection_sources.ANSWER_CODES:
                refused = _refused(source_id, query, response.status_code)
                raise _Unanswered(refused.status, refused.note)
            return response.status_code, response.body

        try:
            outcome = await collection_sources.ADAPTERS[source_id](searched, fetch)
        except _Unanswered as failure:
            return _answer(source_id, query, failure.status, failure.note)
        except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError, RecursionError) as error:
            # An answer the adapter could not read (base.Unreadable is a ValueError).
            _log_unreadable(
                source_id,
                fetched[-1].url if fetched else policy.terms_locator,
                status=LookupStatus.MALFORMED,
                error=type(error).__name__,
            )
            outcome = collection_sources.Outcome(
                LookupStatus.MALFORMED, f"{name}'s answer could not be read"
            )
        status, note = outcome.status, outcome.note
        deciding = outcome.deciding()
        if status == LookupStatus.SUCCESS and deciding is None:
            status = LookupStatus.AMBIGUOUS
            note = f"{note} (more than one record, or only a fallback, answers it: not a success)"
        if status not in ANSWERED or (source_id not in collection_sources.LOCAL and not fetched):
            return _answer(source_id, query, status, note)
        prefix = row.authority_prefix
        candidates = tuple(
            item.source_candidate(prefix)
            for item in outcome.candidates[: collection_sources.base.MAX_CANDIDATES]
        )
        record = json.dumps(
            {
                "source": source_id,
                "query": query,
                "searched": searched,
                "status": status.value,
                "exchanges": [
                    {
                        "url": item.url,
                        "http_status": item.status_code,
                        "raw_ref": item.raw_ref,
                        "sha256": item.digest,
                    }
                    for item in fetched
                ],
                **({"record": dict(outcome.record)} if outcome.record else {}),
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()
        raw_ref = await asyncio.to_thread(self.blobs.put, record)
        shown = (
            deciding.source_candidate(prefix)
            if status == LookupStatus.SUCCESS and deciding is not None
            else None
        )
        evidence = _evidence(
            source_id, status, note, candidates, raw_ref, hashlib.sha256(record).hexdigest(),
            deciding=shown,
        )
        return _answer(source_id, query, status, note, candidates, evidence)

    # --- HTTP ---

    async def _response(
        self,
        policy: SourcePolicy,
        url: str,
        attempts: int = ATTEMPTS,
        form: tuple[tuple[str, str], ...] | None = None,
    ) -> _Fetched:
        """The final response to a GET of `url`, or to a POST of `form` to it,
        shared by every query of this record that needs it, sent at most
        `attempts` times (_get). Raises _Unanswered when none came back."""
        try:
            validate_destination(policy, url)
        except ValueError:
            raise _Unanswered(
                LookupStatus.POLICY,
                f"The request is outside {NAMES[policy.id]}'s approval; nothing was sent",
            ) from None
        key = url if form is None else (url, form)
        task = self._responses.get(key)
        if task is None:
            task = asyncio.ensure_future(self._fetch(policy, url, attempts, form))
            self._responses[key] = task
            task.add_done_callback(
                lambda done: _forget_failure(self._responses, key, done, keep=(_Unanswered,))
            )
        return await asyncio.shield(task)

    async def _fetch(
        self,
        policy: SourcePolicy,
        url: str,
        attempts: int = ATTEMPTS,
        form: tuple[tuple[str, str], ...] | None = None,
    ) -> _Fetched:
        response = await self._get(policy, url, attempts, form)
        if response.status_code != 200:
            return response
        raw_ref = await asyncio.to_thread(self.blobs.put, response.body)
        return dataclasses.replace(
            response, raw_ref=raw_ref, digest=hashlib.sha256(response.body).hexdigest()
        )

    async def _get(
        self,
        policy: SourcePolicy,
        url: str,
        attempts: int = ATTEMPTS,
        form: tuple[tuple[str, str], ...] | None = None,
    ) -> _Fetched:
        """One GET (a POST of `form` when there is one) with retries: a rate limit, a server error, a timeout or a
        transport error is tried again, `attempts` times in all (ATTEMPTS
        unless the caller sends fewer), with backoff and
        jitter and never sooner than the provider's Retry-After. A Retry-After
        over RETRY_AFTER_LIMIT_SECONDS ends the retries; any other answer is final.
        A final answer other than 200 (a refusal, a redirect, which is never
        followed) and a request that got none are logged (_log_unanswered),
        with who sent the last response that was no answer (_sender)."""
        name = NAMES[policy.id]
        tries = f"{attempts} attempt{'s' if attempts != 1 else ''}"
        for attempt in range(1, attempts + 1):
            wait, retry, code, error, sender = None, "", None, None, None
            try:
                # GEOLocate's turn (SOURCE_PACER) further off than a slot's
                # wait is busy too; the request takes no turn.
                pacer = self._collection_pacer if policy.id in COLLECTION_SOURCES else self._pacer
                if not await pacer.wait(policy.id, limit=SLOT_WAIT_SECONDS):
                    raise SlotBusy(policy.id)
                async with self._slots.slot(policy.id):
                    code, body, headers = await self._read(url, policy.max_response_bytes, name, form)
                retry = headers.get("retry-after", "")
            except _Unanswered:
                _log_unanswered(policy.id, url, attempt=attempt, error="response_too_large")
                raise
            except SlotBusy:
                # No slot or turn within SLOT_WAIT_SECONDS: this request is
                # not sent, and the lookup gives up rather than spend its
                # field's time waiting.
                _log_unanswered(policy.id, url, attempt=attempt, error="slot_busy")
                sent = "" if attempt == 1 else f" again after {attempt - 1} attempt{'s' if attempt > 2 else ''}"
                raise _Unanswered(LookupStatus.TIMEOUT, f"{name} was busy; this lookup was not sent{sent}",
                    busy=True) from None
            except (httpx.TimeoutException, TimeoutError) as failure:
                status, note = LookupStatus.TIMEOUT, f"{name} did not answer after {tries}"
                error = type(failure).__name__
            except httpx.HTTPError as failure:
                status, note = (
                    LookupStatus.PROVIDER,
                    f"{name} could not be reached after {tries}",
                )
                error = type(failure).__name__
            else:
                if code != 200:
                    sender = _sender(url, headers, body)
                if code != 429 and code < 500:
                    if code != 200:
                        _log_unanswered(
                            policy.id, url, attempt=attempt, http_status=code,
                            retry_after=bool(retry), sender=sender,
                        )
                    return _Fetched(url, code, body, form=form)
                status = LookupStatus.RATE_LIMITED if code == 429 else LookupStatus.PROVIDER
                note = (
                    f"{name} was still rate limiting after {tries}"
                    if code == 429
                    else f"{name} failed with HTTP {code} after {tries}"
                )
                wait = retry_after(retry)
                if wait is not None and wait > RETRY_AFTER_LIMIT_SECONDS:
                    _log_unanswered(
                        policy.id, url, attempt=attempt, http_status=code, retry_after=True,
                        sender=sender,
                    )
                    raise _Unanswered(
                        status,
                        f"{name} asked to wait {wait} s before another request, "
                        f"longer than a lookup waits",
                    )
            if attempt < attempts:
                await self._sleep(retry_delay(attempt, wait))
        _log_unanswered(
            policy.id, url, attempt=attempts, http_status=code, error=error,
            retry_after=bool(retry), sender=sender,
        )
        raise _Unanswered(status, note)

    async def _read(
        self,
        url: str,
        limit: int,
        name: str,
        form: tuple[tuple[str, str], ...] | None = None,
    ) -> tuple[int, bytes, dict[str, str]]:
        """A GET's status, body and KEPT_HEADERS; a POST's of `form` when there is one."""
        async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
            async with self.client.stream(
                "GET" if form is None else "POST",
                url,
                data=None if form is None else dict(form),
                headers=HEADERS,
                timeout=REQUEST_TIMEOUT_SECONDS,
                follow_redirects=False,
            ) as response:
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > limit:
                        raise _Unanswered(
                            LookupStatus.MALFORMED,
                            f"{name}'s answer is longer than {limit:,} bytes",
                        )
                kept = {
                    header: value
                    for header in KEPT_HEADERS
                    if (value := response.headers.get(header)) is not None
                }
                return response.status_code, bytes(body), kept


def _approved(policy: SourcePolicy, url: str) -> bool:
    try:
        validate_destination(policy, url)
    except ValueError:
        return False
    return True


def _refused(source_id: str, query: str, code: int) -> SourceAnswer:
    return _answer(
        source_id,
        query,
        REFUSED.get(code, LookupStatus.PROVIDER),
        f"{NAMES[source_id]} refused the request with HTTP {code}",
    )


def _classification(levels) -> str | None:
    """A classification as class > order > family."""
    names = [
        level["name"]
        for level in levels or ()
        if isinstance(level, dict)
        and level.get("rank") in ("CLASS", "ORDER", "FAMILY")
        and level.get("name")
    ]
    return " > ".join(names) or None


def _taxa(lookup: Lookup) -> tuple[SourceCandidate, ...]:
    """GBIF's usages, the settled one first (for a cleared synonym its accepted
    usage), then the other usage and GBIF's alternatives, at most MAX_TAXA."""
    classification = _classification((lookup.metadata or {}).get("classification"))
    found: list[SourceCandidate] = []
    seen: set[str] = set()
    for item in lookup.candidates:
        alternative = "diagnostics" in item
        usage = item.get("usage") if alternative else item
        if not isinstance(usage, dict) or not usage.get("key") or not usage.get("name"):
            continue
        key = str(usage["key"])
        if key in seen:
            continue
        seen.add(key)
        parts = [
            usage.get("status"),
            _classification(item.get("classification")) if alternative else classification,
        ]
        if alternative:
            match = (item.get("diagnostics") or {}).get("matchType")
            parts.append(f"alternative, {match.lower()} match" if match else "alternative")
        found.append(
            SourceCandidate(
                name=usage.get("scientificName") or usage["name"],
                authority_id=f"gbif:{key}",
                kind=usage.get("rank"),
                detail="; ".join(part for part in parts if part) or None,
            )
        )
        if len(found) == MAX_TAXA:
            break
    return tuple(found)


def _taxon_note(verification: Verification, candidates: Sequence[SourceCandidate]) -> str:
    """What GBIF decided, and whether Catalogue of Life or Global Names Verifier
    disagreed or did not answer, in one sentence."""
    decided, result = verification.gbif, verification.result
    if "no_scientific_name" in result.warnings:
        return "The query writes no scientific name, so nothing was sent to GBIF"
    if not any(call.source == "gbif" for call in result.sub_calls):
        return "Nothing was sent to GBIF: the genus is in doubt or is place text"
    asked = decided.query.get("scientificName", "")
    status = decided.status
    if status == LookupStatus.MALFORMED:
        return "GBIF's answer could not be read"
    if status == LookupStatus.SUCCESS and candidates:
        settled = candidates[0]
        decision = f"GBIF settles {asked!r} as {settled.name}" + (
            f" at {settled.kind.lower()} rank" if settled.kind else ""
        )
    elif status == LookupStatus.NO_MATCH:
        decision = f"GBIF has no match for {asked!r}"
    else:
        match = ((decided.metadata or {}).get("diagnostics") or {}).get("matchType")
        decision = (
            f"GBIF cannot settle {asked!r} ({(match or 'unclear').lower()} match, "
            f"{len(candidates)} candidate{'s' if len(candidates) != 1 else ''})"
        )
        if (decided.metadata or {}).get("partly_read"):
            decision += ", the name read only in part"
    said = []
    for source, name in SUPPORT.items():
        if f"taxonomy_support_unavailable:{source}" in result.warnings:
            said.append(f"{name} did not answer")
        elif f"taxonomy_source_disagreement:{source}" in result.warnings:
            said.append(f"{name} disagrees")
    support = " and ".join(said) or "neither Catalogue of Life nor Global Names Verifier disagrees"
    return f"{decision}; {support}"


def _taxon_failure(status: LookupStatus, asked: Sequence[SourceCall]) -> str:
    what = {
        LookupStatus.TIMEOUT: "did not answer",
        LookupStatus.RATE_LIMITED: "was rate limiting",
        LookupStatus.AUTHENTICATION: "refused access",
        LookupStatus.AUTHORIZATION: "refused access",
    }.get(status, "failed")
    count = len(asked)
    return f"GBIF {what} ({count} attempt{'s' if count != 1 else ''})"


# A country code as NGA gives it: two capital letters.
COUNTRY_CODE = re.compile(r"[A-Z]{2}")


def _parent(source_id: str, ref: Ref, *, country: bool = False) -> PlaceRef:
    """A parent place as the gazetteer names it. Getty TGN and Wikidata name a
    parent by its own record (a TGN subject, a Wikidata item), so it carries
    that record's authority_id; NGA names a first-order unit code and a
    country code, which are no NGA record. NGA's country code is the parent's
    iso_code too (georef_nga._place: the first two letters of its first-order
    unit code, which its answers write in ISO 3166-1 alpha-2, "CR-L" for
    Costa Rica's Limon, "HN-YO" for Honduras's Yoro, "PH-DVC" for the
    Philippines' Davao: tests/fixtures/georeferencing/nga_units.json)."""
    record = f"{source_id}:{ref.id}" if source_id in ("tgn", "wikidata") and ref.id else None
    code = ref.id if country and source_id == "nga" and COUNTRY_CODE.fullmatch(ref.id or "") else None
    return PlaceRef(ref.name or ref.id, record, code)


def _place(source_id: str, place: Place, levels: frozenset[str] = frozenset()) -> SourceCandidate:
    """A gazetteer place as a candidate: its name, record, kinds (at most
    MAX_KINDS), parents and the ISO code of its own record. A Wikidata place
    whose classes reach the second-level administrative division and not the
    first-level one (`levels`, ApprovedSources._levels) also has that class's
    name among its kinds, which agreement.PLACE_LEVELS reads as a county's
    level. One whose classes reach the first-level one, alone or with the
    second, has the first-level class's name among its kinds instead, and
    agreement.at_level takes it at no county's level, whatever its other
    kinds say ("county": Codex's review of #325 at 9f5319ca)."""
    kinds = [kind.name or kind.id for kind in place.kinds if kind.name or kind.id][:MAX_KINDS]
    if levels == {wikidata.SECOND_LEVEL}:
        kinds = list(dict.fromkeys([*kinds, wikidata.LEVEL_NAMES[wikidata.SECOND_LEVEL]]))
    elif wikidata.FIRST_LEVEL in levels:
        kinds = list(dict.fromkeys([*kinds, wikidata.LEVEL_NAMES[wikidata.FIRST_LEVEL]]))
    parents = [_parent(source_id, parent) for parent in place.parents]
    if place.country and (place.country.name or place.country.id) not in [p.name for p in parents]:
        parents.append(_parent(source_id, place.country, country=True))
    detail = "in " + ", ".join(parent.name for parent in parents) if parents else ""
    valid = " ".join(
        part
        for part in (
            f"from {place.valid_from}" if place.valid_from else "",
            f"until {place.valid_to}" if place.valid_to else "",
        )
        if part
    )
    if valid:
        detail += ("; " if detail else "") + "valid " + valid
    return SourceCandidate(
        name=place.name,
        authority_id=f"{source_id}:{place.record_id}",
        kind=", ".join(kinds) or None,
        detail=detail or None,
        parents=tuple(parents),
        # A record that names an end date (a dissolved state, a former colony)
        # carries no code: ISO may have given its code to another country
        # since ("AI", "GE" and "BQ" of three former colonies on Wikidata).
        iso_code=place.iso_code if place.valid_to is None else None,
    )


def _searched_instead(name: str, fallback: str | None, note: str) -> str:
    """The note of a Getty TGN search that went through the SPARQL endpoint
    because the reconciliation service refused the request or got no answer
    (`fallback`): that comes first, with what that search cannot match, then
    what the search found."""
    if fallback is None:
        return note
    return (
        f"{name}'s search {fallback}; searched Getty's SPARQL endpoint instead, "
        f"whose search does not match accents or word stems. {note}"
    )


def _records_instead(name: str, why: str | None, note: str) -> str:
    """The note of a Getty TGN lookup whose places were read through the
    reconciliation service's data extension because the SPARQL endpoint
    refused the request (`why`): that comes first, with what the places lack,
    then what the lookup found."""
    if why is None:
        return note
    return (
        f"{name}'s SPARQL endpoint {why}; the places' details were read from its "
        f"reconciliation service instead, which names their place types and "
        f"ancestors but gives no ids for them. {note}"
    )


def _gazetteer_note(
    name: str,
    query: str,
    status: LookupStatus,
    outcome: historical_gazetteers.HistoricalLookup,
    fetched: Sequence[_Fetched],
) -> str:
    places = outcome.places
    if status in (LookupStatus.SUCCESS, LookupStatus.AMBIGUOUS) and len(places) == 1:
        return f"{name} has one place for {query!r}: {places[0].name}"
    if status == LookupStatus.AMBIGUOUS and places:
        return f"{name} has {len(places)} places for {query!r}"
    if status == LookupStatus.AMBIGUOUS:
        return f"{name} cannot settle {query!r}: {outcome.reason or 'its answer was incomplete'}"
    if status in (LookupStatus.NO_MATCH, LookupStatus.EMPTY):
        return f"{name} has no place for {query!r}"
    if status == LookupStatus.POLICY:
        return f"Nothing was sent to {name}: {outcome.reason or 'the place text was refused'}"
    if status == LookupStatus.MALFORMED and outcome.unread:
        return f"{name} found places but its {outcome.unread} reply could not be read"
    if status == LookupStatus.MALFORMED:
        return f"{name}'s answer could not be read" + (
            f": {outcome.reason}" if outcome.reason else ""
        )
    code = fetched[-1].status_code if fetched else None
    if code is not None and code != 200:
        return f"{name} refused the request with HTTP {code}"
    return f"{name} reported {status.value.replace('_', ' ')}"
