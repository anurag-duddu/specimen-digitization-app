"""Declared field sources are support for text, with a separately checked authority."""

import asyncio
import hashlib
import json
from dataclasses import replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from declared_profile_support import FIELDS, declared_profile
from test_declared_profile_experts import agreed, answer, run, task
from test_declared_profile_step import declared_rig, script_for
from test_experts import FakeTools, Script, call
from test_step import field_checks, research, resolved, settle

from specimen_digitization.application.collection_profiles import (
    FieldSpec,
    published_registry,
)
from specimen_digitization.application.domain import (
    Evidence,
    FieldValue,
    LookupStatus,
    ValueState,
)
from specimen_digitization.field_research import experts, prompts, step
from specimen_digitization.field_research.collection_sources import SOURCE_TABLE
from specimen_digitization.field_research.collection_sources.base import Candidate
from specimen_digitization.field_research.contracts import (
    FieldOutcome,
    SourceAnswer,
    SourceCandidate,
)
from specimen_digitization.field_research.sources import SOURCES

NAME = "Coronura diurus"
AUTHORITY = "pbdb:123"


def profile_with(sources=("paleobiodb", "fossiilid"), key="name"):
    fields = [{**f, **({"sources": sources} if f["key"] == key else {})} for f in FIELDS]
    return declared_profile(fields=fields, **({"gbif_scope": {"kingdom": "Animalia"}} if "gbif" in sources else {}))


def found_answer(blobs=None, *, source="paleobiodb", query=NAME, name=NAME, status=LookupStatus.SUCCESS,
                 detail=None, authority=AUTHORITY, count=1):
    raw = json.dumps({"source": source, "query": query}).encode()
    row = Evidence(id="ev-source", kind="authority", source=source, locator=authority,
                   excerpt=f"match\n{name} | {authority} | SPECIES | {detail or ''}",
                   raw_ref=blobs.put(raw) if blobs else None,
                   digest=hashlib.sha256(raw).hexdigest() if blobs else None)
    candidates = tuple(SourceCandidate(name, authority, "SPECIES", detail) for _ in range(count))
    return SourceAnswer(source, query, status, candidates, row)


def test_schema_refuses_unknown_unready_and_nontext_sources():
    for source, kind, key in (
        ("imaginary", "text", "name"), ("mindat", "text", "name"),
        ("paleobiodb", "shared", "country"), ("gbif", "identifier", "catalogue_number"),
    ):
        field = next(f for f in FIELDS if f["key"] == key)
        with pytest.raises(ValueError):
            FieldSpec.model_validate({**field, "kind": kind, "sources": [source]})


def test_gbif_requires_a_pinned_scope_and_insect_has_no_new_key():
    with pytest.raises(ValueError, match="scope"):
        declared_profile(fields=[{**f, **({"sources": ["gbif"]} if f["key"] == "name" else {})} for f in FIELDS])
    insect = published_registry().profiles[0]
    assert "gbif_scope" not in insect.model_dump(mode="json")


def test_published_sources_are_exactly_the_collections_choices():
    for profile in published_registry().profiles:
        if not profile.declares_fields:
            continue
        named = {f.key: f.sources for f in profile.fields if f.sources}
        if profile.id.startswith("zoology_"):
            assert named == {"name": ("gbif", "worms") if "invertebrates" in profile.id else ("gbif",)}
            assert profile.gbif_scope.kingdom == "Animalia" and profile.gbif_scope.class_name is None
        elif "economic" in profile.id:
            assert named == {} and profile.gbif_scope is None
        else:
            assert named == {"name": ("paleobiodb", "fossiilid"), "horizon": ("geolex", "time_scale")}
            assert profile.gbif_scope is None


def test_production_sources_keep_insects_exact_and_union_declared_fields(monkeypatch):
    from specimen_digitization.field_research import declared_sources, sources
    seen = []

    class Spy:
        def __init__(self, **kwargs):
            seen.append(kwargs)
        def close(self):
            pass

    monkeypatch.setattr(sources, "ApprovedSources", Spy)
    monkeypatch.setattr(declared_sources, "DeclaredSources", Spy)
    async def use(profile):
        async with step._production_tools(SimpleNamespace(fields={}), profile, "blobs") as _:
            pass
    asyncio.run(use(published_registry().profiles[0]))
    assert set(seen[0]) == {"blobs", "client", "place_text"}
    profile = next(p for p in published_registry().profiles if p.id == "geology_fossil_invertebrates_labels")
    asyncio.run(use(profile))
    assert seen[1]["sources"] == (*SOURCES, "paleobiodb", "fossiilid", "geolex", "time_scale")
    assert seen[1]["gbif_scope"] is None


