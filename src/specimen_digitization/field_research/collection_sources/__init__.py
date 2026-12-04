"""The lookup sources the museum named for its other collections.

Origin: the email "Additional Label Images and Info" (Gantz Family Collections Center
to the owner, 2026-10-21 and 2026-10-23) names the sites each collection's staff use to
verify label data, and the owner's instruction of 2026-12-03: "We should use this in
addition to the general ones we already do like the EMu and GBIF but localize as a
collection."

One module per source, each an adapter in base's form (`lookup(query, fetch)`).
field_research.sources.ApprovedSources sends their requests, under the policies of
research_harness.sources.collections_registry, and stores every answer as evidence.
Which field of which collection asks which source is the collection profiles'
decision, not this package's: SOURCE_TABLE describes each source for them.

Not built: Weblex Canada (Canadian lithostratigraphy). Its search is an ASP.NET form
whose POST answers a redirect to a results page bound to server session state, and
the harness follows no redirect and keeps no session (UNBUILT).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Literal

from . import fossiilid, geolex, mindat, paleobiodb, time_scale, worms
from .base import ANSWER_CODES, Candidate, Fetch, Outcome

Lookup = Callable[[str, Fetch], Awaitable[Outcome]]


@dataclass(frozen=True)
class CollectionSource:
    """One source as the collection profiles see it.

    - `id`: the source id an expert passes to its lookup tool;
    - `name`: the source's display name;
    - `confirms`: the kind of value it can confirm;
    - `query_form`: the plain-text query the expert writes, with an example;
    - `role`: "decides" when one of its records can settle a value by its authority id,
      "supports" when its answer only corroborates another source's;
    - `authority_prefix`: the prefix of its candidates' authority ids;
    - `not_ready`: why the harness does not send it requests yet, or None when it does
      once its readiness row is committed (research_harness.source_readiness).
    """

    id: str
    name: str
    confirms: str
    query_form: str
    role: Literal["decides", "supports"]
    authority_prefix: str
    not_ready: str | None = None


SOURCE_TABLE: tuple[CollectionSource, ...] = (
    CollectionSource(
        id="geolex",
        name="USGS Geolex",
        confirms="a lithostratigraphic unit of the USA (formation, group, member)",
        query_form=(
            "the unit's name as the label writes it, optionally followed by a comma and "
            "a US state name or two-letter code: \"Jeffersonville\", \"Jeffersonville, Indiana\""
        ),
        role="decides",
        authority_prefix="geolex",
    ),
    CollectionSource(
        id="time_scale",
        name="GSA Geologic Time Scale v. 6.0 and GeoWhen",
        confirms=(
            "a chronostratigraphic name (eon, era, period, epoch, age or a regional or "
            "obsolete stage) and its age in millions of years"
        ),
        query_form="one interval or stage name: \"Emsian\", \"Early Devonian\", \"Ordovician\"",
        role="decides",
        authority_prefix="timescale",
    ),
    CollectionSource(
        id="paleobiodb",
        name="Paleobiology Database",
        confirms="a fossil taxon's name, rank and classification",
        query_form=(
            "a scientific name without its author, genus or genus and species: "
            "\"Coronura diurus\", \"Protaspis\""
        ),
        role="decides",
        authority_prefix="pbdb",
    ),
    CollectionSource(
        id="fossiilid",
        name="fossiilid.info (SARV)",
        confirms="a fossil taxon's name, chiefly Baltic and Estonian",
        query_form="a scientific name without its author: \"Dalmanites\"",
        role="supports",
        authority_prefix="fossiilid",
    ),
    CollectionSource(
        id="worms",
        name="World Register of Marine Species",
        confirms=(
            "an invertebrate taxon's name, whether WoRMS accepts it, and the valid "
            "name it points to when it does not"
        ),
        query_form=(
            "a scientific name without its author: \"Anodontia alba\", \"Lucina edentula\""
        ),
        role="decides",
        authority_prefix="worms",
    ),
    CollectionSource(
        id="mindat",
        name="Mindat",
        confirms="a mineral or rock name",
        query_form="one mineral name: \"Fluorite\"",
        role="decides",
        authority_prefix="mindat",
        not_ready=(
            "Mindat answers only requests that carry an API key, and the harness sends no "
            "source a credential (SourcePolicy.ready)"
        ),
    ),
)

SOURCES: Mapping[str, CollectionSource] = {row.id: row for row in SOURCE_TABLE}
SOURCE_IDS: tuple[str, ...] = tuple(SOURCES)

ADAPTERS: Mapping[str, Lookup] = {
    "geolex": geolex.lookup,
    "time_scale": time_scale.lookup,
    "paleobiodb": paleobiodb.lookup,
    "fossiilid": fossiilid.lookup,
    "worms": worms.lookup,
    "mindat": mindat.lookup,
}

# Sources that answer from a bundled table: no request is sent.
LOCAL = frozenset({"time_scale"})

UNBUILT: Mapping[str, str] = {
    "weblex": (
        "Weblex Canada (https://weblex.canada.ca/WeblexNet4/LithoSearch_e.aspx) has no API. "
        "Its search form POSTs back to itself and answers HTTP 302 to LithoResult_e.aspx with "
        "no query string; the results live in server session state, and a GET of that page "
        "with the session's cookie was itself redirected back to the search form (probed "
        "2026-12-03). The harness follows no redirect and keeps no session, so no lookup "
        "can be made within its rules."
    ),
}

__all__ = [
    "ADAPTERS",
    "ANSWER_CODES",
    "Candidate",
    "CollectionSource",
    "Fetch",
    "LOCAL",
    "Outcome",
    "SOURCES",
    "SOURCE_IDS",
    "SOURCE_TABLE",
    "UNBUILT",
]
