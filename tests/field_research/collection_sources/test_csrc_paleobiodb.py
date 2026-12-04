"""PBDB's recorded names and explicit genus fallbacks, entirely offline."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from urllib.parse import urlencode

import csrc_replay
import pytest

from specimen_digitization.application.domain import LookupStatus
from specimen_digitization.field_research.collection_sources import paleobiodb
from specimen_digitization.field_research.collection_sources.base import (
    MAX_CANDIDATES,
    Candidate,
)

API = "https://paleobiodb.org/data1.2/taxa/list.json"


def target(name: str) -> str:
    return API + "?" + urlencode({"name": name, "show": "attr,class"})


def recording(label: str) -> dict:
    return csrc_replay.recorded("paleobiodb", label)


def changed(label: str, query: str, body: object) -> dict:
    """Derive a counterexample from a recording without changing its fixture."""
    return {**recording(label), "url": target(query), "body": json.dumps(body)}


def row(label: str = "protaspis") -> dict:
    return json.loads(recording(label)["body"])["records"][0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("label", "name", "record_id", "detail"),
    [
        ("protaspis", "Protaspis", "txn:34197",
         "Bryant 1933; Chordata > Pteraspidomorpha > Pteraspidiformes > Protaspidae; extinct"),
        ("coronura", "Coronura", "txn:21502",
         "Hall and Clarke 1888; Arthropoda > Trilobita > Phacopida > Dalmanitidae; extinct"),
    ],
)
async def test_held_genus_is_one_success(label: str, name: str, record_id: str, detail: str) -> None:
    replay = csrc_replay.Replay(recording(label))
    outcome = await paleobiodb.lookup(name, replay)
    assert outcome.status is LookupStatus.SUCCESS
    assert outcome.candidates == (Candidate(
        name=name, record_id=record_id,
        url="https://paleobiodb.org/classic/basicTaxonInfo?taxon_no=" + record_id[4:],
        kind="genus", detail=detail,
    ),)
    assert name in outcome.note and record_id in outcome.note
    assert replay.urls == [target(name)]


@pytest.mark.asyncio
async def test_recombined_name_keeps_its_own_record_and_accepted_name() -> None:
    replay = csrc_replay.Replay(recording("phacops_rana"))
    outcome = await paleobiodb.lookup("Phacops rana", replay)
    assert outcome.status is LookupStatus.SUCCESS
    assert outcome.candidates == (Candidate(
        name="Phacops rana", record_id="txn:190457",
        url="https://paleobiodb.org/classic/basicTaxonInfo?taxon_no=190457",
        kind="species", accepted_name="Eldredgeops rana", accepted_id="txn:190457",
        detail="recombined as Eldredgeops rana; (Green 1832); "
               "Arthropoda > Trilobita > Phacopida > Phacopidae; extinct",
    ),)
    assert replay.urls == [target("Phacops rana")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("species", "genus", "record_id"),
    [("Coronura diurus", "Coronura", "txn:21502"),
     ("Dalmanites selenurus", "Dalmanites", "txn:21523")],
)
async def test_missing_species_has_only_an_explicit_genus_fallback(
    species: str, genus: str, record_id: str,
) -> None:
    replay = csrc_replay.Replay(recording(species.lower().replace(" ", "_")), recording(genus.lower()))
    outcome = await paleobiodb.lookup(species, replay)
    assert outcome.status is LookupStatus.NO_MATCH
    assert len(outcome.candidates) == 1
    item = outcome.candidates[0]
    assert (item.name, item.record_id, item.fallback) == (genus, record_id, True)
    assert outcome.deciding() is None
    assert f"no record of the species asked, {species}" in outcome.note
    assert f"{genus} ({record_id})" in outcome.note
    assert "genus does not confirm the species" in outcome.note
    assert replay.urls == [target(species), target(genus)]


@pytest.mark.asyncio
async def test_missing_genus_gets_one_request_and_no_fallback() -> None:
    empty = json.loads(recording("coronura_diurus")["body"])
    replay = csrc_replay.Replay(changed("coronura_diurus", "Zzyqxv", empty))
    outcome = await paleobiodb.lookup("Zzyqxv", replay)
    assert outcome.status is LookupStatus.NO_MATCH
    assert outcome.candidates == ()
    assert replay.urls == [target("Zzyqxv")]


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["Zzyqxv absent", "Zzyqxv absent minor"])
async def test_missing_species_and_genus_get_exactly_two_requests(query: str) -> None:
    empty = json.loads(recording("coronura_diurus")["body"])
    replay = csrc_replay.Replay(
        changed("coronura_diurus", query, empty), changed("coronura_diurus", "Zzyqxv", empty),
    )
    outcome = await paleobiodb.lookup(query, replay)
    assert outcome.status is LookupStatus.NO_MATCH
    assert outcome.candidates == ()
    assert replay.urls == [target(query), target("Zzyqxv")]


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["protaspis", "Prótaspis", "Protaspis  "])
async def test_folded_name_matches_and_query_is_sent_as_written(query: str) -> None:
    replay = csrc_replay.Replay(changed("protaspis", query, {"records": [row()]}))
    outcome = await paleobiodb.lookup(query, replay)
    assert outcome.status is LookupStatus.SUCCESS
    assert outcome.candidates[0].name == "Protaspis"
    assert replay.urls == [target(query)]


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["P.", "Proto-aspis", "P. rana minor"])
async def test_abbreviations_hyphens_and_three_words_are_allowed(query: str) -> None:
    name_row = {**row(), "nam": query}
    replay = csrc_replay.Replay(changed("protaspis", query, {"records": [name_row]}))
    outcome = await paleobiodb.lookup(query, replay)
    assert outcome.status is LookupStatus.SUCCESS
    assert replay.urls == [target(query)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query", ["Coronura (Hall) 1888", "Protaspis2", "Coronura,", "Proto.aspis",
              "Coronura..", "a b c d", "", "   ", "Protaspis_", "-"]
)
async def test_invalid_scientific_name_is_policy_without_a_request(query: str) -> None:
    replay = csrc_replay.Replay()
    outcome = await paleobiodb.lookup(query, replay)
    assert outcome.status is LookupStatus.POLICY
    assert outcome.note.endswith("; nothing was sent")
    assert "Paleobiology Database" in outcome.note
    assert outcome.candidates == ()
    assert replay.urls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["Protaspis", "Eldredgeops rana"])
async def test_other_names_and_accepted_aliases_do_not_answer_the_name(query: str) -> None:
    records = [row("coronura") if query == "Protaspis" else row("phacops_rana")]
    replay = csrc_replay.Replay(
        changed("protaspis", query, {"records": records}),
        changed("coronura_diurus", "Eldredgeops", {"records": []}),
    )
    outcome = await paleobiodb.lookup(query, replay)
    assert outcome.status is LookupStatus.NO_MATCH
    assert outcome.candidates == ()
    expected = [target(query)] + ([target("Eldredgeops")] if " " in query else [])
    assert replay.urls == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [2, MAX_CANDIDATES + 1])
async def test_homonyms_are_ambiguous_before_candidate_truncation(count: int) -> None:
    rows = [{**row(), "oid": f"txn:{34197 + index}"} for index in range(count)]
    replay = csrc_replay.Replay(changed("protaspis", "Protaspis", {"records": rows}))
    outcome = await paleobiodb.lookup("Protaspis", replay)
    assert outcome.status is LookupStatus.AMBIGUOUS
    assert len(outcome.candidates) == min(count, MAX_CANDIDATES)
    assert all(not item.fallback for item in outcome.candidates)
    assert f"{count} records" in outcome.note
    assert replay.urls == [target("Protaspis")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body", [None, [], {}, {"records": {}}, {"records": [None]},
             {"records": [{**row(), "oid": "bad"}]},
             {"records": [{**row(), "nam": 1}]},
             {"records": [{**row(), "rnk": True}]},
             {"records": [{**row(), "rnk": "5"}]},
             *({"records": [{**row(), key: 1}]}
               for key in ("att", "tdf", "acc", "acn", "phl", "cll", "odl", "fml", "ext")),
             {"records": [{**row(), "ext": "unknown"}]},
             {"records": [{**row(), "acc": "bad"}]},
             {"records": [{key: value for key, value in row("phacops_rana").items() if key != "acc"}]},
             {"records": [row(), {"oid": "txn:9", "nam": "Other"}]}],
)
async def test_wrong_json_shape_or_record_types_are_malformed(body: object) -> None:
    replay = csrc_replay.Replay(changed("protaspis", "Protaspis", body))
    outcome = await paleobiodb.lookup("Protaspis", replay)
    assert outcome.status is LookupStatus.MALFORMED
    assert outcome.candidates == ()
    assert replay.urls == [target("Protaspis")]


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["<html>unavailable</html>", '{"records":[],"records":[]}',
                                      '{"records":[],"unused":NaN}'])
async def test_unreadable_json_is_malformed(body: str) -> None:
    replay = csrc_replay.Replay({**recording("protaspis"), "body": body})
    outcome = await paleobiodb.lookup("Protaspis", replay)
    assert outcome.status is LookupStatus.MALFORMED
    assert outcome.candidates == ()
    assert replay.urls == [target("Protaspis")]


@pytest.mark.asyncio
async def test_unreadable_fallback_is_malformed_instead_of_a_false_no_match() -> None:
    replay = csrc_replay.Replay(
        recording("coronura_diurus"), changed("coronura", "Coronura", {"records": "broken"}),
    )
    outcome = await paleobiodb.lookup("Coronura diurus", replay)
    assert outcome.status is LookupStatus.MALFORMED
    assert outcome.candidates == ()
    assert replay.urls == [target("Coronura diurus"), target("Coronura")]


@pytest.mark.asyncio
@pytest.mark.parametrize(("rank", "kind"), [(2, "subspecies"), (26, "informal"), (99, "rank code 99")])
async def test_rank_codes_and_optional_details_do_not_invent_data(rank: int, kind: str) -> None:
    minimal = {"oid": "txn:34197", "nam": "Protaspis", "rnk": rank}
    replay = csrc_replay.Replay(changed("protaspis", "Protaspis", {"records": [minimal]}))
    outcome = await paleobiodb.lookup("Protaspis", replay)
    assert outcome.status is LookupStatus.SUCCESS
    assert outcome.candidates[0].kind == kind
    assert outcome.candidates[0].detail is None
    assert outcome.candidates[0].accepted_name is None
    assert replay.urls == [target("Protaspis")]


@pytest.mark.asyncio
async def test_extant_flag_is_not_inverted() -> None:
    replay = csrc_replay.Replay(changed("protaspis", "Protaspis", {"records": [{**row(), "ext": "1"}]}))
    outcome = await paleobiodb.lookup("Protaspis", replay)
    assert outcome.status is LookupStatus.SUCCESS
    assert outcome.candidates[0].detail.endswith("; extant")
    assert replay.urls == [target("Protaspis")]


@pytest.mark.asyncio
@pytest.mark.parametrize("on_fallback", [False, True])
async def test_fetch_failure_propagates_without_becoming_an_answer(on_fallback: bool) -> None:
    replay = csrc_replay.Replay(recording("coronura_diurus"))
    failure = RuntimeError("the harness ended this lookup")
    asked: list[str] = []

    async def fetch(url: str, params: dict[str, str]) -> tuple[int, bytes]:
        asked.append(params["name"])
        if on_fallback and len(asked) == 1:
            return await replay(url, params)
        raise failure

    with pytest.raises(RuntimeError) as caught:
        await paleobiodb.lookup("Coronura diurus", fetch)
    assert caught.value is failure
    assert asked == (["Coronura diurus", "Coronura"] if on_fallback else ["Coronura diurus"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "labels", "status", "locator"),
    [("Protaspis", ("protaspis",), LookupStatus.SUCCESS, "pbdb:txn:34197"),
     ("Coronura diurus", ("coronura_diurus", "coronura"), LookupStatus.NO_MATCH, None)],
)
async def test_approved_sources_keeps_every_exchange_and_only_success_decides(
    tmp_path: Path, query: str, labels: tuple[str, ...], status: LookupStatus, locator: str | None,
) -> None:
    recordings = [recording(label) for label in labels]
    tools, server, blobs = csrc_replay.approved(tmp_path, *recordings)
    try:
        answer = await tools.lookup("paleobiodb", query, field_key="taxon")
        assert answer.status is status
        evidence = answer.evidence
        assert evidence is not None
        assert evidence.locator == locator
        stored = blobs.get(evidence.raw_ref)
        assert hashlib.sha256(stored).hexdigest() == evidence.digest
        record = json.loads(stored)
        assert (record["source"], record["query"], record["status"]) == (
            "paleobiodb", query, status.value,
        )
        expected = [target(query)] + ([target("Coronura")] if len(labels) == 2 else [])
        assert [str(request.url) for request in server.requests] == expected
        assert [item["url"] for item in record["exchanges"]] == expected
        assert len(record["exchanges"]) == len(recordings)
        for exchange, original in zip(record["exchanges"], recordings, strict=True):
            raw = blobs.get(exchange["raw_ref"])
            assert exchange["http_status"] == 200
            assert raw == original["body"].encode("utf-8")
            assert hashlib.sha256(raw).hexdigest() == exchange["sha256"]
        if status is LookupStatus.NO_MATCH:
            assert answer.candidates[0].authority_id == "pbdb:txn:21502"
            assert "FALLBACK" in answer.candidates[0].detail
        else:
            assert answer.candidates[0].authority_id == "pbdb:txn:34197"
    finally:
        tools.close()
        await tools.client.aclose()


@pytest.mark.asyncio
async def test_approved_sources_reports_malformed_200(tmp_path: Path) -> None:
    tools, server, _ = csrc_replay.approved(tmp_path, changed("protaspis", "Protaspis", {"records": {}}))
    try:
        answer = await tools.lookup("paleobiodb", "Protaspis", field_key="taxon")
        assert answer.status is LookupStatus.MALFORMED
        assert answer.candidates == ()
        assert answer.evidence.locator is None
        assert [str(request.url) for request in server.requests] == [target("Protaspis")]
    finally:
        tools.close()
        await tools.client.aclose()
