"""The collection sources' seam: their registry, the source table, ApprovedSources'
`_collection` branch, and the proof that an insect record's lookups are unchanged.

Offline: recorded answers (csrc_replay) and adapters stood in by small functions."""

from __future__ import annotations

import hashlib
import json

import httpx
import pytest

import csrc_insect_trace
from csrc_replay import FIXTURES, Clock, approved, recorded

from specimen_digitization.application.domain import LookupStatus
from specimen_digitization.application.storage import LocalBlobs
from specimen_digitization.field_research import collection_sources
from specimen_digitization.field_research.collection_sources import (
    ADAPTERS,
    LOCAL,
    SOURCE_IDS,
    SOURCE_TABLE,
    UNBUILT,
    Candidate,
    Outcome,
)
from specimen_digitization.field_research.collection_sources.base import Unreadable
from specimen_digitization.field_research.sources import (
    COLLECTION_SOURCES,
    NAMES,
    SOURCES,
    ApprovedSources,
    approved_registry,
    collection_registry,
)
from specimen_digitization.research_harness.committed_pins import (
    _capture_policies,
    _committed_registry,
)
from specimen_digitization.research_harness.contracts import SpecialistRole, digest
from specimen_digitization.research_harness.source_readiness import (
    CAPTURE_POLICIES,
    COLLECTION_SOURCE_READINESS,
    SOURCE_READINESS,
)
from specimen_digitization.research_harness.sources import (
    COLLECTION_PACER,
    SOURCE_PACER,
    collections_registry,
    insects_registry,
    validate_destination,
)

GEOLEX = "https://ngmdb.usgs.gov/connect/apiv1/geolex/units/"


# --- An insect record is unchanged ---


def test_an_insect_records_sources_send_and_answer_exactly_as_on_main():
    """The committed trace was made on origin/main at d195250d (before the collection
    sources) by running csrc_insect_trace.py there; this branch must make the same
    requests and give the same answers, evidence included, for the same script, which
    also asks every collection source id as an insect record."""
    committed = json.loads((FIXTURES / "insect_trace_main.json").read_text(encoding="utf-8"))
    assert csrc_insect_trace.trace() == committed
    # The script asks every collection source, and none sends a request for an insect record.
    asked = {item["source"] for item in committed["answers"]}
    assert set(COLLECTION_SOURCES) <= asked
    for item in committed["answers"]:
        if item["source"] in csrc_insect_trace.COLLECTION_IDS:
            assert (item["status"], item["requests"], item["evidence"]) == ("policy_blocked", [], None)


def test_the_insect_registry_and_its_committed_pins_are_unchanged():
    # Digests read on origin/main at d195250d, before the collection sources.
    assert insects_registry().digest == "87dcc7337bdabaaa39ae0a0c25043c316c41616440702f3ebca5c4b26a502c24"  # pragma: allowlist secret
    registry = _committed_registry()
    assert registry.digest == "ca265502f27db87d47a8749abe514e76e44b2680119c7b79a66ae6fcb43045de"  # pragma: allowlist secret
    assert approved_registry().digest == registry.digest
    assert digest(_capture_policies(registry)) == "ade4d1e633d9d6b8d6d2ed6026fe7e814325a70725f3c2b67c75e7596441e3f7"  # pragma: allowlist secret
    # No collection source reaches the insect registry, its readiness rows or the pins.
    insect_ids = {policy.id for policy in insects_registry().policies}
    assert not insect_ids & set(SOURCE_IDS)
    assert not set(SOURCE_READINESS) & set(SOURCE_IDS)
    assert not set(CAPTURE_POLICIES) & set(SOURCE_IDS)


def test_a_record_built_as_the_production_step_builds_it_has_only_the_insect_sources(tmp_path):
    tools = ApprovedSources(
        blobs=LocalBlobs(tmp_path / "blobs"),
        client=httpx.AsyncClient(transport=httpx.MockTransport(lambda request: 1 / 0)),
    )
    assert tools.sources == SOURCES == ("gbif", "geolocate", "tgn", "wikidata", "nga")
    assert not set(tools.sources) & set(COLLECTION_SOURCES)
    assert tools._pacer is SOURCE_PACER and tools._collection_pacer is COLLECTION_PACER