def test_declared_source_not_named_by_field_is_refused_even_with_forged_task_tools():
    profile = profile_with()
    tools = FakeTools(sources=(*SOURCES, "paleobiodb", "worms"))
    expert = experts._Expert(replace(task(profile, "name"), tools=("worms", "paleobiodb")), agreed(NAME),
                             tools, None, profile=profile)
    refused = asyncio.run(expert.lookup("worms", NAME))
    assert refused["status"] == LookupStatus.POLICY and tools.calls == []


BAD = ("wrong_source", "supporting", "fallback", "fallback_as_sent", "ambiguous", "other_name", "ungrounded", "uncited",
       "two_candidates", "wrong_authority")


def bad_case(case, blobs=None):
    kwargs = {
        "wrong_source": {"source": "worms"}, "supporting": {"source": "fossiilid"},
        "fallback": {"detail": "FALLBACK genus only"}, "ambiguous": {"status": LookupStatus.AMBIGUOUS},
        # As a collection source sends it: the record's URL first, then the mark.
        "fallback_as_sent": {"detail": Candidate(NAME, "123", "https://paleobiodb.org/classic/basicTaxonInfo?taxon_no=123",
            fallback=True).source_candidate("pbdb").detail},
        "other_name": {"name": "Cus dus"}, "ungrounded": {"query": "Aus bus", "name": "Aus bus"},
        "uncited": {}, "two_candidates": {"count": 2}, "wrong_authority": {"authority": "pbdb:999"},
    }.get(case, {})
    found = found_answer(blobs, **kwargs)
    result = resolved(NAME, authority_id=AUTHORITY, cited=[] if case == "uncited" else [found.evidence.id], reading="1A")
    return found, result


@pytest.mark.parametrize("case", BAD)
def test_expert_independently_refuses_each_invalid_authority(case):
    profile = profile_with()
    found, result = bad_case(case)
    expert = experts._Expert(task(profile, "name"), agreed(NAME), FakeTools(), None, profile=profile)
    expert.calls.append(experts._Call(found.source_id, found.query, found.status, found))
    with pytest.raises(experts.Refused) as refusal:
        expert.validate(result)
    assert refusal.value.check == "text_authority_not_supported"


def test_expert_accepts_a_named_deciding_source_without_changing_text():
    found = found_answer()
    result = resolved(NAME, authority_id=AUTHORITY, cited=[found.evidence.id])
    script = Script(call("lookup", source="paleobiodb", query=NAME), result.model_dump())
    tools = FakeTools({("paleobiodb", NAME): found}, sources=("paleobiodb", "fossiilid"))
    outcome = run(script, profile_with(), "name", agreed(NAME), (("1A", NAME), ("1B", NAME)), tools=tools)
    assert outcome.failure is None and outcome.answer == result
    assert tools.calls == [("paleobiodb", NAME, "name")]


@pytest.mark.parametrize("case", BAD)
def test_step_refuses_a_scripted_experts_invalid_authority(tmp_path, case):
    rig = declared_rig(tmp_path, profile=profile_with(), name=NAME)
    found, result = bad_case(case, rig.blobs)

    class Replay:
        sources = (*SOURCES, "paleobiodb", "fossiilid", "worms")
        async def lookup(self, source_id, query, *, field_key):
            return found

    async def claim(task, readings, tools):
        received = await tools.lookup(found.source_id, found.query, field_key=task.key)
        return FieldOutcome(task.key, result, evidence=[received.evidence])
    scripted = script_for(rig, catalogue_number=resolved("PE 12345"))
    scripted.scripts["name"] = claim
    prepared, outcomes, calls = research(rig, scripted, tools=Replay())
    decisions = {}
    step.apply_outcomes(rig.specimen.run, None, prepared[1], outcomes, blobs=rig.blobs, calls=calls, decisions=decisions)
    value = rig.specimen.run.fields["name"]
    assert value.state == ValueState.UNRESOLVED and value.authority_id is None
    assert decisions["name"]["refusal"] == "text_authority_not_supported"


@pytest.mark.parametrize("key,source,literal", [("name", "paleobiodb", NAME), ("name", "gbif", NAME),
    ("name", "worms", NAME), ("horizon", "geolex", "Jeffersonville"), ("horizon", "time_scale", "Emsian")])
