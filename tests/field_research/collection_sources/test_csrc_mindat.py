"""Mindat's documented answers and recorded refusal, replayed without a network."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import csrc_replay
import pytest

from specimen_digitization.application.domain import LookupStatus
from specimen_digitization.field_research import sources
from specimen_digitization.field_research.collection_sources import mindat
from specimen_digitization.field_research.collection_sources.base import (
    MAX_CANDIDATES,
    Unreadable,
)
from specimen_digitization.research_harness.contracts import digest
from specimen_digitization.research_harness.sources import (
    SourceRegistry,
    collections_registry,
)

EXPECTED_URL = (
    "https://api.mindat.org/v1/geomaterials/?name=Fluorite&fields="
    "id%2Cname%2Centrytype%2Centrytype_text%2Cima_status%2Cmindat_formula%2Cima_formula"
    "%2Csynid%2Cvarietyof&format=json"
)


def documented() -> dict:
    return csrc_replay.recorded("mindat", "fluorite_documented_shape")


def page() -> dict:
    return json.loads(documented()["body"])


def with_body(body: object) -> dict:
    return {**documented(), "body": json.dumps(body)}


def ready_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Allow only this test's registry to exercise the otherwise blocked source."""
    registry = collections_registry(
        qualification_overrides={
            "mindat": {
                "qualification_state": "searched",
                "qualification_receipt": "test-only:documented-shape",
                "schema_digest": digest(
                    (
                        "count",
                        "next",
                        "results[].id",
                        "results[].name",
                        "results[].entrytype",
                        "results[].entrytype_text",
                        "results[].ima_status",
                        "results[].mindat_formula",
                        "results[].ima_formula",
                        "results[].synid",
                        "results[].varietyof",
                    )
                ),
                "source_release": "test-only:openapi-2026-12-03",
            }
        }
    )
    assert not registry.get(
        "mindat"
    ).ready  # Qualification alone cannot allow credentials.
    registry = SourceRegistry(
        tuple(
            policy.model_copy(update={"credentials_required": False})
            if policy.id == "mindat"
            else policy
            for policy in registry.policies
        )
    )
    assert registry.get("mindat").ready
    monkeypatch.setattr(sources, "collection_registry", lambda: registry)


def test_constructed_fixture_declares_its_provenance() -> None:
    recording = documented()
    assert recording["recorded"] is None
    assert recording["constructed_from"] == (
        "Mindat OpenAPI schema https://api.mindat.org/v1/schema/ (MineralList), read 2026-12-03; "
        "not a live answer: Mindat answers no request without an API key"
    )
    assert recording["url"] == EXPECTED_URL
    assert recording["method"] == "GET" and recording["form"] is None


@pytest.mark.asyncio
async def test_documented_fluorite_success_and_exact_request() -> None:
    replay = csrc_replay.Replay(documented())
    answer = await mindat.lookup("Fluorite", replay)
    assert answer.status is LookupStatus.SUCCESS
    assert replay.urls == [EXPECTED_URL]
    assert len(answer.candidates) == 1
    candidate = answer.deciding()
    assert candidate is not None and not candidate.fallback
    assert (
        candidate.name,
        candidate.record_id,
        candidate.url,
        candidate.kind,
        candidate.detail,
    ) == (
        "Fluorite",
        "1576",
        "https://www.mindat.org/min-1576.html",
        "mineral",
        "CaF<sub>2</sub>; APPROVED",
    )
    assert candidate.accepted_id is None and candidate.accepted_name is None
    assert answer.note == "Mindat holds Fluorite (mindat:1576), mineral, for 'Fluorite'"


@pytest.mark.asyncio
@pytest.mark.parametrize("record_name", ["FLUORITE", "Flúorite", " Fluorite "])
async def test_matching_uses_fold(record_name: str) -> None:
    body = page()
    body["results"][0]["name"] = record_name
    replay = csrc_replay.Replay(with_body(body))
    answer = await mindat.lookup("Fluorite", replay)
    assert answer.status is LookupStatus.SUCCESS
    assert answer.candidates[0].name == record_name
    assert replay.urls == [EXPECTED_URL]


@pytest.mark.asyncio
@pytest.mark.parametrize("names", [[], ["Fluorite group"], ["Fluorites"], [None]])
async def test_no_match_never_selects_a_nearby_or_unnamed_record(
    names: list[str | None],
) -> None:
    body = page()
    body["results"] = [{**body["results"][0], "name": name} for name in names]
    body["count"] = len(names)
    replay = csrc_replay.Replay(with_body(body))
    answer = await mindat.lookup("Fluorite", replay)
    assert answer.status is LookupStatus.NO_MATCH
    assert answer.candidates == ()
    assert "Fluorite" in answer.note and "Mindat" in answer.note
    assert replay.urls == [EXPECTED_URL]


