"""Declared prompts and model requests follow the run's pinned field schema."""

import json
import re
from types import SimpleNamespace

import pytest
from declared_profile_support import FIELDS, declared_profile
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from test_first_pass import ASSET, REGION, reading
from test_organiser import scripted_gateway, user_text

from specimen_digitization import prompts
from specimen_digitization.application import (
    first_pass,
    model_runtime,
    production,
    reading_units,
)
from specimen_digitization.application.collection_profiles import (
    INSECT_ONLY_FIELD_KEYS,
    PUBLISHED_PROFILES,
    CollectionProfile,
)
from specimen_digitization.application.domain import FieldValue, Profile, Run
from specimen_digitization.application.field_resolution import Reading
from specimen_digitization.application.harness import extract_with_agent
from specimen_digitization.application.storage import LocalBlobs
from specimen_digitization.application.workflow import OperationalBlock
from specimen_digitization.ontology import render_instructions, render_profile


def pinned_run(profile):
    return Run(
        profile=Profile(
            id=profile.id, schema_version=profile.schema_version,
            mandatory_fields=profile.mandatory_fields,
        ),
        profile_snapshot=profile.model_dump(mode="json"),
        first_pass_path="units",
    )


def insects():
    return next(CollectionProfile.model_validate(p) for p in json.loads(PUBLISHED_PROFILES.read_text())["profiles"]
                if p["id"] == "zoology_insects_slides")


@pytest.mark.parametrize("name", list(prompts.PromptName))
def test_declared_pins_are_complete_narrowed_deterministic_and_code_owned(name, monkeypatch):
    profile = declared_profile()
    run = pinned_run(profile)
    # No environment label or managed template participates in declared resolution.
    monkeypatch.setenv("LOGFIRE_PROMPT_LABEL", "arbitrary-label")
    monkeypatch.setattr(prompts, "PROMPT_VARIABLES", {})
    pin = production.pinned_prompt(run, name)
    assert pin == production.pinned_prompt(run, name)
    assert pin["served_label"] is None and pin["version"] is None
    assert "profile" in pin["resolution_reason"]
    text = pin["text"]
    for value in (profile.collection_name, profile.specimen_term, profile.id, profile.schema_version):
        assert value in text
    # The reader transcribes: like the insect reader's, its prompt carries the reading rules and no field
    # list. The organiser's and the first pass's carry the profile's own fields.
    listed = name is not prompts.PromptName.LITERAL_TRANSCRIPTION
    assert (render_profile(profile.fields).strip() in text) == listed
    assert all((f"- {field.key} (" in text) == listed for field in profile.fields)
    model = {prompts.PromptName.LITERAL_TRANSCRIPTION: "reader",
             prompts.PromptName.STRUCTURED_EXTRACTION: "organiser",
             prompts.PromptName.FIRST_PASS_UNITS: "first_pass"}[name]
    rules = render_instructions(model, keys=[f.key for f in profile.fields]).strip()
    if rules:
        assert text.endswith(rules)
    monkeypatch.setenv("LOGFIRE_PROMPT_LABEL", "changed-label")
    assert pin == production.pinned_prompt(run, name)


@pytest.mark.parametrize("name", list(prompts.PromptName))
def test_generated_declared_wording_has_no_absent_fields(name):
    profile = declared_profile(schema_version="declared-v1")
    text = production.pinned_prompt(pinned_run(profile), name)["text"]
    model = {prompts.PromptName.LITERAL_TRANSCRIPTION: "reader",
             prompts.PromptName.STRUCTURED_EXTRACTION: "organiser",
             prompts.PromptName.FIRST_PASS_UNITS: "first_pass"}[name]
    # Audit the generated wording separately from the exact base-owned ontology rules.
    rules = render_instructions(model, keys=[f.key for f in profile.fields]).strip()
    if rules:
        assert text.endswith(rules)
        text = text[:-len(rules)]
    for value in ("insect", "slide", "identified_by_irn", "fmnh_ins_number", "taxon", "elevation"):
        assert value not in text.casefold()


def published_declared():
    return [profile for profile in (CollectionProfile.model_validate(p)
        for p in json.loads(PUBLISHED_PROFILES.read_text())["profiles"]) if profile.declares_fields]