def test_deciding_authority_end_to_end_satisfies_both_existing_evidence_checks(tmp_path, key, source, literal):
    from test_step import build_rig
    profile = profile_with((source,), key).model_copy(update={"state": "active"})
    text = f"catalogue_number: PE 12345\n{key}: {literal}"
    rig = build_rig(tmp_path, text, candidates=[(k, r, v, f"{k}: {v}") for k, v in
        (("catalogue_number", "PE 12345"), (key, literal)) for r in ("1A", "1B")], profile=profile)
    found = found_answer(rig.blobs, source=source, query=literal, name=literal)
    class Replay:
        sources = (*SOURCES, source)
        async def lookup(self, source_id, query, *, field_key):
            return found
    async def claim(task, readings, tools):
        received = await tools.lookup(source, literal, field_key=task.key)
        return FieldOutcome(task.key, resolved(literal, authority_id=AUTHORITY, cited=[received.evidence.id]),
                            evidence=[received.evidence])
    scripted = script_for(rig, catalogue_number=resolved("PE 12345"))
    scripted.scripts[key] = claim
    settle(rig, scripted, tools=Replay())
    value = rig.specimen.run.fields[key]
    assert (value.state, value.literal, value.parsed, value.normalized, value.authority_id) == (
        ValueState.SUPPORTED, literal, literal, None, AUTHORITY)
    assert value.evidence_relations[found.evidence.id] == "decides"
    assert field_checks(rig.specimen.run, {key}) == []
    reasons = step.scientific_reasons(rig.specimen.run, {key: "resolved"}, mandatory={key}, qualified=set(), today=date(2026, 10, 8))
    assert not any(reason.startswith("unsupported_authority_id:") for reason in reasons)


@pytest.mark.parametrize("status", [LookupStatus.NO_MATCH, LookupStatus.AMBIGUOUS, LookupStatus.PROVIDER])
def test_no_match_ambiguity_and_outage_leave_agreed_text_resolved(tmp_path, status):
    profile = next(p for p in published_registry().profiles if p.id == "geology_fossil_invertebrates_labels")
    assert profile.field_spec("name").sources == ("paleobiodb", "fossiilid")
    rig = declared_rig(tmp_path, profile=profile, name=NAME)
    found = found_answer(rig.blobs, status=status, count=0)
    tools = FakeTools({("paleobiodb", NAME): found}, sources=("paleobiodb",))
    script = Script(call("lookup", source="paleobiodb", query=NAME), answer(NAME))
    outcome = run(script, profile, "name", agreed(NAME), (("1A", NAME), ("1B", NAME)), tools=tools)
    assert outcome.failure is None and outcome.answer.authority_id is None
    settle(rig, script_for(rig, catalogue_number=resolved("PE 12345"), name=outcome.answer))
    assert rig.specimen.run.fields["name"].state == ValueState.SUPPORTED


def test_source_does_not_replace_reader_agreement_at_either_boundary(tmp_path):
    from test_declared_profile_experts import readings
    profile = profile_with(("gbif",))
    found = found_answer(source="gbif")
    expert = experts._Expert(task(profile, "name", (("1A", NAME),)), readings(NAME), FakeTools(), None, profile=profile)
    expert.calls.append(experts._Call(found.source_id, found.query, found.status, found))
    with pytest.raises(experts.Refused):
        expert.validate(resolved(NAME, authority_id=AUTHORITY, cited=[found.evidence.id]))
    # The step is also driven without a supporting second reader or image decision.
    rig = declared_rig(tmp_path, profile=profile, name=NAME)
    prepared = step.build_tasks(rig.specimen.run)
    one = [replace(prepared[0][0], input_source="raw_reading", units=None)]
    field_task = next(t for t in prepared[1] if t.key == "name")
    field_task = replace(field_task, candidates=field_task.candidates[:1], current=FieldValue())
    found = found_answer(rig.blobs, source="gbif")
    decision = {}
    value = step._field_value(rig.specimen.run, field_task,
        FieldOutcome("name", resolved(NAME, authority_id=AUTHORITY, cited=[found.evidence.id])),
        readings=one, by_name={r.name: r for r in one}, evidence={found.evidence.id: found.evidence},
        asset_id=rig.specimen.asset.id, blobs=rig.blobs, sources=[found], places={}, decision=decision)
    assert value.state != ValueState.SUPPORTED


