"""SARV's recorded answers and conservative decisions, entirely offline."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlencode

import csrc_replay
import pytest

from specimen_digitization.application.domain import LookupStatus
from specimen_digitization.field_research.collection_sources import fossiilid
from specimen_digitization.field_research.collection_sources.base import MAX_CANDIDATES, Candidate

API = "https://rwapi.geoloogia.info/api/v1/public/taxa/"


def target(name: str) -> str:
    return API + "?" + urlencode({"name": name, "format": "json"})


def page(**changes: object) -> str:
    data = json.loads(csrc_replay.recorded("fossiilid", "dalmanites")["body"])
    data.update(changes)
    return json.dumps(data)


def row(**changes: object) -> dict:
    data = json.loads(csrc_replay.recorded("fossiilid", "dalmanites")["body"])["results"][0]
    data.update(changes)
    return data


def exchange(name: str, *, body: str | None = None, status: int = 200) -> dict:
    """Vary a recording in memory, keeping synthetic cases out of the fixtures."""
    data = csrc_replay.recorded("fossiilid", "not_found")
    data.update(url=target(name), status=status)
    if body is not None:
        data["body"] = body
    return data


@pytest.mark.asyncio
async def test_dalmanites_success_uses_sarv_id_and_does_not_invent_a_rank() -> None:
    replay = csrc_replay.Replay(csrc_replay.recorded("fossiilid", "dalmanites"))

    async def fetch(url: str, params: Mapping[str, str]) -> tuple[int, bytes]:
        assert url == API and "?" not in url
        assert isinstance(params, dict) and params == {"name": "Dalmanites", "format": "json"}
        return await replay(url, params)

    outcome = await fossiilid.lookup("Dalmanites", fetch)
    assert outcome.status is LookupStatus.SUCCESS
    assert outcome.candidates == (
        Candidate(
            name="Dalmanites", record_id="11322", url="https://fossiilid.info/11322",
            kind=None, detail="Barrande, 1852; SARV rank id 14; fossil; PBDB txn:21523",
        ),
    )
    assert outcome.deciding() == outcome.candidates[0]
    assert outcome.note == (
        "fossiilid.info holds Dalmanites (fossiilid:11322), "
        "Barrande, 1852; SARV rank id 14; fossil; PBDB txn:21523"
    )
    assert replay.urls == [target("Dalmanites")]


@pytest.mark.asyncio
async def test_dalmanites_selenurus_is_no_match_with_explicit_genus_fallback() -> None:
    replay = csrc_replay.Replay(
        csrc_replay.recorded("fossiilid", "dalmanites_selenurus"),
        csrc_replay.recorded("fossiilid", "dalmanites"),
    )
    outcome = await fossiilid.lookup("Dalmanites selenurus", replay)
    assert outcome.status is LookupStatus.NO_MATCH
    assert len(outcome.candidates) == 1
    candidate = outcome.candidates[0]
    assert (candidate.name, candidate.record_id, candidate.fallback) == ("Dalmanites", "11322", True)
    assert outcome.deciding() is None
    assert outcome.note == (
        "fossiilid.info holds no record of Dalmanites selenurus, but holds its genus "
        "Dalmanites (fossiilid:11322), which does not confirm Dalmanites selenurus"
    )
    assert replay.urls == [target("Dalmanites selenurus"), target("Dalmanites")]


@pytest.mark.asyncio
async def test_coronura_diurus_and_genus_are_both_absent() -> None:
    replay = csrc_replay.Replay(
        exchange("Coronura diurus"), csrc_replay.recorded("fossiilid", "coronura")
    )
    outcome = await fossiilid.lookup("Coronura diurus", replay)
    assert outcome.status is LookupStatus.NO_MATCH
    assert outcome.candidates == ()
    assert outcome.note == "fossiilid.info holds no record of Coronura diurus or its genus Coronura"
    assert replay.urls == [target("Coronura diurus"), target("Coronura")]


@pytest.mark.asyncio
async def test_zzyqxv_no_match_has_no_genus_request() -> None:
    replay = csrc_replay.Replay(csrc_replay.recorded("fossiilid", "not_found"))
    outcome = await fossiilid.lookup("Zzyqxv", replay)
    assert outcome.status is LookupStatus.NO_MATCH
    assert outcome.candidates == ()
    assert outcome.note == "fossiilid.info holds no record of Zzyqxv"
    assert replay.urls == [target("Zzyqxv")]


@pytest.mark.asyncio
@pytest.mark.parametrize("query", [
    "", " ", "Coronura (Hall) 1888", "Dalmanites,", "Dalmanites2", "Dalm. selenurus",
    "Dalmanites selenurus one two", "https://fossiilid.info/11322", "-", "_Dalmanites",
])
async def test_policy_refuses_unsupported_queries_before_fetch(query: str) -> None:
    replay = csrc_replay.Replay()
    outcome = await fossiilid.lookup(query, replay)
    assert outcome.status is LookupStatus.POLICY
    assert outcome.note.endswith("; nothing was sent")
    assert "fossiilid.info" in outcome.note
    assert outcome.candidates == ()
    assert replay.urls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["dalmanites", "Dálmanites", "DALMANITES"])
async def test_fold_matches_but_request_preserves_spelling(query: str) -> None:
    replay = csrc_replay.Replay(exchange(query, body=page()))
    outcome = await fossiilid.lookup(query, replay)
    assert outcome.status is LookupStatus.SUCCESS
    assert outcome.candidates[0].name == "Dalmanites"
    assert replay.urls == [target(query)]


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["D. selenurus", "Dalmanites selenurus balticus", "Dalmanites-like"])
async def test_allowed_name_forms_are_sent_without_fuzzy_matching(query: str) -> None:
    words = query.split()
    recordings = [exchange(query, body=page())]
    if len(words) > 1:
        recordings.append(exchange(words[0]))
    replay = csrc_replay.Replay(*recordings)
    outcome = await fossiilid.lookup(query, replay)
    assert outcome.status is LookupStatus.NO_MATCH
    assert outcome.candidates == ()
    assert replay.urls == [target(query)] + ([target(words[0])] if len(words) > 1 else [])


@pytest.mark.asyncio
async def test_fallback_also_requires_exact_folded_genus_name() -> None:
    replay = csrc_replay.Replay(exchange("Coronura diurus"), exchange("Coronura", body=page()))
    outcome = await fossiilid.lookup("Coronura diurus", replay)
    assert outcome.status is LookupStatus.NO_MATCH
    assert outcome.candidates == ()
    assert replay.urls == [target("Coronura diurus"), target("Coronura")]


@pytest.mark.asyncio
async def test_three_word_name_keeps_only_a_genus_fallback() -> None:
    query = "Dalmanites selenurus balticus"
    replay = csrc_replay.Replay(exchange(query), csrc_replay.recorded("fossiilid", "dalmanites"))
    outcome = await fossiilid.lookup(query, replay)
    assert outcome.status is LookupStatus.NO_MATCH
    assert [(item.record_id, item.fallback) for item in outcome.candidates] == [("11322", True)]
    assert replay.urls == [target(query), target("Dalmanites")]


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [2, MAX_CANDIDATES + 1])
async def test_homonyms_are_ambiguous_and_candidates_are_bounded(count: int) -> None:
    rows = [row(id=11322 + index) for index in range(count)]
    replay = csrc_replay.Replay(exchange("Dalmanites", body=page(count=len(rows), results=rows)))
    outcome = await fossiilid.lookup("Dalmanites", replay)
    assert outcome.status is LookupStatus.AMBIGUOUS
    assert len(outcome.candidates) == min(count, MAX_CANDIDATES)
    assert outcome.deciding() is None
    assert f"{count} records of Dalmanites" in outcome.note
    assert replay.urls == [target("Dalmanites")]


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"next": "https://rwapi.geoloogia.info/api/v1/public/taxa/?page=2"},
    {"count": 2},
    {"count": 1, "results": []},
])
async def test_incomplete_page_never_succeeds_or_follows_next(changes: dict) -> None:
    replay = csrc_replay.Replay(exchange("Dalmanites", body=page(**changes)))
    outcome = await fossiilid.lookup("Dalmanites", replay)
    assert outcome.status is LookupStatus.AMBIGUOUS
    assert "incomplete" in outcome.note
    assert replay.urls == [target("Dalmanites")]


@pytest.mark.asyncio
async def test_incomplete_species_page_does_not_try_genus() -> None:
    query = "Dalmanites selenurus"
    replay = csrc_replay.Replay(exchange(query, body=page(count=1, results=[])))
    outcome = await fossiilid.lookup(query, replay)
    assert outcome.status is LookupStatus.AMBIGUOUS
    assert outcome.candidates == ()
    assert replay.urls == [target(query)]


@pytest.mark.asyncio
async def test_incomplete_genus_page_remains_ambiguous_with_only_fallbacks() -> None:
    query = "Dalmanites selenurus"
    replay = csrc_replay.Replay(exchange(query), exchange("Dalmanites", body=page(count=2)))
    outcome = await fossiilid.lookup(query, replay)
    assert outcome.status is LookupStatus.AMBIGUOUS
    assert [(item.record_id, item.fallback) for item in outcome.candidates] == [("11322", True)]
    assert outcome.deciding() is None
    assert replay.urls == [target(query), target("Dalmanites")]


@pytest.mark.asyncio
async def test_invalid_taxon_keeps_source_wording_without_an_invented_accepted_name() -> None:
    replay = csrc_replay.Replay(exchange(
        "Dalmanites", body=page(results=[row(is_valid=False, is_fossil=False, pbdb_id=None)])
    ))
    outcome = await fossiilid.lookup("Dalmanites", replay)
    assert outcome.status is LookupStatus.SUCCESS
    candidate = outcome.candidates[0]
    assert candidate.kind is None
    assert candidate.detail == "Barrande, 1852; SARV rank id 14; not valid in SARV"
    assert candidate.accepted_name is None and candidate.accepted_id is None
    assert replay.urls == [target("Dalmanites")]


@pytest.mark.asyncio
async def test_absent_optional_details_do_not_become_claims() -> None:
    replay = csrc_replay.Replay(exchange(
        "Dalmanites", body=page(results=[row(
            author_year=None, rank=None, is_fossil=False, pbdb_id=None,
        )])
    ))
    outcome = await fossiilid.lookup("Dalmanites", replay)
    assert outcome.status is LookupStatus.SUCCESS
    assert outcome.candidates[0].detail is None
    assert outcome.candidates[0].kind is None
    assert outcome.note == "fossiilid.info holds Dalmanites (fossiilid:11322)"
    assert replay.urls == [target("Dalmanites")]


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    "<html>not JSON</html>", "", "null", "[]", "{}",
    '{"count":0,"count":1,"next":null,"results":[]}',
    '{"count":NaN,"next":null,"results":[]}',
    '{"count":1,"results":[]}',
    page(count=True), page(count="1"), page(count=-1), page(count=0),
    page(next=False), page(next=""), page(results={}), page(results=[None]),
    page(results=[{}]), page(results=[row(id=True)]), page(results=[row(id="11322")]),
    page(results=[row(name=123)]), page(results=[row(name=" ")]),
    page(results=[row(author_year=[])]), page(results=[row(rank="14")]),
    page(results=[row(rank=True)]), page(results=[row(is_valid="false")]),
    page(results=[row(is_fossil=1)]), page(results=[row(pbdb_id=21523)]),
    page(results=[row(pbdb_id="wrong")]),
    page(count=2, results=[row(), {"id": 2}]),
])
async def test_malformed_answers_never_become_no_match_or_success(body: str) -> None:
    replay = csrc_replay.Replay(exchange("Dalmanites", body=body))
    outcome = await fossiilid.lookup("Dalmanites", replay)
    assert outcome.status is LookupStatus.MALFORMED
    assert outcome.candidates == ()
    assert replay.urls == [target("Dalmanites")]


@pytest.mark.asyncio
async def test_malformed_genus_answer_does_not_hide_behind_species_absence() -> None:
    query = "Dalmanites selenurus"
    replay = csrc_replay.Replay(exchange(query), exchange("Dalmanites", body="{}"))
    outcome = await fossiilid.lookup(query, replay)
    assert outcome.status is LookupStatus.MALFORMED
    assert outcome.candidates == ()
    assert replay.urls == [target(query), target("Dalmanites")]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [204, 404])
async def test_an_empty_http_answer_is_unreadable_never_no_match(status: int) -> None:
    # SARV answers an unknown name with 200 and no results; anything else is no answer
    # (a 404 never reaches an adapter through the harness: base.ANSWER_CODES).
    replay = csrc_replay.Replay(exchange("Zzyqxv", body="", status=status))
    outcome = await fossiilid.lookup("Zzyqxv", replay)
    assert outcome.status is LookupStatus.MALFORMED
    assert outcome.candidates == ()
    assert replay.urls == [target("Zzyqxv")]


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_at", [1, 2])
async def test_fetch_failure_propagates_on_either_request(fail_at: int) -> None:
    query = "Dalmanites selenurus"
    replay = csrc_replay.Replay(exchange(query))
    sent: list[str] = []
    failure = ValueError("the wrapper ended this lookup")

    async def fetch(url: str, params: Mapping[str, str]) -> tuple[int, bytes]:
        sent.append(url + "?" + urlencode(dict(params)))
        if len(sent) == fail_at:
            raise failure
        return await replay(url, params)

    with pytest.raises(ValueError) as raised:
        await fossiilid.lookup(query, fetch)
    assert raised.value is failure
    assert sent == [target(query), target("Dalmanites")][:fail_at]


@pytest.mark.asyncio
@pytest.mark.parametrize("case, expected", [
    ("success", LookupStatus.SUCCESS),
    ("fallback", LookupStatus.NO_MATCH),
    ("paged", LookupStatus.AMBIGUOUS),
    ("malformed", LookupStatus.MALFORMED),
])
async def test_approved_sources_preserves_record_and_exchange_bytes(
    tmp_path: Path, case: str, expected: LookupStatus,
) -> None:
    query = "Dalmanites"
    recordings = [csrc_replay.recorded("fossiilid", "dalmanites")]
    if case == "fallback":
        query = "Dalmanites selenurus"
        recordings.insert(0, csrc_replay.recorded("fossiilid", "dalmanites_selenurus"))
    elif case == "paged":
        recordings = [exchange(query, body=page(count=2))]
    elif case == "malformed":
        recordings = [exchange(query, body="{}")]
    tools, server, blobs = csrc_replay.approved(tmp_path, *recordings)
    try:
        answer = await tools.lookup("fossiilid", query, field_key="taxon")
        assert answer.status is expected
        evidence = answer.evidence
        assert evidence is not None
        assert evidence.locator == ("fossiilid:11322" if case == "success" else None)
        record_bytes = blobs.get(evidence.raw_ref)
        assert hashlib.sha256(record_bytes).hexdigest() == evidence.digest
        record = json.loads(record_bytes)
        assert record["source"] == "fossiilid" and record["query"] == query
        assert record["status"] == expected.value
        assert len(record["exchanges"]) == len(recordings)
        expected_urls = [target(query)] + ([target("Dalmanites")] if case == "fallback" else [])
        assert [str(request.url) for request in server.requests] == expected_urls
        for item, recording, url in zip(record["exchanges"], recordings, expected_urls, strict=True):
            assert item["url"] == url and item["http_status"] == recording["status"]
            raw = blobs.get(item["raw_ref"])
            assert raw == recording["body"].encode("utf-8")
            assert hashlib.sha256(raw).hexdigest() == item["sha256"]
        if case == "success":
            assert answer.candidates[0].authority_id == "fossiilid:11322"
            assert "https://fossiilid.info/11322" in answer.candidates[0].detail
        elif case == "fallback":
            assert len(answer.candidates) == 1
            assert "FALLBACK" in answer.candidates[0].detail
            assert "does not confirm" in answer.note
    finally:
        tools.close()
        await tools.client.aclose()
