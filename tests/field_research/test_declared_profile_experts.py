"""Declared experts use their profile's fields and catalogue rule, with scripted models."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from declared_profile_support import FIELDS, declared_profile
from pydantic_ai import ModelRetry
from pydantic_ai.messages import UserPromptPart
from test_experts import (
    PILOT_DATES,
    FakeTools,
    Script,
    call,
    meter,
    offered,
    retries,
    tool_returns,
)
from test_first_pass_advice import with_units

from specimen_digitization.application.collection_profiles import (
    PUBLISHED_PROFILES,
    CollectionProfile,
)
from specimen_digitization.application.domain import FieldValue
from specimen_digitization.field_research import experts, prompts
from specimen_digitization.field_research.contracts import (
    FIELD_TOOLS,
    FieldAnswer,
    FieldTask,
    Reading,
    field_tools,
)
from specimen_digitization.ontology import render_instructions, render_profile

ROOT = Path(prompts.__file__).parent


def insects():
    definitions = json.loads(PUBLISHED_PROFILES.read_text())["profiles"]
    return CollectionProfile.model_validate(next(d for d in definitions if d["id"] == "zoology_insects_slides"))


def dated_profile():
    dates = [{"key": key, "label": key.replace("_", " ").title(), "kind": "shared", "meaning": "A collecting date"}
             for key in ("date_visited_from", "date_visited_to")]
    return declared_profile(fields=[*FIELDS, *dates], optional_fields=[s["key"] for s in FIELDS[1:]]
                            + [s["key"] for s in dates])


def readings(*texts):
    return with_units(tuple(Reading(f"{i}A", f"region-{i}", f"obs-{i}", "raw_reading", text)
                            for i, text in enumerate(texts, 1)))


def agreed(text):
    return with_units(tuple(Reading(f"1{letter}", "region-1", f"obs-{letter}", "raw_reading", text)
                            for letter in "AB"))


def task(profile, key, pairs=(), *, tools=None):
    return FieldTask(key=key, mandatory=key in profile.mandatory_fields, current=FieldValue(),
                     candidates=tuple(offered(*pairs)), tools=field_tools(profile, key) if tools is None else tools)


def answer(literal, **changes):
    return dict(outcome="resolved", literal=literal, reading_names=["1A", "1B"],
                explanation="The readings write this text.", **changes)


def run(script, profile, key, texts, pairs=(), *, context=None, tools=None):
    resolver = experts.make_resolver(model_factory=script.model, meter=meter(), date_rules=PILOT_DATES,
                                    profile=profile)
    return asyncio.run(resolver(task(profile, key, pairs), texts, context or {}, tools=tools or FakeTools()))


@pytest.mark.parametrize("key", [s["key"] for s in FIELDS] + ["date_visited_from", "date_visited_to"])
def test_declared_instructions_are_complete_repeatable_and_exclude_other_collections(key):
    profile = dated_profile() if key.startswith("date_") else declared_profile()
    text = prompts.instructions(key, profile)
    assert text == prompts.instructions(key, profile)
    assert profile.specimen_term in text and profile.collection_name in text
    assert render_profile(profile.fields).strip() in text
    rules = render_instructions("expert", key, keys=tuple(s.key for s in profile.fields)).strip()
    if rules:
        assert rules in text
    assert f"Field: {profile.field_spec(key).label}" in text or f"({key})." in text
    assert not any(word in text.lower() for word in
                   ("insect", "slide", "fmnh_ins_number", "identified_by_irn", "taxon", "collection code"))
    assert "Elevation units" not in text
    if profile.field_spec(key).kind == "text":
        assert profile.field_spec(key).meaning in text
        assert all(f'"{h}"' in text for h in profile.field_spec(key).headings)
        for rule in ("never expand", "translate", "normalise", "Never take it from another field's text",
                     "which label writes which", "several_possibilities", "label_lacks_value"):
            assert rule in text


def test_unknown_keys_are_refused_and_all_twenty_insect_instructions_are_unchanged():
    profile = declared_profile()
    for key in ("taxon", "fmnh_ins_number", "unknown"):
        with pytest.raises(KeyError):
            prompts.instructions(key, profile)
    for key in FIELD_TOOLS:
        assert prompts.instructions(key) == prompts.instructions(key, insects())
    with pytest.raises(KeyError, match="no field brief"):
        prompts.instructions("unknown", insects())


def test_declared_common_preserves_every_general_rule_and_refuses_source_drift(monkeypatch):
    profile = declared_profile()
    text = prompts.instructions("name", profile)
    common = (ROOT / "common.txt").read_text().strip()
    # Every line without a reviewed replacement, marker, or absent date parser is carried verbatim.
    for line in common.splitlines():
        if not line or any(old in line for old, _ in prompts._COMMON_REPLACEMENTS):
            continue
        if line == prompts.RANGE_MARKER or line.startswith("- parse_date"):
            continue
        assert line in text
    read = prompts._read
    monkeypatch.setattr(prompts, "_read", lambda name: read(name) + "\nA new rule." if name == "common.txt" else read(name))
    with pytest.raises(ValueError, match="common.txt changed"):
        prompts.instructions("name", profile)


def test_shared_siblings_keep_every_rule_except_the_reviewed_collection_specific_words():
    profile = dated_profile()
    edits = {
        "precise_location": [(' (collectors, dates, codes, the taxon)', '')],
        "date_visited_from": [(('- Slide or preparation codes ("<Roman month>-<dd>-<yy>-<n>", '
            '"<mm>-<dd>-<yy>-<n><letter>") and any part of them are never dates, and parse_date says so.\n'), '')],
        "date_visited_to": [(('A date after "det." is the identification date; slide or preparation codes '
            '("<Roman month>-<dd>-<yy>-<n>") are never dates.'),
            'A date after "det." is the identification date, never a collecting date.')],
        "collectors": [(('A determiner ("det. <Initials> <Surname>") identified the specimen; a preparer made '
            'the slide. Neither is a collector unless the label says so.'),
            ('A determiner ("det. <Initials> <Surname>") identified the specimen. A determiner or preparer '
            'is not a collector unless the label says so.')),
            ('- A slide or preparation code ("<Roman month>-<dd>-<yy>-<n>") is never a collector (G45).\n', '')],
    }
    for spec in profile.fields:
        if spec.kind != "shared":
            continue
        brief = (ROOT / f"{spec.key}.txt").read_text()
        for old, new in edits.get(spec.key, []):
            assert brief.count(old) == 1
            brief = brief.replace(old, new)
        if spec.key in edits:
            assert (ROOT / f"declared_{spec.key}.txt").read_text() == brief
        if declared_profile().field_spec(spec.key) is not None:
            assert prompts.instructions(spec.key, declared_profile()).endswith(brief.strip() + "\n")


def test_same_profile_identity_with_different_snapshot_never_reuses_the_other_brief():
    profile = declared_profile()
    other = declared_profile(fields=[{**s, "meaning": "A changed meaning"} if s["key"] == "name" else s for s in FIELDS])
    assert (profile.id, profile.version) == (other.id, other.version)
    assert profile.digest != other.digest
    assert prompts.instructions("name", profile) != prompts.instructions("name", other)


@pytest.mark.parametrize(("literal", "status", "value"), [
    ("PE 12345", "success", "PE 12345"), ("5555 UC", "success", "UC 5555"),
    ("FMNH INS 12345", "no_match", None), ("12345", "no_match", None),
])
def test_declared_catalogue_tool_uses_the_profile_form_and_rejects_unaccepted_answers(literal, status, value):
    script = Script(call("check_catalog_number", literal=literal), answer(literal, value=value),
                    {"outcome": "sources_cannot_resolve", "explanation": "The check refused the literal."})
    outcome = run(script, declared_profile(), "catalogue_number", agreed(literal), (("1A", literal), ("1B", literal)))
    shown = tool_returns(script.seen[1][0])[0]
    assert shown["status"] == status
    [tool] = script.seen[0][1].function_tools
    assert tool.name == "check_catalog_number"
    assert "PE, P, UC" in tool.description and "1 to 7 digits" in tool.description
    assert "may also follow" in tool.description and "Bare digits do not count" in tool.description
    assert "insect" not in tool.description and "INS" not in tool.description
    if value:
        assert outcome.answer.outcome == "resolved" and outcome.answer.value == value
    else:
        assert outcome.answer.outcome == "sources_cannot_resolve"
        assert "Only a literal it accepts" in retries(script.seen[2][0])[0]


@pytest.mark.parametrize(("literal", "expected"), [("PE 12345", "no_match"), ("5555 UC", "no_match"),
                                                    ("FMNH INS 12345", "success"), ("12345", "success")])
def test_insect_catalogue_tool_and_answer_are_unchanged_for_the_same_scripts(literal, expected):
    script = Script(call("check_catalog_number", literal=literal), answer(literal))
    outcome = run(script, insects(), "fmnh_ins_number", agreed(literal), (("1A", literal), ("1B", literal)))
    assert tool_returns(script.seen[1][0])[0]["status"] == expected
    assert "insect catalog number" in script.seen[0][1].function_tools[0].description
    # The legacy expert permits the literal itself; the step supplies the second enforcement.
    assert outcome.answer.outcome == "resolved"


def test_identifier_requires_a_success_even_when_the_literal_is_the_value():
    script = Script(answer("PE 12345"), call("check_catalog_number", literal="PE 12345"), answer("PE 12345"))
    outcome = run(script, declared_profile(), "catalogue_number", agreed("PE 12345"))
    assert "Call check_catalog_number" in retries(script.seen[1][0])[0]
    assert outcome.answer.outcome == "resolved"


@pytest.mark.parametrize("text", ["PE 12345\nP 23456", "PE 12345\n5555 UC", "PE 12345/P23456", "PE 12345-P23456"])
def test_two_accepted_numbers_are_never_selected_even_when_one_was_not_offered(text):
    script = Script(call("check_catalog_number", literal="PE 12345"), answer("PE 12345"),
                    {"outcome": "several_possibilities", "options": text.replace("/", "\n").replace("-", "\n").splitlines(), "explanation": "Two numbers."})
    outcome = run(script, declared_profile(), "catalogue_number", agreed(text), (("1A", "PE 12345"), ("1B", "PE 12345")))
    assert "two different accepted" in retries(script.seen[2][0])[0]
    assert outcome.answer.outcome == "several_possibilities"


@pytest.mark.parametrize("text", ["Field No. PE 12345", "Locality number PE 12345", "uncatalogued\nPE 12345",
                                  "not cataloged\nPE 12345", "Count: PE 12345", "Date: PE 12345"])
def test_a_number_with_explicit_other_role_or_uncatalogued_marker_never_resolves(text):
    script = Script(call("check_catalog_number", literal="PE 12345"), answer("PE 12345"),
                    {"outcome": "sources_cannot_resolve", "explanation": "No catalogue number settles."})
    outcome = run(script, declared_profile(), "catalogue_number", agreed(text))
    assert retries(script.seen[2][0])
    assert outcome.answer.outcome == "sources_cannot_resolve"


def test_bare_and_prefix_before_only_rules_are_described_and_checked_without_substring_conflicts():
    profile = declared_profile(catalogue_number={"field": "catalogue_number", "prefixes": ["PE"], "bare": True,
                                                    "prefix_after": False, "min_digits": 3, "max_digits": 5})
    text = prompts.instructions("catalogue_number", profile)
    assert "must precede" in text and "Bare digits count" in text and "3 to 5 digits" in text
    script = Script(call("check_catalog_number", literal="FMNH PE 00123"), answer("FMNH PE 00123", value="PE 00123"))
    outcome = run(script, profile, "catalogue_number", agreed("FMNH PE 00123"))
    assert outcome.answer.outcome == "resolved" and outcome.answer.value == "PE 00123"


@pytest.mark.parametrize("key", ["name", "horizon", "specimen_count"])
def test_text_fields_refuse_an_unwritten_literal_and_then_accept_the_written_text(key):
    script = Script(answer("invented"), answer("written"))
    outcome = run(script, declared_profile(), key, agreed("written"))
    assert "does not contain the literal" in retries(script.seen[1][0])[0]
    assert outcome.answer.outcome == "resolved" and outcome.answer.literal == "written"
    assert not script.seen[0][1].function_tools
    spec = declared_profile().field_spec(key)
    assert f"Field: {spec.label} ({key}). {spec.meaning}." in script.seen[0][1].instructions


def test_text_checks_do_not_inherit_host_genus_role_or_preparation_checks_and_never_rewrite_text():
    profile = declared_profile()
    for literal in ("Host Gulo", "? Genus species", "coll. Werner", "VI-24-68-7"):
        made = experts._Expert(task(profile, "name"), agreed(literal), FakeTools(), PILOT_DATES, profile=profile)
        assert made.validate(FieldAnswer(**answer(literal))).literal == literal
        with pytest.raises(ModelRetry, match="label's own wording"):
            made.validate(FieldAnswer(**answer(literal, value="expanded")))


def test_text_reader_disagreement_stays_open_and_options_must_be_written():
    profile = declared_profile()
    source = with_units((Reading("1A", "r1", "a", "raw_reading", "Horizon Alpha"),
                         Reading("1B", "r1", "b", "raw_reading", "Horizon Beta")))
    pairs = (("1A", "Horizon Alpha"), ("1B", "Horizon Beta"))
    made = experts._Expert(task(profile, "horizon", pairs), source, FakeTools(), PILOT_DATES, profile=profile)
    with pytest.raises(ModelRetry):
        made.validate(FieldAnswer(**{**answer("Horizon Alpha"), "reading_names": ["1A"]}))
    with pytest.raises(ModelRetry, match="not text a reading contains"):
        made.validate(FieldAnswer(outcome="several_possibilities", options=["Horizon Alpha", "made up"], explanation="Two texts."))
    assert made.validate(FieldAnswer(outcome="several_possibilities", options=["Horizon Alpha", "Horizon Beta"],
                                    explanation="1A writes Alpha, 1B writes Beta.")).outcome == "several_possibilities"


def test_resolver_refuses_foreign_keys_and_uses_the_spec_label_and_only_task_tools():
    profile = declared_profile(fields=[{**s, "label": "Label wording"} if s["key"] == "name" else s for s in FIELDS])
    script = Script({"outcome": "label_lacks_value", "explanation": "No name."})
    run(script, profile, "name", agreed("nothing"), context={"habitat": FieldValue(literal="foreign")})
    messages, _info = script.seen[0]
    document = json.loads(next(part.content for part in messages[0].parts if isinstance(part, UserPromptPart))
                          .removeprefix(experts.INPUT_PREFIX))
    assert document["field"] == {"key": "name", "label": "Label wording"}
    assert "habitat" not in document["other_fields"]
    resolver = experts.make_resolver(model_factory=script.model, meter=meter(), profile=profile)
    with pytest.raises(ValueError, match="no expert for field"):
        asyncio.run(resolver(task(insects(), "taxon"), agreed("anything"), {}, tools=FakeTools()))
    # The task can withhold a validator even though the profile permits it.
    no_tools = experts._Expert(task(profile, "catalogue_number", tools=()), agreed("PE 12345"), FakeTools(),
                               PILOT_DATES, profile=profile)
    assert not no_tools.agent(script.model())._function_toolset.tools


def test_two_accepted_catalogue_numbers_on_separate_labels_stay_several_possibilities():
    script = Script(call("check_catalog_number", literal="PE 12345"),
                    {**answer("PE 12345"), "reading_names": ["1A"]},
                    {"outcome": "several_possibilities", "options": ["PE 12345", "5555 UC"],
                     "explanation": "Label 1 writes PE 12345; label 2 writes 5555 UC."})
    outcome = run(script, declared_profile(), "catalogue_number", readings("PE 12345", "5555 UC"),
                  (("1A", "PE 12345"), ("2A", "5555 UC")))
    assert "two different accepted" in retries(script.seen[2][0])[0]
    assert outcome.answer.outcome == "several_possibilities"


def test_a_text_option_cannot_come_only_from_a_lookup_answer():
    from test_experts import GBIF_SUCCESS

    profile = declared_profile()
    made = experts._Expert(task(profile, "name"), agreed("Alpha"), FakeTools(), PILOT_DATES, profile=profile)
    made.calls.append(experts._Call(GBIF_SUCCESS.source_id, GBIF_SUCCESS.query, GBIF_SUCCESS.status, GBIF_SUCCESS))
    with pytest.raises(ModelRetry, match="not text a reading contains"):
        made.validate(FieldAnswer(outcome="several_possibilities", options=["Alpha", GBIF_SUCCESS.candidates[0].name],
                                  explanation="One option is only a source's text."))


@pytest.mark.parametrize(("text", "literal"), [("PE 12345", "12345"), ("PE12345PE23456", "PE12345")])
def test_identifier_never_drops_a_written_series_or_cuts_another_token(text, literal):
    profile = declared_profile(catalogue_number={"field": "catalogue_number", "prefixes": ["PE"], "bare": True,
                                                "min_digits": 1, "max_digits": 7})
    script = Script(call("check_catalog_number", literal=literal), answer(literal, value=profile.catalogue_number.read(literal)),
                    {"outcome": "sources_cannot_resolve", "explanation": "The literal is only part of a number."})
    outcome = run(script, profile, "catalogue_number", agreed(text), (("1A", literal), ("1B", literal)))
    assert tool_returns(script.seen[1][0])[0]["status"] == "success"
    assert "whole catalogue" in retries(script.seen[2][0])[0]
    assert outcome.answer.outcome == "sources_cannot_resolve"
