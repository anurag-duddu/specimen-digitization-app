"""The recorded chart and GeoWhen list answer locally, with stored provenance."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections import Counter
from itertools import pairwise
from pathlib import Path

import csrc_replay
import pytest

from specimen_digitization.application.domain import LookupStatus
from specimen_digitization.field_research import sources
from specimen_digitization.field_research.collection_sources import time_scale
from specimen_digitization.field_research.collection_sources.base import (
    MAX_CANDIDATES,
    fold,
)
from specimen_digitization.research_harness.source_readiness import (
    COLLECTION_SOURCE_READINESS,
)
from specimen_digitization.research_harness.sources import collections_registry

DATA_PATH = Path(time_scale.__file__).with_name("time_scale.json")
DATA = json.loads(DATA_PATH.read_bytes())
GSA = [row for row in DATA["intervals"] if row["origin"] == "gsa-v6.0"]
GEOWHEN = [row for row in DATA["intervals"] if row["origin"] == "geowhen-2005"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query,record_id,rank,base,top,parent",
    [
        ("Emsian", "gsa-v6.0/emsian", "age", 407.6, 393.3, "Early Devonian"),
        ("  ÉMSIAN  ", "gsa-v6.0/emsian", "age", 407.6, 393.3, "Early Devonian"),
        ("Early Devonian", "gsa-v6.0/early-devonian", "epoch", 419.2, 393.3, "Devonian"),
        ("Lower Devonian", "gsa-v6.0/early-devonian", "epoch", 419.2, 393.3, "Devonian"),
        ("Upper Devonian", "gsa-v6.0/late-devonian", "epoch", 382.7, 358.9, "Devonian"),
        ("Devonian", "gsa-v6.0/devonian", "period", 419.2, 358.9, "Paleozoic"),
        ("Chesterian", "geowhen-2005/chesterian", "stage", 333, 318.1, None),
        ("Hallian", "geowhen-2005/hallian", "stage", .01143, -5.5012e-005, None),
    ],
)
async def test_named_intervals_and_gsa_precedence(query, record_id, rank, base, top, parent):
    replay = csrc_replay.Replay()
    outcome = await time_scale.lookup(query, replay)
    assert replay.urls == []
    assert outcome.status is LookupStatus.SUCCESS
    assert len(outcome.candidates) == 1
    candidate = outcome.candidates[0]
    assert outcome.deciding() == candidate and not candidate.fallback
    assert (candidate.record_id, candidate.kind) == (record_id, rank)
    row, = outcome.record["rows"]
    assert (row["base_ma"], row["top_ma"], row["parent"]) == (base, top, parent)
    origin = next(item for item in DATA["origins"] if item["id"] == row["origin"])
    assert candidate.url == origin["url"]
    assert candidate.detail.startswith(f"{base:g}-{top:g} Ma;")
    assert origin["title"] in candidate.detail
    if parent:
        assert f"in {parent}" in candidate.detail
    assert ("regional or obsolete names included" in candidate.detail) == (parent is None)
    assert ("series and epoch name the same interval" in candidate.detail) == (
        fold(query) != fold(candidate.name)
    )
    assert outcome.record["dataset"] == time_scale.DATASET_VERSION
    assert outcome.record["dataset_sha256"] == time_scale.DATASET_SHA256
    assert query in outcome.note and candidate.name in outcome.note


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["Zzyqxv", "Ems", "Emsian extra", "Lower Emsian", "Upper Lopingian"])
async def test_no_match_never_fuzzy_matches_or_aliases_other_ranks(query):
    replay = csrc_replay.Replay()
    outcome = await time_scale.lookup(query, replay)
    assert (outcome.status, outcome.candidates, outcome.record["rows"]) == (
        LookupStatus.NO_MATCH, (), [],
    )
    assert outcome.deciding() is None and replay.urls == []
    assert query in outcome.note


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["x" * 101, "", "   "])
async def test_policy_refuses_unsupported_input_without_fetch(query):
    replay = csrc_replay.Replay()
    outcome = await time_scale.lookup(query, replay)
    assert outcome.status is LookupStatus.POLICY
    assert outcome.note.endswith("; nothing was sent")
    assert outcome.candidates == () and replay.urls == []


@pytest.mark.asyncio
async def test_one_hundred_characters_is_allowed():
    replay = csrc_replay.Replay()
    outcome = await time_scale.lookup("x" * 100, replay)
    assert outcome.status is LookupStatus.NO_MATCH and replay.urls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("origin,name", [("geowhen-2005", "Chesterian"), ("gsa-v6.0", "Emsian")])
async def test_multiple_rows_are_ambiguous_even_when_candidates_are_bounded(monkeypatch, origin, name):
    # Neither recording has duplicates; inject them to exercise the future-data guard.
    row = next(row for row in DATA["intervals"] if row["origin"] == origin and row["name"] == name)
    duplicates = tuple(dict(row, id=f"{row['id']}-{i}") for i in range(MAX_CANDIDATES + 1))
    monkeypatch.setattr(time_scale, "_INTERVALS", duplicates)
    replay = csrc_replay.Replay()
    outcome = await time_scale.lookup(name, replay)
    assert outcome.status is LookupStatus.AMBIGUOUS
    assert len(outcome.candidates) == MAX_CANDIDATES
    assert len(outcome.record["rows"]) == MAX_CANDIDATES + 1
    assert outcome.deciding() is None and replay.urls == []


def test_committed_readiness_pins_the_bundled_table():
    """The committed row names the exact bytes bundled; a changed table must update it."""
    row = COLLECTION_SOURCE_READINESS["time_scale"]
    assert row["schema_digest"] == time_scale.DATASET_SHA256
    assert row["source_release"] == time_scale.DATASET_VERSION
    assert sources.collection_registry().get("time_scale").ready


@pytest.mark.asyncio
@pytest.mark.parametrize("query,status", [("Emsian", LookupStatus.SUCCESS), ("Zzyqxv", LookupStatus.NO_MATCH)])
async def test_approved_sources_stores_local_evidence(tmp_path, query, status):
    tools, server, blobs = csrc_replay.approved(tmp_path)
    try:
        answer = await tools.lookup("time_scale", query, field_key="age")
        assert answer.status is status
        assert server.requests == []
        evidence = answer.evidence
        assert evidence is not None
        assert evidence.locator == ("timescale:gsa-v6.0/emsian" if status is LookupStatus.SUCCESS else None)
        stored = blobs.get(evidence.raw_ref)
        assert hashlib.sha256(stored).hexdigest() == evidence.digest
        record = json.loads(stored)
        assert record["exchanges"] == []  # A local lookup has no HTTP bodies to store.
        assert (record["source"], record["query"], record["status"]) == ("time_scale", query, status.value)
        assert record["record"]["dataset"] == time_scale.DATASET_VERSION
        assert record["record"]["dataset_sha256"] == hashlib.sha256(DATA_PATH.read_bytes()).hexdigest()
        if status is LookupStatus.SUCCESS:
            row, = record["record"]["rows"]
            assert row == next(row for row in GSA if row["name"] == "Emsian")
            assert answer.candidates[0].authority_id == evidence.locator
        else:
            assert record["record"]["rows"] == [] and answer.candidates == ()
    finally:
        tools.close()
        await tools.client.aclose()


@pytest.mark.asyncio
async def test_a_table_that_differs_from_its_readiness_row_answers_nothing(tmp_path, monkeypatch):
    changed = {**COLLECTION_SOURCE_READINESS["time_scale"], "schema_digest": "0" * 64}
    monkeypatch.setattr(sources, "collection_registry", lambda: collections_registry(
        qualification_overrides={"time_scale": {**changed, "qualification_state": "unqualified"}},
    ))
    tools, server, _ = csrc_replay.approved(tmp_path)
    try:
        answer = await tools.lookup("time_scale", "Emsian", field_key="age")
        assert answer.status is LookupStatus.POLICY
        assert answer.note.endswith("; nothing was sent")
        assert answer.evidence is None and server.requests == []
    finally:
        tools.close()
        await tools.client.aclose()


def parse_geowhen(text: str) -> list[dict]:
    """Read every recorded line, including negative scientific-notation tops."""
    number = r"-?\d+(?:\.\d+)?(?:e[+-]?\d+)?"
    pattern = re.compile(rf"\s*(.+?)\s+\(({number}) - ({number})\)\s+{number}\s+Myr\s*")
    rows = []
    for line in text.splitlines():
        if not line.strip() or line.strip() == "748 Stages Displayed":
            continue
        match = pattern.fullmatch(line)
        assert match is not None, line
        name, top, base = match.groups()
        slug = re.sub(
            r"[^a-z0-9]+", "-",
            unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower(),
        ).strip("-")
        rows.append({
            "id": f"geowhen-2005/{slug}", "name": name, "rank": "stage", "parent": None,
            "base_ma": float(base), "top_ma": float(top), "origin": "geowhen-2005",
        })
    assert len(rows) == 748
    return rows


def test_geowhen_transcription_matches_all_original_lines():
    # Kept as a recording, its body a JSON string, so whitespace fixers cannot alter it.
    body = csrc_replay.recorded("time_scale", "geowhen_geolist")["body"].encode("utf-8")
    assert "sha256:" + hashlib.sha256(body).hexdigest() == DATA["origins"][1]["digest"]
    assert parse_geowhen(body.decode()) == GEOWHEN


def test_dataset_provenance_shape_and_complete_geowhen_fingerprint():
    assert DATA_PATH.read_text() == json.dumps(DATA, sort_keys=True, indent=1) + "\n"
    assert DATA["version"] == time_scale.DATASET_VERSION == "time-scale-2026-12-03"
    assert time_scale.DATASET_SHA256 == hashlib.sha256(DATA_PATH.read_bytes()).hexdigest()
    assert {origin["id"]: origin["digest"] for origin in DATA["origins"]} == {
        "gsa-v6.0": "sha256:8956694817733181b7eb16d89de2484fd37cdcecf937856663afaaca2d4cc482",
        "geowhen-2005": "sha256:8cd0a7b7e0be2cf02312104114352c0f99e8a4bec43b4c7361aabab40c102d9f",
    }
    assert all(origin["retrieved"] == "2026-12-03" for origin in DATA["origins"])
    assert len(GEOWHEN) == 748 and len(GSA) == 177
    assert len({row["id"] for row in DATA["intervals"]}) == len(DATA["intervals"])
    for row in DATA["intervals"]:
        assert re.fullmatch(r"(?:gsa-v6\.0|geowhen-2005)/[a-z0-9]+(?:-[a-z0-9]+)*", row["id"])
        assert isinstance(row["base_ma"], (int, float)) and isinstance(row["top_ma"], (int, float))
        assert row["base_ma"] > row["top_ma"]
    # Pin every GeoWhen value: a changed row changes this digest of the parsed rows.
    geowhen_digest = hashlib.sha256(json.dumps(GEOWHEN, sort_keys=True).encode()).hexdigest()
    assert geowhen_digest == "0c3647d8f138b5b33930c9deae92bd0f9b70f3c828a8287dc4b145ab6787d4ac"  # pragma: allowlist secret


def test_gsa_hierarchy_and_consecutive_ages_have_no_gaps_or_overlaps():
    by_name = {row["name"]: row for row in GSA}
    allowed = {
        "eon": {None}, "era": {"eon"}, "period": {"era"},
        "subperiod": {"period"}, "epoch": {"period", "subperiod"}, "age": {"epoch"},
    }
    by_period = {}
    for row in GSA:
        parent = by_name[row["parent"]] if row["parent"] else None
        # Precambrian periods have eras as parents, just as Phanerozoic periods do.
        assert (parent["rank"] if parent else None) in allowed[row["rank"]]
        if parent:
            assert parent["top_ma"] <= row["top_ma"] < row["base_ma"] <= parent["base_ma"]
        if row["rank"] == "age":
            period = parent
            while period["rank"] != "period":
                period = by_name[period["parent"]]
            by_period.setdefault(period["name"], []).append(row)
    assert len(by_period) == 12
    for ages in by_period.values():
        ages.sort(key=lambda row: row["top_ma"])
        for younger, older in pairwise(ages):
            assert older["top_ma"] == younger["base_ma"], (younger["name"], older["name"])
    # The footnote resolves the graphic's grouped Calabrian cell and rounded 0.012.
    assert (by_name["Calabrian"]["base_ma"], by_name["Calabrian"]["top_ma"]) == (1.8, .774)
    # GSA prints this age as "Late" under the Pleistocene; the row carries that context.
    late = by_name["Late Pleistocene"]
    assert (late["id"], late["parent"], late["base_ma"], late["top_ma"]) == (
        "gsa-v6.0/late-pleistocene", "Pleistocene", .129, .0117,
    )
    assert not any(row["name"].casefold() in {"early", "middle", "late", "lower", "upper"} for row in DATA["intervals"])
    assert (by_name["Holocene"]["base_ma"], by_name["Pleistocene"]["top_ma"]) == (.0117, .0117)
    assert {row["name"] for row in GSA if row["parent"] == "Holocene"} == {
        "Greenlandian", "Northgrippian", "Meghalayan",
    }
    assert "Tertiary" in by_name and "Pridoli" in by_name
    assert Counter(row["rank"] for row in GSA) == {
        "eon": 3, "era": 10, "period": 23, "subperiod": 2, "epoch": 38, "age": 101,
    }


# Each exception pins both pairs (GSA base/top, recorded Macrostrat base/top).
# GSA v6.0 is a fixed 2022 chart; the 2026 recording has different numerical
# estimates at these boundaries. No Macrostrat value is used in the dataset.
# The recording does not identify which ICS revision supplied those estimates.
MACROSTRAT_DIFFERENCES = {
    "Phanerozoic": ((541, 0), (538.8, 0)),
    "Paleozoic": ((541, 251.9), (538.8, 251.902)),
    "Cretaceous": ((145, 66), (143.1, 66)),
    "Jurassic": ((201.3, 145), (201.4, 143.1)),
    "Silurian": ((443.8, 419.2), (443.1, 419.62)),
    "Ordovician": ((485.4, 443.8), (486.85, 443.1)),
    "Cambrian": ((541, 485.4), (538.8, 486.85)),
    "Chattian": ((27.82, 23.03), (27.3, 23.04)),
    "Rupelian": ((33.9, 27.82), (33.9, 27.3)),
    "Santonian": ((86.3, 83.6), (85.7, 83.6)),
    "Coniacian": ((89.8, 86.3), (89.8, 85.7)),
    "Early Cretaceous": ((145, 100.5), (143.1, 100.5)),
    "Aptian": ((125, 113), (121.4, 113.2)),
    "Barremian": ((129.4, 125), (125.77, 121.4)),
    "Hauterivian": ((132.6, 129.4), (132.6, 125.77)),
    "Valanginian": ((139.8, 132.6), (137.05, 132.6)),
    "Berriasian": ((145, 139.8), (143.1, 137.05)),
    "Late Jurassic": ((163.5, 145), (161.5, 143.1)),
    "Tithonian": ((152.1, 145), (149.2, 143.1)),
    "Kimmeridgian": ((157.3, 152.1), (154.8, 149.2)),
    "Oxfordian": ((163.5, 157.3), (161.5, 154.8)),
    "Middle Jurassic": ((174.1, 163.5), (174.7, 161.5)),
    "Callovian": ((166.1, 163.5), (165.3, 161.5)),
    "Bathonian": ((168.3, 166.1), (168.2, 165.3)),
    "Bajocian": ((170.3, 168.3), (170.9, 168.2)),
    "Aalenian": ((174.1, 170.3), (174.7, 170.9)),
    "Early Jurassic": ((201.3, 174.1), (201.4, 174.7)),
    "Toarcian": ((182.7, 174.1), (184.2, 174.7)),
    "Pliensbachian": ((190.8, 182.7), (192.9, 184.2)),
    "Sinemurian": ((199.3, 190.8), (199.5, 192.9)),
    "Rhaetian": ((208.5, 201.3), (205.7, 201.4)),
    "Norian": ((227, 208.5), (227.3, 205.7)),
    "Ladinian": ((242, 237), (241.464, 237)),
    "Anisian": ((247.2, 242), (246.7, 241.464)),
    "Olenekian": ((251.2, 247.2), (249.9, 246.7)),
    "Induan": ((251.9, 251.2), (251.902, 249.9)),
    "Guadalupian": ((273.01, 259.51), (274.4, 259.51)),
    "Roadian": ((273.01, 266.9), (274.4, 266.9)),
    "Cisuralian": ((298.9, 273.01), (298.9, 274.4)),
    "Kungurian": ((283.5, 273.01), (283.3, 274.4)),
    "Serpukhovian": ((330.9, 323.2), (330.3, 323.4)),
    "Visean": ((346.7, 330.9), (346.7, 330.3)),
    "Emsian": ((407.6, 393.3), (410.62, 393.47)),
    "Pragian": ((410.8, 407.6), (413.02, 410.62)),
    "Lochkovian": ((419.2, 410.8), (419.62, 413.02)),
    "Ludlow": ((427.4, 423), (426.7, 422.7)),
    "Ludfordian": ((425.6, 423), (425, 422.7)),
    "Gorstian": ((427.4, 425.6), (426.7, 425)),
    "Wenlock": ((433.4, 427.4), (432.9, 426.7)),
    "Homerian": ((430.5, 427.4), (430.6, 426.7)),
    "Llandovery": ((443.8, 433.4), (443.1, 432.9)),
    "Rhuddanian": ((443.8, 440.8), (443.1, 440.5)),
    "Late Ordovician": ((458.4, 443.8), (458.2, 443.1)),
    "Hirnantian": ((445.2, 443.8), (445.2, 443.1)),
    "Middle Ordovician": ((470, 458.4), (471.3, 458.2)),
    "Darriwilian": ((467.3, 458.4), (469.4, 458.2)),
    "Dapingian": ((470, 467.3), (471.3, 469.4)),
    "Early Ordovician": ((485.4, 470), (486.85, 471.3)),
    "Floian": ((477.7, 470), (477.1, 471.3)),
    "Tremadocian": ((485.4, 477.7), (486.85, 477.1)),
    "Furongian": ((497, 485.4), (497, 486.85)),
    "Jiangshanian": ((494, 489.5), (494.2, 491)),
    "Miaolingian": ((509, 497), (506.5, 497)),
    "Wuliuan": ((509, 504.5), (506.5, 504.5)),
    "Terreneuvian": ((541, 521), (538.8, 521)),
    "Fortunian": ((541, 529), (538.8, 529)),
    "Proterozoic": ((2500, 541), (2500, 538.8)),
    "Archean": ((4000, 2500), (4031, 2500)),
    "Neoproterozoic": ((1000, 541), (1000, 538.8)),
    "Eoarchean": ((4000, 3600), (4031, 3600)),
    "Ediacaran": ((635, 541), (635, 538.8)),
}


def test_gsa_cross_check_against_recorded_macrostrat():
    macro = csrc_replay.recorded("time_scale", "macrostrat_international")
    assert macro["note"].startswith("Test-only cross-check")
    by_name = {fold(row["name"]): row for row in macro["intervals"]}
    checked, differences = [], set()
    for row in GSA:
        if row["rank"] not in {"age", "epoch", "period", "era", "eon"}:
            continue
        other = by_name.get(fold(row["name"]))
        if other is None:
            continue
        checked.append(row["name"])
        ages = (row["base_ma"], row["top_ma"])
        comparison = (other["b_age"], other["t_age"])
        if row["name"] in MACROSTRAT_DIFFERENCES:
            assert (ages, comparison) == MACROSTRAT_DIFFERENCES[row["name"]]
            assert any(abs(left - right) > .5 for left, right in zip(ages, comparison))
            differences.add(row["name"])
        else:
            assert all(abs(left - right) <= .5 for left, right in zip(ages, comparison)), row["name"]
    assert len(checked) == 163
    assert differences == set(MACROSTRAT_DIFFERENCES)


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["Late", "Early", "Middle", "Upper", "Lower"])
async def test_a_bare_qualifier_decides_no_interval(query):
    """A label's "Late" alone names no period; it must not settle as the Late Pleistocene."""
    replay = csrc_replay.Replay()
    outcome = await time_scale.lookup(query, replay)
    assert outcome.status is LookupStatus.NO_MATCH and outcome.candidates == ()
    assert replay.urls == []
