# Collection lookup sources (2026-12-03)

Field research settles a value only on recorded support (FIELD_RESEARCH.md). Until now its lookup
sources were the five the insect profile uses: GBIF, GEOLocate, Getty TGN, Wikidata and NGA. This
document describes the sources added for the museum's other collections, in
`src/specimen_digitization/field_research/collection_sources/`.

## Where they come from

The email "Additional Label Images and Info" (Gantz Family Collections Center to the owner,
2026-10-21 and 2026-10-23) names the sites each collection's staff use to verify label data. The
owner's instruction, typed 2026-12-03: "We should use this in addition to the general ones we
already do like the EMu and GBIF but localize as a collection."

Only sites the email names are sources. Macrostrat is not one: a recording of its international
intervals is used in a test, to cross-check the bundled time-scale table, and nowhere else. TDWG
is a standards body, not a lookup. GEOLocate was already a source.

## The table the collection profiles read

`collection_sources.SOURCE_TABLE` has one `CollectionSource` row per source:

| Field | Meaning |
|---|---|
| `id` | the source id an expert passes to its lookup tool |
| `name` | the display name, also used in notes |
| `confirms` | the kind of value the source can confirm |
| `query_form` | the plain-text query an expert writes, with examples |
| `role` | `decides`: one of its records can settle a value by its authority id; `supports`: its answer corroborates another source's |
| `authority_prefix` | the prefix of its candidates' authority ids (`<prefix>:<record id>`) |
| `not_ready` | why the harness sends it no request, or None |

The table names no field. Which field of which collection asks which source is the collection
profiles' decision. A record asks a collection source only when its `ApprovedSources(sources=...)`
names it. The default is `field_research.sources.SOURCES`, the five insect sources, and that is what
the production step passes today.

## The sources

| Source (`id`) | Confirms | Role | Route | State |
|---|---|---|---|---|
| USGS Geolex (`geolex`) | a lithostratigraphic unit of the USA | decides | `ngmdb.usgs.gov/connect/apiv1/geolex/units/?units_in=` (JSON) | ready |
| GSA Geologic Time Scale v. 6.0 and GeoWhen (`time_scale`) | an interval or stage name and its age | decides | bundled `collection_sources/time_scale.json`, no request | ready |
| Paleobiology Database (`paleobiodb`) | a fossil taxon's name, rank and classification | decides | `paleobiodb.org/data1.2/taxa/list.json` | ready |
| fossiilid.info (`fossiilid`) | a fossil taxon's name, chiefly Baltic | supports | `rwapi.geoloogia.info/api/v1/public/taxa/` (SARV's public API) | ready |
| WoRMS (`worms`) | an invertebrate taxon's name and its status | decides | `www.marinespecies.org/rest/AphiaRecordsByName/<name>` | ready |
| Mindat (`mindat`) | a mineral or rock name | decides | `api.mindat.org/v1/geomaterials/` | not ready: needs an API key |

What each one does with a label's value:
- Geolex takes a unit name, optionally with a state ("Jeffersonville, Indiana"). The state is
  checked against the usage that carries the name, not against any usage of the unit. A page
  of results that is not complete settles nothing.
- The time scale holds 177 rows transcribed from GSA's chart v. 6.0 (2022) and all 748 rows of
  GeoWhen's stage list. Each origin is recorded with its URL, its file's SHA-256 and the date it
  was retrieved. GSA rows take precedence. "Lower" and "Upper" match GSA's "Early" and "Late"
  epochs, and nothing else is matched loosely. It is the only source that sends no request: its
  readiness row pins the table's SHA-256, so a changed table is not ready until that row changes
  with it. The transcription is checked against the GeoWhen original line by line, and against a
  recording of Macrostrat's international intervals for all 163 names they share.
- PBDB and fossiilid.info take a genus or a species. When a species is absent, one more request
  asks for its genus. A genus found comes back as a fallback, its detail starting `FALLBACK`, and
  the answer stays not found.
