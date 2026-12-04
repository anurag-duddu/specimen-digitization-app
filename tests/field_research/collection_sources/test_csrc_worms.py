"""WoRMS recordings and explicit corruptions replay without network access."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from csrc_replay import Replay, approved, recorded
from specimen_digitization.application.domain import LookupStatus
from specimen_digitization.field_research.collection_sources import worms
from specimen_digitization.field_research.collection_sources.base import MAX_CANDIDATES, Unreadable

ALBA_URL = (
    "https://www.marinespecies.org/rest/AphiaRecordsByName/Anodontia%20alba"
    "?like=false&marine_only=false"
)


def alba_row() -> dict:
    return json.loads(recorded("worms", "anodontia_alba")["body"])[0]


def alba_answer(body: object) -> dict:
    """A synthetic answer at the recorded endpoint, never a new live recording."""
    return {**recorded("worms", "anodontia_alba"), "body": json.dumps(body)}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fixture", "query", "record_id", "accepted_name", "accepted_id"),
    [
        ("anodontia_alba", "Anodontia alba", "493932", None, None),
        ("lucina_edentula", "Lucina edentula", "216429", "Anodontia edentula", "605402"),
    ],
)
async def test_recorded_names_keep_their_own_identity(
    fixture: str, query: str, record_id: str, accepted_name: str | None, accepted_id: str | None,
) -> None:
    recording = recorded("worms", fixture)
    valid = recorded("worms", "aphia_605402")
    replay = Replay(recording, valid)
    outcome = await worms.lookup(query, replay)
    # The valid record is read only when the name found points to one.
    assert replay.urls == [recording["url"]] + ([valid["url"]] if accepted_id else [])
    assert outcome.status is LookupStatus.SUCCESS
    assert len(outcome.candidates) == 1
    candidate = outcome.deciding()
    assert candidate is not None and not candidate.fallback
    assert (candidate.name, candidate.record_id, candidate.kind) == (query, record_id, "Species")
    assert candidate.url == f"https://www.marinespecies.org/aphia.php?p=taxdetails&id={record_id}"
    assert (candidate.accepted_name, candidate.accepted_id) == (accepted_name, accepted_id)
    authority = "Link, 1807" if fixture == "anodontia_alba" else "(Linnaeus, 1758)"
    status = "accepted" if fixture == "anodontia_alba" else "unaccepted"
    valid_said = "; valid name's own status: nomen dubium" if accepted_id else ""
    assert candidate.detail == (
        f"{authority}; status: {status}; Animalia > Mollusca > Bivalvia > Lucinida > Lucinidae"
        + valid_said
    )
    assert f"worms:{record_id}" in outcome.note
    if accepted_name:
        assert "unaccepted" in outcome.note
        assert "Anodontia edentula (worms:605402)" in outcome.note
        # WoRMS's valid name is not an accepted one here: its own status is nomen dubium.
        assert "accepted name" not in outcome.note
        assert "its valid name Anodontia edentula (worms:605402)" in outcome.note
        assert "whose own status is nomen dubium" in outcome.note


def valid_answer(body: object, status: int = 200) -> dict:
    return {**recorded("worms", "aphia_605402"), "status": status, "body": json.dumps(body) if body is not None else ""}


@pytest.mark.asyncio
async def test_valid_record_absent_is_said_and_still_answers_the_name() -> None:
    replay = Replay(recorded("worms", "lucina_edentula"), valid_answer(None, 204))
    outcome = await worms.lookup("Lucina edentula", replay)
    assert outcome.status is LookupStatus.SUCCESS
    assert "of which WoRMS holds no record" in outcome.note
    assert outcome.candidates[0].detail.endswith("valid name's own status: no record")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        [],
        {"AphiaID": 605403, "status": "accepted"},
        {"AphiaID": 605402},
        {"AphiaID": 605402, "status": ""},
    ],
)
async def test_valid_record_that_is_not_the_one_asked_is_unreadable(body: object) -> None:
    replay = Replay(recorded("worms", "lucina_edentula"), valid_answer(body))
    with pytest.raises(Unreadable):
        await worms.lookup("Lucina edentula", replay)


@pytest.mark.asyncio
async def test_recorded_204_is_no_match_without_genus_fallback() -> None:
    recording = recorded("worms", "not_found")
    replay = Replay(recording)
    outcome = await worms.lookup("Zzyqxv alba", replay)
    assert outcome.status is LookupStatus.NO_MATCH
    assert outcome.candidates == ()
    assert replay.urls == [recording["url"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [[], [dict(alba_row(), scientificname="Anodontia")]])
async def test_empty_or_nonexact_records_never_decide_or_fall_back(body: object) -> None:
    replay = Replay(alba_answer(body))
    outcome = await worms.lookup("Anodontia alba", replay)
    assert outcome.status is LookupStatus.NO_MATCH
    assert outcome.candidates == ()
    assert replay.urls == [ALBA_URL]


@pytest.mark.asyncio
async def test_folded_name_matches_without_changing_record_spelling() -> None:
    row = dict(alba_row(), scientificname="ANODÓNTIA   ALBA")
    replay = Replay(alba_answer([row]))
    outcome = await worms.lookup("Anodontia alba", replay)
    assert outcome.status is LookupStatus.SUCCESS
    assert outcome.candidates[0].name == "ANODÓNTIA   ALBA"
    assert replay.urls == [ALBA_URL]


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [2, MAX_CANDIDATES + 1])
async def test_multiple_exact_records_are_ambiguous_before_candidate_cap(count: int) -> None:
    rows = [dict(alba_row(), AphiaID=493932 + index) for index in range(count)]
    replay = Replay(alba_answer(rows))
    outcome = await worms.lookup("Anodontia alba", replay)
    assert outcome.status is LookupStatus.AMBIGUOUS
    assert len(outcome.candidates) == min(count, MAX_CANDIDATES)
    assert {item.record_id for item in outcome.candidates} == {
        str(493932 + index) for index in range(min(count, MAX_CANDIDATES))
    }
    assert replay.urls == [ALBA_URL]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query",
    [
        "Anodontia/alba", "Anodontia alba (Link, 1807)", "Anodontia%2Falba",
        "Anodontia alba Link alba alba", "Anodontia1 alba", "Anodontia. alba",
        "Anodontia_alba", "Anodontia -alba", "Anodontia alba-", "",
    ],
)
async def test_invalid_name_is_policy_before_fetch(query: str) -> None:
    replay = Replay()
    outcome = await worms.lookup(query, replay)
    assert outcome.status is LookupStatus.POLICY
    assert outcome.note.endswith("; nothing was sent")
    assert replay.urls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["A. alba", "Anodontia alba-alba", "Anodontia alba var alba"])
async def test_allowed_name_forms_are_encoded_and_sent_once(query: str) -> None:
    from urllib.parse import quote

    url = worms.API + quote(query, safe="") + "?like=false&marine_only=false"
    replay = Replay({**recorded("worms", "not_found"), "url": url})
    outcome = await worms.lookup(query, replay)
    assert outcome.status is LookupStatus.NO_MATCH
    assert replay.urls == [url]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {}, None, "not a list", [None], [dict(alba_row(), AphiaID=True)],
        [dict(alba_row(), AphiaID="493932")], [dict(alba_row(), scientificname=42)],
        [dict(alba_row(), rank=[])], [dict(alba_row(), status=None)],
        [dict(alba_row(), authority=7)], [dict(alba_row(), family={})],
        [dict(alba_row(), valid_AphiaID=True)], [dict(alba_row(), valid_name=[])],
        [dict(alba_row(), status="unaccepted", valid_AphiaID=605402, valid_name=None)],
        [alba_row(), {"scientificname": "unrelated"}],
    ],
)
async def test_wrong_shapes_and_types_are_unreadable_even_beside_a_match(body: object) -> None:
    replay = Replay(alba_answer(body))
    with pytest.raises(Unreadable):
        await worms.lookup("Anodontia alba", replay)
    assert replay.urls == [ALBA_URL]


@pytest.mark.asyncio
async def test_optional_missing_classification_is_not_invented() -> None:
    row = alba_row()
    for key in ("authority", "kingdom", "phylum", "class", "order", "family"):
        row.pop(key)
    replay = Replay(alba_answer([row]))
    outcome = await worms.lookup("Anodontia alba", replay)
    assert outcome.status is LookupStatus.SUCCESS
    assert outcome.candidates[0].detail == "status: accepted"
    assert replay.urls == [ALBA_URL]


@pytest.mark.asyncio
async def test_fetch_failure_propagates() -> None:
    async def failed(url: str, params: dict[str, str]) -> tuple[int, bytes]:
        assert url == worms.API + "Anodontia%20alba"
        assert params == {"like": "false", "marine_only": "false"}
        raise RuntimeError("fetch owns the outage")

    with pytest.raises(RuntimeError, match="fetch owns the outage"):
        await worms.lookup("Anodontia alba", failed)


@pytest.mark.asyncio
async def test_approved_success_names_record_and_hashes_every_stored_exchange(tmp_path: Path) -> None:
    recording = recorded("worms", "anodontia_alba")
    tools, server, blobs = approved(tmp_path, recording)
    try:
        answer = await tools.lookup("worms", "Anodontia alba", field_key="taxon")
        assert answer.status is LookupStatus.SUCCESS
        assert len(server.requests) == 1
        request = server.requests[0]
        assert str(request.url) == ALBA_URL
        assert request.url.raw_path.split(b"?")[0] == b"/rest/AphiaRecordsByName/Anodontia%20alba"
        evidence = answer.evidence
        assert evidence is not None
        assert evidence.locator == "worms:493932"
        stored = blobs.get(evidence.raw_ref)
        assert hashlib.sha256(stored).hexdigest() == evidence.digest
        record = json.loads(stored)
        assert record["source"] == "worms"
        assert record["status"] == LookupStatus.SUCCESS.value
        assert len(record["exchanges"]) == 1
        for exchange in record["exchanges"]:
            assert exchange["url"] == ALBA_URL
            assert exchange["http_status"] == 200
            raw = blobs.get(exchange["raw_ref"])
            assert raw == recording["body"].encode("utf-8")
            assert hashlib.sha256(raw).hexdigest() == exchange["sha256"]
    finally:
        await tools.client.aclose()


@pytest.mark.asyncio
async def test_approved_204_keeps_exchange_without_storing_empty_body(tmp_path: Path) -> None:
    recording = recorded("worms", "not_found")
    tools, server, blobs = approved(tmp_path, recording)
    try:
        answer = await tools.lookup("worms", "Zzyqxv alba", field_key="taxon")
        assert answer.status is LookupStatus.NO_MATCH
        assert answer.candidates == ()
        assert [str(request.url) for request in server.requests] == [recording["url"]]
        evidence = answer.evidence
        assert evidence is not None
        stored = blobs.get(evidence.raw_ref)
        assert hashlib.sha256(stored).hexdigest() == evidence.digest
        assert json.loads(stored)["exchanges"] == [{
            "url": recording["url"], "http_status": 204, "raw_ref": None, "sha256": None,
        }]
    finally:
        await tools.client.aclose()


@pytest.mark.asyncio
async def test_approved_nonlist_body_is_malformed_with_evidence(tmp_path: Path) -> None:
    tools, server, blobs = approved(tmp_path, alba_answer({}))
    try:
        answer = await tools.lookup("worms", "Anodontia alba", field_key="taxon")
        assert answer.status is LookupStatus.MALFORMED
        assert answer.candidates == ()
        assert [str(request.url) for request in server.requests] == [ALBA_URL]
        assert answer.evidence is not None
        assert json.loads(blobs.get(answer.evidence.raw_ref))["status"] == LookupStatus.MALFORMED.value
    finally:
        await tools.client.aclose()