@pytest.mark.parametrize("name", list(prompts.PromptName))
def test_no_whole_declared_prompt_speaks_of_insect_slides_or_names_an_insect_only_field(name):
    """The whole text, the ontology's rules included, for the test profile and every published profile that
    declares its fields. "Taxon" may be a heading a label prints and the locality rule speaks of an elevation
    written on a locality line: what is refused is the insect wording and an insect-only field's key."""
    profiles = [declared_profile(), *published_declared()]
    assert len(profiles) == 10
    for profile in profiles:
        text = production.pinned_prompt(pinned_run(profile), name)["text"].casefold()
        assert not [word for word in ("insect", "slide", "host", "lewis") if word in text], profile.id
        # A printed heading is quoted where it is listed; outside the quotes no insect-only key stands.
        unquoted = re.sub(r'"[^"\n]*"', "", text)
        assert not [key for key in INSECT_ONLY_FIELD_KEYS if re.search(rf"\b{key}\b", unquoted)], profile.id


@pytest.mark.parametrize("name", list(prompts.PromptName))
def test_insect_pins_equal_the_original_resolution(name):
    run = pinned_run(insects())
    expected = prompts.with_rules(name, prompts.resolve_prompt(name, prompts.CollectionPromptInputs(
        collection_profile_id=run.profile.id, collection_name="Insects",
        schema_version=run.profile.schema_version,
    ))).model_dump(mode="json")
    assert production.pinned_prompt(run, name) == expected


def test_declared_organiser_keeps_the_general_candidate_and_quote_rules():
    text = production.pinned_prompt(pinned_run(declared_profile()), prompts.PromptName.STRUCTURED_EXTRACTION)["text"]
    for value in ("every reading of every label", "decided transcript", "raw reading",
                  "Give a candidate only where a reading plainly states a value",
                  "give a candidate for each reading", "do not choose between them and do not merge them",
                  '"reading"', '"literal"', '"source_excerpt"', "Never normalize",
                  "never run lines together", "Every value needs a quote", "never invent",
                  "Do not shift a state into country", "under its heading, exactly as written"):
        assert value in text


def test_declared_prompt_without_place_or_date_fields_omits_their_advice():
    profile = declared_profile(fields=FIELDS[:4], optional_fields=[f["key"] for f in FIELDS[1:4]],
                               not_on_label_fields=["horizon", "specimen_count"])
    organiser = production.pinned_prompt(pinned_run(profile), prompts.PromptName.STRUCTURED_EXTRACTION)["text"]
    units = production.pinned_prompt(pinned_run(profile), prompts.PromptName.FIRST_PASS_UNITS)["text"]
    assert "province_state" not in organiser and "administrative level" not in organiser
    assert "- role:" not in units
    # All the remaining unit rules stay byte-for-byte the default's.
    original = prompts._FIRST_PASS_UNITS_DEFAULT
    assert original[original.index("Group the segments"):original.index("- role:")] in units
    assert original[original.index("- fields:"):original.index("{{ontology}}")] in units


@pytest.mark.parametrize("key,declared_ok,insect_ok", [
    ("catalogue_number", True, False), ("name", True, False),
    ("taxon", False, True), ("fmnh_ins_number", False, True), ("undeclared", False, False),
])
def test_unit_field_keys_follow_the_profile(key, declared_ok, insect_ok):
    output = first_pass.UnitsOutput(units=[first_pass.UnitAnswer(first=1, image="A", fields=[key])])
    segments = first_pass.reading_segments(["value", "value"])
    for profile, accepted in ((declared_profile(), declared_ok), (insects(), insect_ok)):
        found = first_pass.units_output_problems(output, {"A": None, "B": None}, segments, profile=profile)
        assert (found == []) is accepted