# --- The registry and the table ---


def test_the_table_the_adapters_and_the_registry_name_the_same_sources():
    ids = [row.id for row in SOURCE_TABLE]
    assert tuple(ids) == SOURCE_IDS == COLLECTION_SOURCES
    assert set(ADAPTERS) == set(ids)
    assert [policy.id for policy in collections_registry().policies] == ids
    assert all(NAMES[source_id] == row.name for source_id, row in zip(ids, SOURCE_TABLE))
    assert LOCAL <= set(ids)
    assert not set(UNBUILT) & set(ids)
    assert len({row.authority_prefix for row in SOURCE_TABLE}) == len(ids)
    for row in SOURCE_TABLE:
        assert row.role in ("decides", "supports")
        assert row.confirms and row.query_form


def test_the_collection_registry_offers_nothing_to_the_six_specialists():
    for policy in collections_registry().policies:
        assert policy.roles == () and policy.fields == ()
        assert not policy.paid
        assert policy.purpose_policy == "collections-research-v1"
    # SourceRegistry.allowed matches by role and field: no role ever reaches these.
    assert all(
        not set(policy.roles) & set(SpecialistRole) for policy in collection_registry().policies
    )


def test_every_ready_collection_source_has_a_committed_row_and_mindat_never_is():
    registry = collection_registry()
    ready = {policy.id for policy in registry.policies if policy.ready}
    assert ready == set(COLLECTION_SOURCE_READINESS)
    mindat = registry.get("mindat")
    assert mindat.credentials_required and not mindat.ready
    assert "mindat" not in COLLECTION_SOURCE_READINESS
    # A readiness override cannot grant Mindat what its credentials take away.
    forced = collections_registry(
        qualification_overrides={"mindat": dict(COLLECTION_SOURCE_READINESS["worms"])}
    )
    assert not forced.get("mindat").ready


def test_qualification_cannot_add_a_source_or_widen_one():
    with pytest.raises(ValueError, match="new source"):
        collections_registry(qualification_overrides={"weblex": {"qualification_state": "searched"}})
    with pytest.raises(ValueError, match="expand"):
        collections_registry(qualification_overrides={"geolex": {"allowed_hosts": ("example.org",)}})


@pytest.mark.parametrize(
    ("source_id", "url", "allowed"),
    [
        ("geolex", GEOLEX + "?units_in=Onondaga&format=json", True),
        ("geolex", "http://ngmdb.usgs.gov/connect/apiv1/geolex/units/", False),
        ("geolex", "https://ngmdb.usgs.gov.example.org/connect/apiv1/geolex/units/", False),
        ("geolex", "https://ngmdb.usgs.gov/connect/apiv1/geolex/units/2232/", False),
        ("paleobiodb", "https://paleobiodb.org/data1.2/taxa/list.json?name=Coronura", True),
        ("paleobiodb", "https://paleobiodb.org/data1.2/taxa/single.json?name=Coronura", False),
        ("worms", "https://www.marinespecies.org/rest/AphiaRecordsByName/Anodontia%20alba", True),
        ("worms", "https://www.marinespecies.org/rest/AphiaRecordsByName/a%2Fb", False),
        ("fossiilid", "https://rwapi.geoloogia.info/api/v1/public/taxa/?name=Dalmanites", True),
        ("mindat", "https://api.mindat.org/v1/geomaterials/?name=Fluorite", True),
    ],
)
def test_each_collection_source_reaches_only_its_own_host_and_paths(source_id, url, allowed):
    policy = collections_registry().get(source_id)
    if allowed:
        validate_destination(policy, url)
    else:
        with pytest.raises(ValueError):
            validate_destination(policy, url)


def test_the_bundled_time_scale_has_no_host():
    policy = collections_registry().get("time_scale")
    assert policy.allowed_hosts == () and policy.source_type == "local_dataset"


# --- ApprovedSources' branch, with an adapter stood in ---


def stand_in(monkeypatch, source_id, adapter):
    monkeypatch.setitem(ADAPTERS, source_id, adapter)


def onondaga(status=200, body=b'{"count":0,"next":null,"previous":null,"results":[]}'):
    return {"url": GEOLEX + "?units_in=Onondaga&format=json", "status": status, "body": body.decode()}


