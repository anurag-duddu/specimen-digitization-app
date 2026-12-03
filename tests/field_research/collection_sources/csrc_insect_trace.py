"""What an insect record's approved sources send and answer, for a fixed script of lookups.

The trace is every request ApprovedSources sends (method, URL, form) and every answer
(status, note, candidates, evidence) for the script below, run offline over the
recorded answers of tests/field_research/test_sources.py, with ApprovedSources' default
sources, as the production step builds it (step._production_tools). The script asks the
five insect sources and also every collection source id, as an insect expert could if a
model named one: on main those ids are not approved sources, and they must stay so for an
insect record.

The committed trace, `insect_trace_main.json`, was made by running this module on
origin/main before the collection sources existed (see test_csrc_insect_invariance.py);
the test runs it again on this branch and requires the same trace. It imports only names
that exist on that commit.

Run: `python tests/field_research/collection_sources/csrc_insect_trace.py <out.json>`.
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import test_sources as recorded  # noqa: E402  (tests/field_research/test_sources.py)

# The collection source ids as of the change that added them, written out so this
# module also runs on a commit that has none of them.
COLLECTION_IDS = ("geolex", "time_scale", "paleobiodb", "fossiilid", "worms", "mindat", "weblex")

SCRIPT = (
    ("gbif", "Apis mellifera", "taxon"),
    ("gbif", "Apis", "taxon"),
    ("geolocate", recorded.YEPOCAPA, "city"),
    ("tgn", "Chimaltenango", "city"),
    ("tgn", "Yepocapa", "city"),
    ("wikidata", "Davao Province", "city"),
    ("wikidata", "Chimaltenago", "city"),
    ("nga", "Mount Talomo", "city"),
    ("nga", "Yepocapa", "city"),
    *((source, "Jeffersonville", "taxon") for source in COLLECTION_IDS),
    *((source, "Coronura diurus", "taxon") for source in COLLECTION_IDS),
)


def _reply(request: httpx.Request):
    host = request.url.host
    if host in ("api.gbif.org", "verifier.globalnames.org", "api.checklistbank.org"):
        return recorded.taxonomy(recorded.gbif_match("EXACT", recorded.MELLIFERA))(request)
    if host in ("geo-locate.org", "www.geo-locate.org"):
        return recorded.recorded_geolocate("yepocapa-modern.json")(request)
    return recorded.gazetteers()(request)


def _candidate(item) -> dict:
    return {
        "name": item.name,
        "authority_id": item.authority_id,
        "kind": item.kind,
        "detail": item.detail,
        "parents": [[ref.name, ref.authority_id, ref.iso_code] for ref in item.parents],
        "iso_code": item.iso_code,
    }


async def _run(root: Path) -> dict:
    tools, server, _, blobs = recorded.make(root, _reply)
    answers = []
    for source, query, field_key in SCRIPT:
        before = len(server.requests)
        answer = await tools.lookup(source, query, field_key=field_key)
        evidence = answer.evidence
        answers.append(
            {
                "source": source,
                "query": query,
                "field_key": field_key,
                "status": answer.status.value,
                "note": answer.note,
                "candidates": [_candidate(item) for item in answer.candidates],
                "evidence": None
                if evidence is None
                else {
                    "kind": evidence.kind,
                    "source": evidence.source,
                    "locator": evidence.locator,
                    "excerpt": evidence.excerpt,
                    "digest": evidence.digest,
                    "stored": blobs.get(evidence.raw_ref).decode("utf-8"),
                },
                "requests": [
                    {
                        "method": request.method,
                        "url": str(request.url),
                        "body": request.content.decode("utf-8", errors="replace"),
                    }
                    for _, request in server.requests[before:]
                ],
            }
        )
    tools.close()
    return {"sources": list(tools.sources), "answers": answers}


def trace() -> dict:
    with tempfile.TemporaryDirectory() as root:
        return asyncio.run(_run(Path(root)))


if __name__ == "__main__":
    Path(sys.argv[1]).write_text(
        json.dumps(trace(), indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8"
    )