@pytest.mark.asyncio
async def test_two_exact_records_are_ambiguous() -> None:
    body = page()
    body["results"].append({**body["results"][0], "id": 1577})
    body["count"] = 2
    replay = csrc_replay.Replay(with_body(body))
    answer = await mindat.lookup("Fluorite", replay)
    assert answer.status is LookupStatus.AMBIGUOUS
    assert [candidate.record_id for candidate in answer.candidates] == ["1576", "1577"]
    assert replay.urls == [EXPECTED_URL]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "next_page,count",
    [("https://api.mindat.org/v1/geomaterials/?page=2", 1), (None, 2)],
)
@pytest.mark.parametrize("has_match", [True, False])
async def test_incomplete_page_never_decides_presence_or_absence(
    next_page: str | None,
    count: int,
    has_match: bool,
) -> None:
    body = page()
    body.update(next=next_page, count=count)
    if not has_match:
        body["results"][0]["name"] = "Quartz"
    replay = csrc_replay.Replay(with_body(body))
    answer = await mindat.lookup("Fluorite", replay)
    assert answer.status is LookupStatus.AMBIGUOUS
    assert len(answer.candidates) == int(has_match)
    assert "incomplete" in answer.note
    assert replay.urls == [EXPECTED_URL]  # Never follows a next-page URL.


@pytest.mark.asyncio
async def test_candidate_cap_does_not_turn_many_matches_into_success() -> None:
    body = page()
    body["results"] = [
        {**body["results"][0], "id": 1576 + i} for i in range(MAX_CANDIDATES + 1)
    ]
    body["count"] = len(body["results"])
    replay = csrc_replay.Replay(with_body(body))
    answer = await mindat.lookup("Fluorite", replay)
    assert answer.status is LookupStatus.AMBIGUOUS
    assert len(answer.candidates) == MAX_CANDIDATES
    assert replay.urls == [EXPECTED_URL]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query",
    [
        "Fluor*ite",
        "Fluor_ite",
        "Fluorite1",
        "Fluorite/Quartz",
        "",
        "---",
        "Fluorite\nQuartz",
    ],
)
async def test_policy_refuses_invalid_queries_before_fetch(query: str) -> None:
    replay = csrc_replay.Replay()
    answer = await mindat.lookup(query, replay)
    assert answer.status is LookupStatus.POLICY
    assert answer.note.endswith("; nothing was sent") and "Mindat" in answer.note
    assert answer.candidates == () and replay.urls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entrytype,kind",
    list(
        enumerate(
            (
                "mineral",
                "synonym",
                "variety",
                "mixture",
                "series",
                "grouplist",
                "polytype",
                "rock",
                "commodity",
            )
        )
    ),
)
async def test_entry_types_formula_fallback_and_relationships(
    entrytype: int, kind: str
) -> None:
    body = page()
    body["results"][0].update(
        entrytype=entrytype,
        entrytype_text="",
        mindat_formula="",
        ima_formula="CaF2",
        ima_status=["APPROVED", "GRANDFATHERED"],
        synid=123,
        varietyof=456,
    )
    replay = csrc_replay.Replay(with_body(body))
    answer = await mindat.lookup("Fluorite", replay)
    assert answer.status is LookupStatus.SUCCESS
    candidate = answer.candidates[0]
    assert candidate.kind == kind
    assert candidate.accepted_name is None
    detail = "CaF2; APPROVED, GRANDFATHERED"
    if entrytype == 1:
        detail += "; synonym of mindat:123"
        assert candidate.accepted_id == "123"
    else:
        assert candidate.accepted_id is None
    if entrytype == 2:
        detail += "; variety of mindat:456"
    assert candidate.detail == detail
    assert replay.urls == [EXPECTED_URL]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "patch",
    [
        {"id": True},
        {"id": "1576"},
        {"id": 0},
        {"name": 42},
        {"name": ""},
        {"entrytype": True},
        {"entrytype": 9},
        {"entrytype_text": None},
        {"mindat_formula": []},
        {"ima_formula": None},
        {"ima_status": "APPROVED"},
        {"ima_status": [1]},
        {"synid": True},
        {"varietyof": "456"},
    ],
)
async def test_malformed_record_fields_cannot_decide(patch: dict) -> None:
    body = page()
    body["results"][0].update(patch)
    replay = csrc_replay.Replay(with_body(body))
    with pytest.raises(Unreadable):
        await mindat.lookup("Fluorite", replay)
    assert replay.urls == [EXPECTED_URL]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        [],
        {},
        {"count": True, "next": None, "results": []},
        {"count": 0, "next": None, "results": {}},
        {"count": -1, "next": None, "results": []},
        {"count": 0, "results": []},
        {"count": 0, "next": 2, "results": []},
        {"count": 0, "next": None, "results": [{}]},
        {"count": 1, "next": None, "results": [None]},
    ],
)
async def test_malformed_page_is_unreadable(body: object) -> None:
    replay = csrc_replay.Replay(with_body(body))
    with pytest.raises(Unreadable):
        await mindat.lookup("Fluorite", replay)
    assert replay.urls == [EXPECTED_URL]


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["not JSON", '{"count":0,"count":1}', '{"count":NaN}'])
async def test_malformed_json_is_unreadable(raw: str) -> None:
    replay = csrc_replay.Replay({**documented(), "body": raw})
    with pytest.raises(Unreadable):
        await mindat.lookup("Fluorite", replay)
    assert replay.urls == [EXPECTED_URL]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [204, 404])