def unit(record_id, *, fallback=False):
    return Candidate(
        name="Onondaga",
        record_id=record_id,
        url=f"https://ngmdb.usgs.gov/Geolex/Units/Onondaga_{record_id}.html",
        kind="lithostratigraphic unit",
        fallback=fallback,
    )


def asking(*candidates, status=LookupStatus.SUCCESS):
    async def adapter(query, fetch):
        await fetch(GEOLEX, {"units_in": query, "format": "json"})
        return Outcome(status, f"Geolex answered {query}", tuple(candidates))

    return adapter


@pytest.mark.asyncio
async def test_a_success_decided_by_one_record_names_it_and_stores_every_exchange(tmp_path, monkeypatch):
    stand_in(monkeypatch, "geolex", asking(unit("3109")))
    tools, server, blobs = approved(tmp_path, onondaga())
    answer = await tools.lookup("geolex", "Onondaga", field_key="formation")
    assert answer.status is LookupStatus.SUCCESS
    assert [item.authority_id for item in answer.candidates] == ["geolex:3109"]
    assert answer.candidates[0].detail.startswith("https://ngmdb.usgs.gov/Geolex/Units/Onondaga_3109.html")
    evidence = answer.evidence
    assert (evidence.kind, evidence.source, evidence.locator) == ("authority", "geolex", "geolex:3109")
    stored = blobs.get(evidence.raw_ref)
    assert hashlib.sha256(stored).hexdigest() == evidence.digest
    record = json.loads(stored)
    assert (record["source"], record["searched"], record["status"]) == ("geolex", "Onondaga", "success")
    [exchange] = record["exchanges"]
    assert exchange["http_status"] == 200
    assert hashlib.sha256(blobs.get(exchange["raw_ref"])).hexdigest() == exchange["sha256"]
    assert len(server.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "candidates",
    [(unit("3109"), unit("3110")), (unit("3109", fallback=True),), ()],
    ids=["two records", "only a fallback", "none"],
)
async def test_an_adapters_success_without_exactly_one_firm_record_is_never_a_success(
    tmp_path, monkeypatch, candidates
):
    stand_in(monkeypatch, "geolex", asking(*candidates))
    tools, _, _ = approved(tmp_path, onondaga())
    answer = await tools.lookup("geolex", "Onondaga", field_key="formation")
    assert answer.status is LookupStatus.AMBIGUOUS
    assert answer.evidence.locator is None
    assert "not a success" in answer.note


@pytest.mark.asyncio
async def test_a_fallback_says_so_and_settles_nothing(tmp_path, monkeypatch):
    stand_in(monkeypatch, "geolex", asking(unit("3109", fallback=True), status=LookupStatus.NO_MATCH))
    tools, _, _ = approved(tmp_path, onondaga())
    answer = await tools.lookup("geolex", "Onondaga", field_key="formation")
    assert answer.status is LookupStatus.NO_MATCH
    assert answer.evidence.locator is None
    assert "FALLBACK" in answer.candidates[0].detail


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "status"),
    [
        (401, LookupStatus.AUTHENTICATION),
        (403, LookupStatus.AUTHORIZATION),
        (302, LookupStatus.PROVIDER),
        (400, LookupStatus.PROVIDER),
    ],
)
async def test_a_refusal_or_a_redirect_ends_the_lookup_with_no_evidence(tmp_path, monkeypatch, code, status):
    reached = []

    async def adapter(query, fetch):
        await fetch(GEOLEX, {"units_in": query, "format": "json"})
        reached.append(query)
        return Outcome(LookupStatus.SUCCESS, "unreachable", (unit("3109"),))

    stand_in(monkeypatch, "geolex", adapter)
    reply = onondaga(code, b"{}")
    tools, server, _ = approved(tmp_path, reply)
    answer = await tools.lookup("geolex", "Onondaga", field_key="formation")
    assert (answer.status, answer.evidence, answer.candidates) == (status, None, ())
    assert answer.note == f"USGS Geolex refused the request with HTTP {code}"
    assert reached == []  # The adapter never read a refusal as an answer.
    assert len(server.requests) == 1  # A redirect is never followed, a refusal never retried.