def test_briefs_pin_plain_text_and_describe_every_sources_rules():
    plain = prompts._text_brief(declared_profile().field_spec("name"))
    expected = (Path(__file__).parent / "declared_text_brief.txt").read_text().removesuffix("\n")
    assert plain == expected
    for source in SOURCE_TABLE:
        if source.not_ready:
            continue
        brief = prompts._text_brief(profile_with((source.id,)).field_spec("name"))
        assert source.confirms in brief and source.query_form in brief and source.role in brief
        assert all(word in brief for word in ("source_evidence_ids", "FALLBACK", "Leave value empty", "reader agreement"))
    gbif = prompts._text_brief(profile_with(("gbif",)).field_spec("name"))
    assert "Query with the whole scientific name exactly as a reading prints it" in gbif
    assert "insect" not in gbif.lower()


def test_cleared_synonym_is_cited_as_support_without_attaching_its_authority(tmp_path):
    rig = declared_rig(tmp_path, profile=profile_with(("gbif",)), name=NAME)
    found = found_answer(rig.blobs, source="gbif", name="Cus dus")
    class Replay:
        sources = ("gbif",)
        async def lookup(self, source_id, query, *, field_key):
            return found
    async def keep_label(task, readings, tools):
        received = await tools.lookup("gbif", NAME, field_key="name")
        return FieldOutcome("name", resolved(NAME, cited=[received.evidence.id]), evidence=[received.evidence])
    scripted = script_for(rig, catalogue_number=resolved("PE 12345"))
    scripted.scripts["name"] = keep_label
    settle(rig, scripted, tools=Replay())
    value = rig.specimen.run.fields["name"]
    assert value.state == ValueState.SUPPORTED and value.literal == NAME and value.authority_id is None
    assert value.evidence_relations[found.evidence.id] == "supports"
    expert = experts._Expert(task(profile_with(("gbif",)), "name"), agreed(NAME), FakeTools(), None,
                             profile=profile_with(("gbif",)))
    expert.calls.append(experts._Call(found.source_id, found.query, found.status, found))
    assert expert.validate(resolved(NAME, cited=[found.evidence.id])).authority_id is None


def test_an_unresolved_declared_expert_waits_on_outage_just_as_an_insect_expert():
    from test_declared_profile_experts import insects

    from specimen_digitization.field_research.contracts import FieldTask
    profile = profile_with(("gbif",))
    outage = SourceAnswer("gbif", NAME, LookupStatus.PROVIDER, (), None, "unreachable")
    for candidate_profile, key in ((profile, "name"), (insects(), "taxon")):
        tools = FakeTools({("gbif", NAME): outage}, sources=("gbif",))
        script = Script(call("lookup", source="gbif", query=NAME),
                        {"outcome": "sources_cannot_resolve", "explanation": "Source unavailable."})
        resolver = experts.make_resolver(model_factory=script.model, meter=__import__("test_experts").meter(),
                                         profile=candidate_profile)
        field_task = FieldTask(key, False, FieldValue(), (), ("gbif",))
        outcome = asyncio.run(resolver(field_task, agreed(NAME), {}, tools=tools))
        assert outcome.failure == "source_unavailable" and outcome.unreachable == ("gbif",)


@pytest.mark.parametrize("literal,query,accepted", [
    ("  ‘Early Devonian.’  ", "Early Devonian", True),
    ("Early Devonian, USA", "Early Devonian", False),
    ("Late Devonian", "Early Devonian", False),
])
def test_non_taxon_queries_require_the_entire_literal(literal, query, accepted):
    from specimen_digitization.field_research.declared_sources import deciding_answer
    profile = profile_with(("time_scale",), "horizon")
    found = found_answer(source="time_scale", query=query, name=query)
    result = resolved(literal, authority_id=AUTHORITY, cited=[found.evidence.id])
    expert = experts._Expert(task(profile, "horizon", (("1A", literal), ("1B", literal))), agreed(literal), FakeTools(), None, profile=profile)
    expert.calls.append(experts._Call(found.source_id, found.query, found.status, found))
    if accepted:
        assert expert.validate(result) == result
    else:
        with pytest.raises(experts.Refused) as refusal:
            expert.validate(result)
        assert refusal.value.check == "text_authority_not_supported"
    assert (deciding_answer(profile.field_spec("horizon"), result, [found]) is not None) == accepted


def test_every_published_expert_brief_keeps_its_collection_vocabulary():
    import re
    profiles = [profile for profile in published_registry().profiles if profile.declares_fields]
    assert sum(bool(spec.sources) for profile in profiles for spec in profile.fields) == 11
    for profile in profiles:
        for spec in profile.fields:
            brief = prompts.instructions(spec.key, profile)
            assert profile.collection_name in brief and profile.specimen_term in brief
            assert not re.search(r"\b(insect|insecta|slides?|identified_by_irn|fmnh_ins_number)\b", brief, re.IGNORECASE)
            assert all(source in brief for source in spec.sources)