async def test_undocumented_answer_status_does_not_claim_absence(status: int) -> None:
    replay = csrc_replay.Replay({**documented(), "status": status, "body": ""})
    answer = await mindat.lookup("Fluorite", replay)
    assert answer.status is LookupStatus.MALFORMED and answer.candidates == ()
    assert replay.urls == [EXPECTED_URL]


@pytest.mark.asyncio
async def test_fetch_exception_propagates() -> None:
    failure = RuntimeError("lookup already ended")

    async def fetch(url: str, params: dict[str, str]) -> tuple[int, bytes]:
        raise failure

    with pytest.raises(RuntimeError) as caught:
        await mindat.lookup("Fluorite", fetch)
    assert caught.value is failure


@pytest.mark.asyncio
async def test_committed_policy_sends_no_request(tmp_path: Path) -> None:
    assert sources.collection_registry().get("mindat").credentials_required
    tools, server, _ = csrc_replay.approved(tmp_path, documented())
    async with tools.client:
        answer = await tools.lookup("mindat", "Fluorite", field_key="taxon")
    assert answer.status is LookupStatus.POLICY and answer.evidence is None
    assert "Mindat" in answer.note and "API key" in answer.note
    assert answer.note.endswith("; nothing was sent")
    assert server.requests == []


@pytest.mark.asyncio
async def test_ready_policy_success_stores_exact_response_and_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready_policy(monkeypatch)
    recording = documented()
    tools, server, blobs = csrc_replay.approved(tmp_path, recording)
    async with tools.client:
        answer = await tools.lookup("mindat", "Fluorite", field_key="taxon")
    assert answer.status is LookupStatus.SUCCESS
    assert [str(request.url) for request in server.requests] == [EXPECTED_URL]
    evidence = answer.evidence
    assert evidence is not None and evidence.locator == "mindat:1576"
    assert answer.candidates[0].authority_id == evidence.locator
    assert "https://www.mindat.org/min-1576.html" in evidence.excerpt
    stored = blobs.get(evidence.raw_ref)
    assert hashlib.sha256(stored).hexdigest() == evidence.digest
    record = json.loads(stored)
    assert (record["source"], record["query"], record["status"]) == (
        "mindat",
        "Fluorite",
        "success",
    )
    assert len(record["exchanges"]) == 1
    for exchange in record["exchanges"]:
        raw = blobs.get(exchange["raw_ref"])
        assert exchange["url"] == EXPECTED_URL and exchange["http_status"] == 200
        assert raw == recording["body"].encode()
        assert hashlib.sha256(raw).hexdigest() == exchange["sha256"]
    assert "authorization" not in server.requests[0].headers


@pytest.mark.asyncio
async def test_ready_policy_reports_recorded_access_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready_policy(monkeypatch)
    refusal = csrc_replay.recorded("mindat", "fluorite_without_key")
    assert refusal["url"] == "https://api.mindat.org/v1/geomaterials/?name=Fluorite"
    # The live probe omitted fields/format; replay its unchanged refusal at the
    # adapter's full request URL without implying that URL was recorded live.
    tools, server, _ = csrc_replay.approved(tmp_path, {**refusal, "url": EXPECTED_URL})
    async with tools.client:
        answer = await tools.lookup("mindat", "Fluorite", field_key="taxon")
    assert answer.status is LookupStatus.AUTHENTICATION
    assert answer.note == "Mindat refused the request with HTTP 401"
    assert answer.evidence is None and answer.candidates == ()
    assert [str(request.url) for request in server.requests] == [EXPECTED_URL]
    assert "authorization" not in server.requests[0].headers


@pytest.mark.asyncio
async def test_ready_policy_converts_unreadable_answer_to_malformed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready_policy(monkeypatch)
    tools, server, blobs = csrc_replay.approved(
        tmp_path, with_body({"detail": "unexpected"})
    )
    async with tools.client:
        answer = await tools.lookup("mindat", "Fluorite", field_key="taxon")
    assert answer.status is LookupStatus.MALFORMED
    assert answer.candidates == ()
    assert answer.evidence is not None and answer.evidence.locator is None
    record = json.loads(blobs.get(answer.evidence.raw_ref))
    assert record["status"] == LookupStatus.MALFORMED.value
    assert len(record["exchanges"]) == 1
    exchange = record["exchanges"][0]
    assert (
        hashlib.sha256(blobs.get(exchange["raw_ref"])).hexdigest() == exchange["sha256"]
    )
    assert [str(request.url) for request in server.requests] == [EXPECTED_URL]