@pytest.mark.asyncio
async def test_server_errors_are_retried_then_unavailable(tmp_path, monkeypatch):
    stand_in(monkeypatch, "geolex", asking(unit("3109")))
    tools, server, _ = approved(tmp_path, onondaga(503, b"busy"))
    answer = await tools.lookup("geolex", "Onondaga", field_key="formation")
    assert answer.status is LookupStatus.PROVIDER and answer.evidence is None
    assert answer.note == "USGS Geolex failed with HTTP 503 after 3 attempts"
    assert len(server.requests) == 3


@pytest.mark.asyncio
async def test_a_request_outside_the_allow_list_is_never_sent(tmp_path, monkeypatch):
    async def adapter(query, fetch):
        await fetch("https://ngmdb.usgs.gov/connect/apiv1/geolex/units/2232/", {})
        raise AssertionError("not reached")

    stand_in(monkeypatch, "geolex", adapter)
    tools, server, _ = approved(tmp_path)
    answer = await tools.lookup("geolex", "Onondaga", field_key="formation")
    assert answer.status is LookupStatus.POLICY and "nothing was sent" in answer.note
    assert server.requests == []


@pytest.mark.asyncio
async def test_an_unreadable_answer_is_malformed_and_kept(tmp_path, monkeypatch):
    async def adapter(query, fetch):
        await fetch(GEOLEX, {"units_in": query, "format": "json"})
        raise Unreadable("not Geolex's shape")

    stand_in(monkeypatch, "geolex", adapter)
    tools, _, blobs = approved(tmp_path, onondaga(200, b'{"unexpected": true}'))
    answer = await tools.lookup("geolex", "Onondaga", field_key="formation")
    assert answer.status is LookupStatus.MALFORMED
    assert answer.note == "USGS Geolex's answer could not be read"
    record = json.loads(blobs.get(answer.evidence.raw_ref))
    assert blobs.get(record["exchanges"][0]["raw_ref"]) == b'{"unexpected": true}'


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["", "   ", "x" * 501])
async def test_an_empty_or_overlong_query_is_refused_unsent(tmp_path, query):
    tools, server, _ = approved(tmp_path)
    answer = await tools.lookup("geolex", query, field_key="formation")
    assert answer.status is LookupStatus.POLICY and "nothing was sent" in answer.note
    assert server.requests == []


@pytest.mark.asyncio
async def test_mindat_is_never_asked_and_says_why(tmp_path):
    tools, server, _ = approved(tmp_path, recorded("mindat", "fluorite_without_key"))
    answer = await tools.lookup("mindat", "Fluorite", field_key="mineral")
    assert answer.status is LookupStatus.POLICY
    assert "API key" in answer.note and answer.note.endswith("nothing was sent")
    assert server.requests == []


@pytest.mark.asyncio
async def test_the_same_query_twice_is_one_request(tmp_path, monkeypatch):
    stand_in(monkeypatch, "geolex", asking(unit("3109")))
    tools, server, _ = approved(tmp_path, onondaga())
    first = await tools.lookup("geolex", "Onondaga", field_key="formation")
    second = await tools.lookup("geolex", " onondaga ", field_key="age")
    assert first.evidence == second.evidence
    assert len(server.requests) == 1


@pytest.mark.asyncio
async def test_collection_requests_are_spaced_a_second_apart_by_their_own_pacer(tmp_path, monkeypatch):
    stand_in(monkeypatch, "geolex", asking(unit("3109")))
    clock = Clock()
    times = []

    def reply(request):
        times.append(clock())
        return httpx.Response(200, content=b"{}")

    tools = ApprovedSources(
        blobs=LocalBlobs(tmp_path / "blobs"),
        client=httpx.AsyncClient(transport=httpx.MockTransport(reply)),
        sleep=clock.sleep,
        clock=clock,
        sources=(*SOURCES, *COLLECTION_SOURCES),
    )
    for name in ("Onondaga", "Jeffersonville", "Jefferson"):
        await tools.lookup("geolex", name, field_key="formation")
    assert times == [0.0, 1.0, 2.0]
    assert tools._collection_pacer is not tools._pacer


def test_unbuilt_weblex_says_why():
    assert "redirect" in UNBUILT["weblex"] and "session" in UNBUILT["weblex"]
    assert "weblex" not in collection_sources.SOURCES
