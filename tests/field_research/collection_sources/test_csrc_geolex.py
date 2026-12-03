"""Geolex's recorded answers decide exact unit names, usages and optional states."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from urllib.parse import urlencode

import pytest
from csrc_replay import Replay, approved, recorded

from specimen_digitization.application.domain import LookupStatus
from specimen_digitization.field_research.collection_sources import geolex
from specimen_digitization.field_research.collection_sources.base import MAX_CANDIDATES

SEARCH = "https://ngmdb.usgs.gov/connect/apiv1/geolex/units/"


def target(name: str) -> str:
    return SEARCH + "?" + urlencode({"units_in": name, "format": "json"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query,fixture,status,ids",
    [
        ("Jeffersonville", "jeffersonville", LookupStatus.AMBIGUOUS, ("2232", "2233")),
        ("Jeffersonville, Indiana", "jeffersonville", LookupStatus.SUCCESS, ("2232",)),
        ("Jeffersonville, IN", "jeffersonville", LookupStatus.SUCCESS, ("2232",)),
        ("Jeffersonville, inDiAna", "jeffersonville", LookupStatus.SUCCESS, ("2232",)),
        ("Jeffersonville, in", "jeffersonville", LookupStatus.SUCCESS, ("2232",)),
        ("Jeffersonville, GA", "jeffersonville", LookupStatus.SUCCESS, ("2233",)),
        (
            "Jeffersonville Limestone",
            "jeffersonville_limestone",
            LookupStatus.SUCCESS,
            ("2232",),
        ),
        ("Jeffersonville, Ohio", "jeffersonville", LookupStatus.NO_MATCH, ()),
        ("Onondaga", "onondaga", LookupStatus.SUCCESS, ("3109",)),
        ("Onondaga, NY", "onondaga", LookupStatus.SUCCESS, ("3109",)),
        ("Jefferson", "jefferson", LookupStatus.SUCCESS, ("8979",)),
        ("Zzyqxv", "not_found", LookupStatus.NO_MATCH, ()),
    ],
)
async def test_recorded_names_and_states(
    query: str, fixture: str, status: LookupStatus, ids: tuple[str, ...]
) -> None:
    replay = Replay(recorded("geolex", fixture))
    answer = await geolex.lookup(query, replay)
    assert answer.status == status
    assert tuple(item.record_id for item in answer.candidates) == ids
    assert replay.urls == [target(query.split(",")[0])]
    assert "USGS Geolex" in answer.note
    assert query.split(",")[0] in answer.note
    assert all(not item.fallback for item in answer.candidates)
    if status == LookupStatus.SUCCESS:
        assert answer.deciding() == answer.candidates[0]
    if status == LookupStatus.NO_MATCH:
        assert ("2 units" if fixture == "jeffersonville" else "0 units") in answer.note
        assert "none answers" in answer.note
        if fixture == "jeffersonville":
            assert "OH" in answer.note


@pytest.mark.asyncio
async def test_candidate_preserves_source_words() -> None:
    replay = Replay(recorded("geolex", "jeffersonville"))
    answer = await geolex.lookup("Jeffersonville", replay)
    first, second = answer.candidates
    assert first.name == second.name == "Jeffersonville"
    assert first.url == "https://ngmdb.usgs.gov/Geolex/Units/Jeffersonville_2232.html"
    assert second.url == "https://ngmdb.usgs.gov/Geolex/Units/Jeffersonville_2233.html"
    assert first.kind == second.kind == "lithostratigraphic unit"
    assert first.detail == (
        "late Early to early Middle Devonian (Emsian to Eifelian)*; "
        "Jeffersonville Limestone (IN, KY); Jeffersonville Limestone of Muscatatuck Group (IN)"
    )
    assert second.detail == (
        "Tertiary; Eocene, middle; Claibornian; "
        "Jeffersonville member (informal) of Huber Formation (GA); "
        "Informal.  The rank or lithologic term should not be capitalized."
    )
    assert replay.urls == [target("Jeffersonville")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query",
    [
        "Jeffersonville, Narnia",
        "Jeffersonville, IN, KY",
        "",
        "   ",
        ", IN",
        "Jeffersonville,",
        "Jeffersonville,,",
        "Jeffersonville, PR",
    ],
)
async def test_policy_sends_nothing(query: str) -> None:
    replay = Replay()
    answer = await geolex.lookup(query, replay)
    assert answer.status == LookupStatus.POLICY
    assert answer.note.endswith("; nothing was sent")
    assert answer.candidates == ()
    assert replay.urls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state", ["DC", "dc", "District of Columbia", "dIsTrIcT oF cOlUmBiA"]
)
async def test_dc_is_a_valid_state_filter(state: str) -> None:
    replay = Replay(recorded("geolex", "onondaga"))
    answer = await geolex.lookup(f"Onondaga, {state}", replay)
    assert answer.status == LookupStatus.NO_MATCH
    assert "DC" in answer.note
    assert answer.candidates == ()
    assert replay.urls == [target("Onondaga")]


def changed(data: object, fixture: str = "onondaga") -> dict:
    recording = recorded("geolex", fixture)
    recording["body"] = json.dumps(data)
    return recording


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "paging", [{"next": "https://ngmdb.usgs.gov/next"}, {"count": 2}]
)
@pytest.mark.parametrize("query", ["Onondaga", "Onondaga, IN"])
async def test_incomplete_never_decides_even_one_or_zero_matches(
    paging: dict, query: str
) -> None:
    data = json.loads(recorded("geolex", "onondaga")["body"])
    data.update(paging)
    replay = Replay(changed(data))
    answer = await geolex.lookup(query, replay)
    assert answer.status == LookupStatus.AMBIGUOUS
    assert "incomplete" in answer.note
    assert len(answer.candidates) == (0 if query.endswith("IN") else 1)
    assert replay.urls == [target("Onondaga")]


@pytest.mark.asyncio
async def test_folded_usage_matches_but_substrings_do_not() -> None:
    data = json.loads(recorded("geolex", "onondaga")["body"])
    data["results"][0]["usages"][0]["usage"] = "  ONÓNDAGA  "
    data["results"][0]["unit_name"] = "Onondaga Other"
    replay = Replay(changed(data))
    answer = await geolex.lookup("Onondaga", replay)
    assert answer.status == LookupStatus.SUCCESS
    assert answer.candidates[0].record_id == "3109"
    data["results"][0]["usages"][0]["usage"] = "Onondaga Other"
    replay = Replay(changed(data))
    answer = await geolex.lookup("Onondaga", replay)
    assert answer.status == LookupStatus.NO_MATCH
    assert answer.candidates == ()
    assert replay.urls == [target("Onondaga")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data",
    [
        [],
        {},
        {"count": True, "results": []},
        {"count": -1, "results": []},
        {"count": 1, "results": {}},
        {"count": 0, "results": [None]},
        {"count": 1, "results": [None]},
        {"count": 0, "results": [], "next": False},
    ],
)
async def test_malformed_search_shape(data: object) -> None:
    replay = Replay(changed(data))
    answer = await geolex.lookup("Onondaga", replay)
    assert answer.status == LookupStatus.MALFORMED
    assert answer.candidates == ()
    assert replay.urls == [target("Onondaga")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value",
    [
        ("id", True),
        ("id", "3109"),
        ("id", 0),
        ("unit_name", None),
        ("age_description", "Devonian"),
        ("age_description", [None]),
        ("usages", None),
        ("usages", [None]),
        ("usages", [{"usage": "Onondaga", "states": "NY"}]),
        ("usages", [{"usage": None, "states": []}]),
        ("usages", [{"usage": "Onondaga", "states": [None]}]),
        ("nomenclature_remarks", None),
        ("url", None),
        ("url", "http://ngmdb.usgs.gov/Geolex/Units/Onondaga_3109.html"),
        ("url", "https://example.org/Geolex/Units/Onondaga_3109.html"),
        ("url", "https://ngmdb.usgs.gov.evil.org/Geolex/Units/Onondaga_3109.html"),
        ("url", "https://ngmdb.usgs.gov/connect/apiv1/geolex/units/3109/"),
        ("url", "https://[bad/Geolex/"),
    ],
)
async def test_malformed_unit_is_not_silently_skipped(
    field: str, value: object
) -> None:
    data = json.loads(recorded("geolex", "jeffersonville")["body"])
    # Even the nonmatching Georgia row must be readable before Indiana can settle.
    data["results"][1][field] = value
    replay = Replay(changed(data, "jeffersonville"))
    answer = await geolex.lookup("Jeffersonville, IN", replay)
    assert answer.status == LookupStatus.MALFORMED
    assert answer.candidates == ()
    assert replay.urls == [target("Jeffersonville")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body", ["<html>not Geolex</html>", '{"count":0,"count":1}', "NaN"]
)
async def test_unreadable_json(body: str) -> None:
    recording = recorded("geolex", "onondaga")
    recording["body"] = body
    replay = Replay(recording)
    answer = await geolex.lookup("Onondaga", replay)
    assert answer.status == LookupStatus.MALFORMED
    assert replay.urls == [target("Onondaga")]


@pytest.mark.asyncio
async def test_candidates_are_bounded_without_turning_many_into_success() -> None:
    data = json.loads(recorded("geolex", "onondaga")["body"])
    unit = data["results"][0]
    data["results"] = [
        {**unit, "id": 3109 + offset} for offset in range(MAX_CANDIDATES + 1)
    ]
    data["count"] = len(data["results"])
    replay = Replay(changed(data))
    answer = await geolex.lookup("Onondaga", replay)
    assert answer.status == LookupStatus.AMBIGUOUS
    assert len(answer.candidates) == MAX_CANDIDATES
    assert replay.urls == [target("Onondaga")]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [204, 404])
async def test_an_empty_http_answer_is_unreadable_never_no_match(status: int) -> None:
    # Geolex answers an unknown name with 200 and count 0 (the not_found recording);
    # anything else is no answer, so it can never rule a unit out.
    recording = recorded("geolex", "not_found")
    recording.update(status=status, body="")
    replay = Replay(recording)
    answer = await geolex.lookup("Zzyqxv", replay)
    assert answer.status == LookupStatus.MALFORMED
    assert answer.candidates == ()
    assert replay.urls == [target("Zzyqxv")]


@pytest.mark.asyncio
async def test_fetch_failure_propagates_and_request_has_separate_params() -> None:
    failure = RuntimeError("lookup ended before an answer")

    async def fetch(url: str, params: dict[str, str]) -> tuple[int, bytes]:
        assert url == SEARCH
        assert params == {"units_in": "Jeffersonville Limestone", "format": "json"}
        raise failure

    with pytest.raises(RuntimeError) as caught:
        await geolex.lookup("Jeffersonville Limestone, IN", fetch)
    assert caught.value is failure


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query,fixture,status,locator",
    [
        ("Jeffersonville, IN", "jeffersonville", LookupStatus.SUCCESS, "geolex:2232"),
        ("Jeffersonville", "jeffersonville", LookupStatus.AMBIGUOUS, None),
        ("Jeffersonville, Ohio", "jeffersonville", LookupStatus.NO_MATCH, None),
        ("Zzyqxv", "not_found", LookupStatus.NO_MATCH, None),
    ],
)
async def test_approved_stores_every_exchange_and_deciding_record(
    tmp_path: Path, query: str, fixture: str, status: LookupStatus, locator: str | None
) -> None:
    recording = recorded("geolex", fixture)
    tools, server, blobs = approved(tmp_path, recording)
    async with tools.client:
        answer = await tools.lookup("geolex", query, field_key="formation")
    assert answer.status == status
    assert [str(item.url) for item in server.requests] == [target(query.split(",")[0])]
    evidence = answer.evidence
    assert evidence is not None
    assert evidence.locator == locator
    stored = blobs.get(evidence.raw_ref)
    assert hashlib.sha256(stored).hexdigest() == evidence.digest
    record = json.loads(stored)
    assert record["source"] == "geolex"
    assert record["query"] == query
    assert record["status"] == status.value
    assert len(record["exchanges"]) == len(server.requests) == 1
    for exchange in record["exchanges"]:
        raw = blobs.get(exchange["raw_ref"])
        assert raw == recording["body"].encode("utf-8")
        assert hashlib.sha256(raw).hexdigest() == exchange["sha256"]
        assert exchange["url"] == target(query.split(",")[0])
        assert exchange["http_status"] == 200
    if locator:
        assert answer.candidates[0].authority_id == locator
        assert "Jeffersonville" in evidence.excerpt


@pytest.mark.asyncio
async def test_approved_malformed_body(tmp_path: Path) -> None:
    recording = changed({"not": "a Geolex answer"})
    tools, server, _blobs = approved(tmp_path, recording)
    async with tools.client:
        answer = await tools.lookup("geolex", "Onondaga", field_key="formation")
    assert answer.status == LookupStatus.MALFORMED
    assert answer.candidates == ()
    assert [str(item.url) for item in server.requests] == [target("Onondaga")]


@pytest.mark.asyncio
async def test_approved_policy_sends_nothing(tmp_path: Path) -> None:
    tools, server, _blobs = approved(tmp_path)
    async with tools.client:
        answer = await tools.lookup(
            "geolex", "Jeffersonville, Narnia", field_key="formation"
        )
    assert answer.status == LookupStatus.POLICY
    assert answer.note.endswith("; nothing was sent")
    assert answer.evidence is None
    assert server.requests == []


@pytest.mark.asyncio
async def test_a_state_must_belong_to_the_usage_that_answers_the_name() -> None:
    """Onondaga (3109) is "Onondaga Formation" in VA and PA, and "Onondaga Limestone" in
    NY among others. "Onondaga Formation, NY" names a usage NY does not record: no unit
    answers it, though the unit itself is recorded in NY. Asked by the unit's own name,
    any of its usages' states will do."""
    replay = Replay(
        recorded("geolex", "onondaga"),
        recorded("geolex", "onondaga_formation"),
        recorded("geolex", "onondaga_limestone"),
    )
    formation_ny = await geolex.lookup("Onondaga Formation, NY", replay)
    assert formation_ny.status == LookupStatus.NO_MATCH
    formation_pa = await geolex.lookup("Onondaga Formation, PA", replay)
    assert [item.record_id for item in formation_pa.candidates] == ["3109"]
    assert formation_pa.status == LookupStatus.SUCCESS
    limestone_ny = await geolex.lookup("Onondaga Limestone, New York", replay)
    assert limestone_ny.status == LookupStatus.SUCCESS
    unit_ny = await geolex.lookup("Onondaga, NY", replay)
    assert unit_ny.status == LookupStatus.SUCCESS