def test_declared_parts_keep_only_the_profiles_date_roles():
    dates = [{"key": key, "label": label, "kind": "shared", "group": "date", "meaning": meaning}
        for key, label, meaning in (("date_visited_from", "Date Visited From", "The date the specimen was collected"),
            ("date_visited_to", "Date Visited To", "The last day of a collecting range"))]
    profile = declared_profile(fields=[*FIELDS, *dates],
        optional_fields=[f["key"] for f in FIELDS[1:]] + [f["key"] for f in dates])
    assert reading_units.part_roles(profile) == {
        "date_visited_from": reading_units.DATE_ROLES, "date_visited_to": reading_units.DATE_ROLES}
    assert reading_units.part_roles(insects()) == reading_units.PART_ROLES
    text = production.pinned_prompt(pinned_run(profile), prompts.PromptName.FIRST_PASS_UNITS)["text"]
    assert "- role: day, month or year" in text
    readings = [reading(route, "1946") for route in ("a", "b")]
    segments = first_pass.reading_segments([item.literal_text for item in readings])
    letters = dict(zip("AB", readings))
    texts = {item.id: item.literal_text for item in readings}
    # A role the profile does not carry for the unit's fields is not a reason to ask again
    # (the answer tool offers every role); the unit stores only a role the profile carries.
    for role, keys, stored in (("year", ["date_visited_from"], "year"), ("genus", ["name"], ""),
                               ("year", ["name"], ""), ("year", [], "year"), ("author", [], "")):
        output = first_pass.UnitsOutput(units=[first_pass.UnitAnswer(first=1, image="A", role=role, fields=keys)])
        assert first_pass.units_output_problems(output, letters, segments, profile=profile) == []
        units = first_pass.units_from_output(REGION.id, output, letters, segments, profile=profile)
        assert units.units[0].role == stored
        assert reading_units.problems(units, texts, profile=profile) == []
    # A stored unit with a role its profile does not carry is still refused where units are checked.
    kept = first_pass.units_from_output(REGION.id, first_pass.UnitsOutput(units=[
        first_pass.UnitAnswer(first=1, image="A", role="genus", fields=["name"])]), letters, segments)
    assert reading_units.problems(kept, texts, profile=profile) == [
        f"{REGION.id}:1: genus is not a part role for its fields"]
    # An insect run stores the answer's role as given.
    assert kept.units[0].role == "genus"
    assert first_pass.carried_role(first_pass.UnitAnswer(first=1, image="A", role="genus", fields=["taxon"]),
        insects()) == "genus"


@pytest.mark.parametrize("answer", [
    # fossil-inverts/p1034-label in the paid sample of 2026-12-03 (73b476b0): the first answer,
    # refused for "unit 3: species is not a part role for its fields"; the second request passed
    # the call's token limit, and the label lost its units.
    {"units": [
        {"fields": ["catalogue_number"], "first": 1, "image": "A", "last": 2},
        {"fields": ["name"], "first": 3, "image": "A", "last": 4},
        {"fields": ["name"], "first": 5, "image": "A", "last": 7, "role": "species"}]},
    # vert-paleo/label-10, the same sample: "species" and "author" on two name units.
    {"units": [
        {"fields": ["catalogue_number"], "first": 1, "image": "A", "last": 2},
        {"fields": ["name"], "first": 3, "image": "A", "last": 6, "role": "species"},
        {"fields": ["name"], "first": 7, "image": "A", "last": 7, "role": "author"}]},
])
def test_a_name_part_role_costs_a_declared_first_pass_no_second_request(answer, monkeypatch):
    run = pinned_run(declared_profile())
    readings = [reading(route, "P 1034 Fossil Star-Fish Ophioderma decheni Ag.") for route in ("a", "b")]
    requests = []

    def respond(messages, info):
        requests.append(len(messages))
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, answer)])

    monkeypatch.setattr(first_pass, "_prepared", lambda *args: None)
    monkeypatch.setattr(first_pass, "_agent", lambda *args: Agent(FunctionModel(respond), output_type=first_pass.UnitsOutput))
    monkeypatch.setattr(first_pass, "_called", lambda agent, *args: (agent.run_sync("Group the label."),))
    monkeypatch.setattr(first_pass, "_call_record", lambda *args: readings[0])
    _, units = first_pass.first_pass_units_direct(None, SimpleNamespace(run=run), REGION, readings)
    assert len(requests) == 1
    assert [unit.fields for unit in units.units] == [item["fields"] for item in answer["units"]]
    assert [unit.role for unit in units.units] == ["", "", ""]
    assert [unit.image for unit in units.units][0] == "P 1034"


def test_direct_first_pass_validates_against_the_pinned_snapshot(monkeypatch):
    run = pinned_run(declared_profile())
    readings = [reading(route, "value") for route in ("a", "b")]
    answer = {"units": [{"first": 1, "image": "A", "fields": ["name"]}]}

    def respond(messages, info):
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, answer)])

    monkeypatch.setattr(first_pass, "_prepared", lambda *args: None)
    monkeypatch.setattr(first_pass, "_agent", lambda *args: Agent(FunctionModel(respond), output_type=first_pass.UnitsOutput))
    monkeypatch.setattr(first_pass, "_called", lambda agent, *args: (agent.run_sync("Group the label."),))
    monkeypatch.setattr(first_pass, "_call_record", lambda *args: readings[0])
    _, units = first_pass.first_pass_units_direct(None, SimpleNamespace(run=run), REGION, readings)
    assert units.units[0].fields == ["name"]