- WoRMS takes a scientific name. When the name found is not accepted and points to a valid name,
  one more request reads that record, because a valid name in WoRMS need not be accepted itself.
  "Lucina edentula" (worms:216429, unaccepted) points to Anodontia edentula (worms:605402), whose
  own status was "nomen dubium" when recorded. The answer says both.
- An HTTP 404 never reads as "not found". It reads as the source being unavailable, so a moved
  endpoint cannot rule a name out. Only WoRMS answers 204 for a name it does not hold.

## The rules they follow

Each source has a policy in `research_harness.sources.collections_registry()`, kept apart from
`insects_registry()` so the insect registry, its digest and the committed pins do not change. Each
policy has:
- https only, one exact host and a path pattern;
- no role and no field of the six-specialist harness, so `SourceRegistry.allowed` never offers it;
- a 1 MB body bound.

A source is used only when its readiness row in
`research_harness.source_readiness.COLLECTION_SOURCE_READINESS` is committed. Those rows are
separate from `SOURCE_READINESS`, which the committed pins read.

`ApprovedSources._collection` sends every request. It holds each request to the policy's
allow-list, a 15 s bound and three attempts with backoff, and never follows a redirect. Each
network source has its own pacer, at most one request a second for the process
(`COLLECTION_PACER`), apart from GEOLocate's. Every 200 body is stored once. One stored record
names every request the lookup sent and the final answer to each, with its URL, HTTP status,
stored body and SHA-256, and that record is the answer's evidence. As for the insect sources, an
attempt retried after a timeout, a rate limit or a server error is not recorded on its own: the
request appears once, with the answer finally read. For the bundled time scale, the record holds the table's version,
its SHA-256 and the rows matched.

The answer's status is one of:
- found (`success`): exactly one record, never a fallback, answers the name. An adapter's success
  that is not exactly one such record becomes `ambiguous`;
- not found (`no_match`): a genus fallback may come with it. Its candidate's detail starts with
  "FALLBACK", and it settles nothing;
- ambiguous (`ambiguous`): several records answer the name, or the answer is incomplete;
- source unavailable (`timeout`, `provider_error`, `rate_limited`, `malformed_response`);
- access refused (`authentication_error` for HTTP 401, `authorization_error` for 403): these
  carry no evidence.

## Insect records are unchanged

`tests/field_research/collection_sources/test_csrc_seam.py` replays a fixed script of 23 lookups
through an insect record's sources. The script covers all five insect sources and asks every
collection source id as an insect record would. Each request, answer and stored evidence is
compared with a trace captured on origin/main at d195250d, before these sources existed, and must
match byte for byte. The test also pins the insect registry's digest and the capture policies'
digest at their values on that commit.

## Not built

Weblex Canada (https://weblex.canada.ca/WeblexNet4/LithoSearch_e.aspx) has no API. Its search
form posts back to itself and answers HTTP 302 to `LithoResult_e.aspx` with no query string; the
results live in the server's session. A GET of that page with the session's cookie was itself
redirected back to the search form (probed 2026-12-03). The harness follows no redirect and keeps
no session, so no lookup fits its rules, and no workaround was built. The reason is kept in
`collection_sources.UNBUILT`.

## Mindat

Mindat answers only requests that carry an API key. Without one it answers HTTP 401. Its policy
says `credentials_required`, and `SourcePolicy.ready` refuses any such source. So the adapter is
built and tested against Mindat's documented response shape (its OpenAPI schema, read 2026-12-03),
but no request is ever sent: a Mindat lookup answers `policy_blocked`, with a note saying it needs
an API key. Two things would have to happen to use it:
- someone creates a Mindat account and its key is stored as a secret;
- the rule that no lookup source may need credentials changes for Mindat.

Neither is decided here.

## Before production relies on them

The readiness rows were qualified by live probes from the owner's workstation on 2026-12-03. Getty
TGN once answered 403 to Cloud Run while answering the workstation, so each source should be
probed once from production before a profile relies on it there.