@pytest.mark.parametrize("key,accepted", [("name", True), ("taxon", False)])
def test_stored_units_check_declared_advice(key, accepted):
    readings = [reading(route, "value") for route in ("a", "b")]
    units = first_pass.alignment_units(REGION.id, readings)
    units.units[0].fields = [key]
    assert (reading_units.problems(
        units, {r.id: r.literal_text for r in readings}, profile=declared_profile(),
    ) == []) is accepted


def test_parent_checks_declared_fields_returned_by_child(monkeypatch, tmp_path):
    run = pinned_run(declared_profile())
    run.profile.first_pass_route = "a"
    readings = [reading(route, "value") for route in ("a", "b")]
    call = readings[0].model_copy(update={"input_asset_id": ASSET.id})
    decision = first_pass._unpicked(REGION.id, readings, first_pass.UNITS_RATIONALE, call)
    units = first_pass.alignment_units(REGION.id, readings)

    def isolate(effect, payload, *args, **kwargs):
        return SimpleNamespace(status="completed", cleanup_complete=True, value=json.dumps({
            "status": "completed", "value": {"decision": decision.model_dump(mode="json"),
                                               "units": units.model_dump(mode="json")}}))

    monkeypatch.setattr(model_runtime, "run_isolated", isolate)
    monkeypatch.setattr(model_runtime, "model_trace_context", lambda *args, **kwargs: {})
    monkeypatch.setattr(model_runtime, "tenant_ids", lambda *args: {})

    def invoke():
        return model_runtime.invoke_model(
            SimpleNamespace(blobs=LocalBlobs(tmp_path), model_effect=None),
            SimpleNamespace(run=run, id="specimen", asset=ASSET),
            "first_pass", region=REGION, readings=readings,
        )

    for key, accepted in (("name", True), ("taxon", False)):
        units.units[0].fields = [key]
        if accepted:
            assert invoke()[1].units[0].fields == [key]
        else:
            with pytest.raises(OperationalBlock, match="external_outcome_unknown"):
                invoke()


def test_isolated_organiser_receives_every_declared_field(monkeypatch, tmp_path):
    profile = declared_profile()
    run = pinned_run(profile)
    seen = []
    gateway = scripted_gateway({"candidates": [], "unresolved": []}, seen)
    # Exercise the real child reconstruction and organiser request, with a local model.
    monkeypatch.setattr(production.ProductionAdapters, "_extract_direct",
                        lambda self, specimen: extract_with_agent(gateway, self.blobs, specimen))
    payload = {
        "operation": "extract", "storage": {"kind": "local", "root": str(tmp_path)},
        "asset": ASSET.model_dump(mode="json"),
        "profile": run.profile.model_dump(mode="json"), "profile_snapshot": run.profile_snapshot,
        "dependencies": {"prompts": {prompts.PromptName.STRUCTURED_EXTRACTION.value:
                                      production.pinned_prompt(run, prompts.PromptName.STRUCTURED_EXTRACTION)}},
        "transcripts": [], "readings": [vars(Reading("r", "o", "raw_reading", "Name: fossil"))],
        "fields": {f.key: FieldValue().model_dump(mode="json") for f in profile.fields},
    }
    assert json.loads(model_runtime._model_child(payload))["status"] == "completed"
    assert user_text(seen).splitlines()[0] == "Fields: " + ", ".join(f.key for f in profile.fields)


def test_parent_carries_declared_snapshot_into_model_child(monkeypatch, tmp_path):
    run = pinned_run(declared_profile())
    specimen = SimpleNamespace(run=run, id="specimen", asset=ASSET)
    seen = []

    def isolate(effect, payload, *args, **kwargs):
        seen.append(payload)
        return SimpleNamespace(status="completed", cleanup_complete=True, value=json.dumps({
            "status": "completed", "value": {"decision": {}, "units": {}}}))

    monkeypatch.setattr(model_runtime, "run_isolated", isolate)
    monkeypatch.setattr(model_runtime, "model_trace_context", lambda *args, **kwargs: {})
    monkeypatch.setattr(model_runtime, "tenant_ids", lambda *args: {})
    with pytest.raises(ValueError):  # The fake's empty result is not a valid decision.
        model_runtime.invoke_model(SimpleNamespace(blobs=LocalBlobs(tmp_path), model_effect=None),
                                   specimen, "first_pass", region=REGION, readings=[])
    assert seen[0]["profile_snapshot"] == run.profile_snapshot
