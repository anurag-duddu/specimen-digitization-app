"""The profile-built second opinion uses the existing paid step and evidence rules offline."""

import asyncio
import hashlib
import json
import time

import pytest
from declared_profile_support import FIELDS, declared_profile
from test_declared_profile_step import declared_rig, script_for
from test_second_opinion import Opinion, step_paid
from test_step import build_rig, resolved, settle

from specimen_digitization.application import second_opinion_step
from specimen_digitization.application.collection_profiles import (
    INSECT_ONLY_FIELD_KEYS,
    preview_registry,
    published_registry,
)
from specimen_digitization.application.domain import Disposition, FieldValue, ValueState
from specimen_digitization.field_research import second_opinion as so
from specimen_digitization.field_research import step
from specimen_digitization.field_research.prompts import FIELD_LABELS

USES_SECOND_OPINION = True
PROFILES = (declared_profile(), *(p for p in preview_registry(published_registry(environ={})).profiles
    if p.declares_fields))


def answer_for(profile, **values):
    return {spec.key: {"value": values.get(spec.key), "evidence": "L1: label" if values.get(spec.key) else ""}
        for spec in profile.fields if spec.kind != "identifier"}


def ready(tmp_path, *, profile=None):
    rig = declared_rig(tmp_path, profile=profile)
    settle(rig, script_for(rig, catalogue_number=resolved("PE 12345"), name=resolved("Trilobita")))
    second_opinion_step.mark_due(rig.specimen.run)
    assert rig.specimen.run.stage == so.STEP
    return rig


def run_opinion(rig, opinion):
    rig.workflow.second_opinion = so.SecondOpinionStep(model_factory=opinion.factory)
    return second_opinion_step.run_step(rig.workflow, rig.principal, rig.specimen, rig.specimen.version).run


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def parts_bytes(parts):
    return json.dumps([part if isinstance(part, str) else {"data": part.data.hex(), "media_type": part.media_type}
        for part in parts], ensure_ascii=False).encode()


@pytest.mark.parametrize("profile", PROFILES, ids=lambda p: p.id)
def test_each_profile_sends_only_its_ordered_fields_and_neutral_pinned_instruction(tmp_path, profile, monkeypatch):
    # Remote prompt settings cannot change this request's instruction or vocabulary.
    monkeypatch.setenv("SPECIMEN_SECOND_OPINION_PROMPT", "insect slide taxon")
    rig = build_rig(tmp_path, "Two independent readings.", profile=profile.model_copy(update={"state": "active"}))
    run = rig.specimen.run
    opinion = Opinion(answer_for(profile))
    labels = so.labels_of(run, {r.id: b"fixture-png" for r in run.regions})
    result = so.obtain(run, model_factory=opinion.factory, crops=lambda: {r.id: b"fixture-png" for r in run.regions},
        price=so.route_price(run), seconds=90, meter_factory=so._cost_meter)
    assert result.status == so.OBTAINED
    [(messages, info)] = opinion.requests
    system, user = messages[0].parts
    [tool] = info.output_tools
    keys = [spec.key for spec in profile.fields if spec.kind != "identifier"]
    assert keys == list(so.judged_keys(run)) == list(result.answer)
    assert tool.name == so.TOOL_NAME and tool.parameters_json_schema == so.tool_schema(profile)
    assert tool.parameters_json_schema["required"] == list(tool.parameters_json_schema["properties"]) == keys
    assert tool.parameters_json_schema["additionalProperties"] is False
    assert system.content == so.instruction(profile)
    assert result.instruction_sha256 == digest(system.content.encode())
    assert profile.collection_name in system.content and profile.specimen_term in system.content
    for spec in profile.fields:
        if spec.kind != "identifier":
            assert f"{spec.key}. {spec.label}: {spec.meaning}" in system.content
    assert user.content == so.request_parts(labels, profile)
    assert profile.collection_name in user.content[0] and profile.specimen_term in user.content[0]
    request = system.content + parts_bytes(user.content).decode() + json.dumps(tool.parameters_json_schema) + tool.description
    for forbidden in ("insect", "slide", *INSECT_ONLY_FIELD_KEYS,
            *(FIELD_LABELS[key] for key in INSECT_ONLY_FIELD_KEYS)):
        assert forbidden.casefold() not in request.casefold()
    assert profile.catalogue_number.field not in tool.parameters_json_schema["properties"]
    assert not result.fields


def test_insect_wire_request_schema_description_and_instruction_keep_base_sha256():
    """Pins computed on detached base 73b476b0 before changing any implementation."""
    labels = (so.Label(1, "r1", b"fixture-png-one", 10, 20, ("P.I.\n6-Sept-1946", None)),
        so.Label(2, "r2", b"fixture-png-two", 20, 10, ("Puerto Ibañez", "Puerto Ibanez")))
    profile = next(p for p in published_registry(environ={}).profiles if p.id == "zoology_insects_slides")
    opinion = Opinion({key: {"value": None, "evidence": ""} for key in so.FIELDS})
    from specimen_digitization.model_gateway import SECOND_OPINION_ROUTE
    meter = so._cost_meter(so.CAP_MICROS, profile.processing.price_list.models[SECOND_OPINION_ROUTE])
    asyncio.run(so.ask(opinion.factory(), labels, so.instruction(), meter, deadline=time.monotonic() + 90))
    [(messages, info)] = opinion.requests
    system, user = messages[0].parts
    [tool] = info.output_tools
    assert digest(parts_bytes(user.content)) == "sha256:e06479a9a57f6fbf1467c0c10bdc6a506bfac93dfeb83b71ed14da1f5dcf6196"
    assert digest(json.dumps(tool.parameters_json_schema).encode()) == "sha256:489afc5d8f6e05fb8d187db08eb27286f1de476d27fe5a135e6a85b4514c62f1"
    assert digest(system.content.encode()) == "sha256:842a498cb2284a55631e71aee476261af92b7ebbf62148aa3849be20a78099d4"
    assert digest(tool.description.encode()) == "sha256:914f220e8dcd0a5de0d7777a03777594caa22af6e80a55c32787501a4ccd7dbd"


@pytest.mark.parametrize("outcome", ("agrees", "differs", "blank", "outside", "identifier", "failure"))
def test_declared_step_obtains_or_refuses_and_settles_without_changing_research(tmp_path, outcome):
    rig = ready(tmp_path)
    run = rig.specimen.run
    profile = step.profile_of(run)
    before = {key: value.model_dump() for key, value in run.fields.items()}
    evidence, findings = list(run.evidence), list(run.findings)
    prior_cost, prior_tokens = run.usage.reserved_cost_micros, run.usage.tokens
    answer = answer_for(profile, name={"agrees": "Trilobita", "differs": "Brachiopoda"}.get(outcome))
    if outcome in {"outside", "identifier"}:
        answer["outside_profile" if outcome == "outside" else "catalogue_number"] = {
            "value": "untrusted", "evidence": "L1"}
    opinion = Opinion(answer, error=RuntimeError("fake provider failure") if outcome == "failure" else None)
    reservations, settlements = [], []
    rig.workflow.reserve_retained_cost = lambda principal, specimen, key, cost: reservations.append(
        (key, cost, specimen.run.usage.reserved_cost_micros))
    rig.workflow.settle_retained_cost = lambda principal, specimen, key: settlements.append((key, specimen.version))
    done = run_opinion(rig, opinion)
    assert (done.stage, done.blocker, done.disposition) == ("finalized", None, Disposition.CLEARED)
    assert {key: value.model_dump() for key, value in done.fields.items()} == before
    assert done.evidence == evidence and done.findings == findings
    assert done.lease_until is None and done.usage.reserved_active_seconds == 0
    assert done.attempts[so.STEP] == 1
    [paid] = step_paid(done)
    from specimen_digitization.model_gateway import SECOND_OPINION_ROUTE
    assert paid["route_id"] == SECOND_OPINION_ROUTE
    assert paid["reserved_micros"] == so.CAP_MICROS
    assert reservations == [(so.STEP, so.CAP_MICROS, prior_cost)]
    assert len(settlements) == 1 and settlements[0][0] == so.STEP
    assert paid["price_list"] == {key: done.profile.execution.price_list[key] for key in ("version", "as_of")}
    assert done.usage.reserved_cost_micros == prior_cost + paid["cost_micros"]
    assert done.dependencies["ordinary_cost_settlements"][f"{so.STEP}:1"] == {
        "reserved_micros": so.CAP_MICROS, "settled_micros": paid["cost_micros"]}
    assert not so.due(done)
    if outcome in {"outside", "identifier", "failure"}:
        assert done.second_opinion["status"] == so.NOT_OBTAINED
        assert done.second_opinion["reason"] == ("provider_error" if outcome == "failure" else "malformed")
        assert "fields" not in done.second_opinion and "answer" not in done.second_opinion
        assert dict(so.derived(done)) == {"name": so.NOT_CHECKED}
        assert done.second_opinion["asked"] == {"name": "Trilobita"}
    else:
        assert done.second_opinion["status"] == so.OBTAINED
        assert list(done.second_opinion["fields"]) == ["name"]
        assert done.second_opinion["fields"]["name"]["verdict"] == (
            so.AGREES_VERDICT if outcome == "agrees" else so.DIFFERS_VERDICT)
        assert dict(so.derived(done)) == ({} if outcome == "agrees" else {"name": so.DIFFERS})
        if outcome == "blank":
            assert done.second_opinion["answer"]["name"]["value"] is None
    requests = 2 if outcome in {"outside", "identifier"} else 1
    assert len(opinion.requests) == requests == paid["usage"]["model_calls"]
    if outcome != "failure":
        price = so.route_price(done)
        expected = requests * -(-(5_000 * price.input_micros_per_million + 700 * price.output_micros_per_million) // 1_000_000)
        assert paid["cost_micros"] == expected
        assert done.usage.tokens == prior_tokens + requests * 5_700


@pytest.mark.parametrize("previous_agreement", (False, True))
def test_declared_instruction_is_bound_to_snapshot_and_source_pin_fails_closed(tmp_path, monkeypatch, previous_agreement):
    profile = declared_profile()
    changed = declared_profile(fields=[{**spec, "meaning": "A changed pinned meaning"} if spec["key"] == "name"
        else spec for spec in FIELDS])
    assert profile.id == changed.id and profile.version == changed.version
    first, second = ready(tmp_path / "first"), ready(tmp_path / "second", profile=changed)
    first_result = run_opinion(first, Opinion(answer_for(profile, name="Trilobita"))).second_opinion
    second_result = run_opinion(second, Opinion(answer_for(changed, name="Trilobita"))).second_opinion
    assert first_result["status"] == second_result["status"] == so.OBTAINED
    assert first_result["instruction_sha256"] != second_result["instruction_sha256"]
    rig = ready(tmp_path)
    if previous_agreement:
        obtained(rig.specimen.run, name="Trilobita")
    before = rig.specimen.run.usage.model_dump()
    paid = list(rig.specimen.run.paid_calls)
    edited = tmp_path / "edited-instruction.txt"
    edited.write_bytes(so.INSTRUCTION_FILE.read_bytes() + b"\nA new collection-specific sentence.\n")
    monkeypatch.setattr(so, "INSTRUCTION_FILE", edited)
    # Updating only the insect pin must still fail the declared source's independent pin.
    monkeypatch.setattr(so, "INSTRUCTION_SHA256", hashlib.sha256(edited.read_bytes()).hexdigest())
    opinion = Opinion(answer_for(profile, name="Trilobita"))
    rig.workflow.reserve_retained_cost = lambda *args: pytest.fail("invalid request reserved money")
    done = run_opinion(rig, opinion)
    assert done.second_opinion["status"] == so.NOT_OBTAINED
    assert done.second_opinion["reason"] == "declared_request_unavailable"
    assert not opinion.requests and opinion.built == 0
    assert done.usage.model_dump() == before and done.paid_calls == paid
    assert dict(so.derived(done)) == {"name": so.NOT_CHECKED}


def test_a_reading_is_sent_as_written_whatever_words_its_label_prints(tmp_path):
    """Fossil labels print the heading "Taxon:": a reading is evidence, never refused or redacted."""
    rig = ready(tmp_path)
    run = rig.specimen.run
    for observation in run.observations:
        observation.literal_text += "\nTaxon: insect slide"
    opinion = Opinion(answer_for(step.profile_of(run), name="Trilobita"))
    done = run_opinion(rig, opinion)
    assert done.second_opinion["status"] == so.OBTAINED
    [(messages, _)] = opinion.requests
    assert "Taxon: insect slide" in messages[0].parts[1].content[-1]
    assert all(observation.literal_text.endswith("Taxon: insect slide") for observation in done.observations)


def test_an_insect_word_left_in_the_general_rules_makes_the_request_unavailable(monkeypatch):
    """The scaffold is checked, not the profile's own words: a replacement that stops neutralising
    its sentence fails closed."""
    profile = declared_profile()
    assert "Trilobita" not in so.instruction(profile)
    kept = tuple((name, old, old if name == "missing" else new) for name, old, new in so._DECLARED_REPLACEMENTS)
    monkeypatch.setattr(so, "_DECLARED_REPLACEMENTS", kept)
    with pytest.raises(so.NotObtained):
        so.instruction(profile)


def obtained(run, **values):
    profile = step.profile_of(run)
    opinion = Opinion(answer_for(profile, **values))
    result = so.obtain(run, model_factory=opinion.factory, crops=lambda: {r.id: b"png" for r in run.regions},
        price=so.route_price(run), seconds=90, meter_factory=so._cost_meter)
    assert result.status == so.OBTAINED
    so.record(run, result, attempt=1, at="2099-01-01T00:00:00+00:00")


def test_declared_agreement_obeys_value_blank_person_currency_and_other_reason_guards(tmp_path):
    run = ready(tmp_path).specimen.run
    obtained(run, name="Trilobita", horizon="Jurassic")
    assert so.agreed(run)[0] == {"name"}
    reasons = ["label_unsettled:name", "marked:name:L1:other_rule", "label_unsettled:country",
        "mandatory_unresolved:country", "research_incomplete:country"]
    assert so.unflagged(run, reasons) == ["marked:name:L1:other_rule", "research_incomplete:country"]
    assert so.filled(run, []) == ["marked:horizon::second_opinion_differs"]
    assert run.fields["horizon"].literal is None
    assert "label_unsettled:name" in so.unflagged(run, reasons, held=["independent_observations_missing:L1"])
    run.person_decided_fields = ["name", "horizon"]
    assert not so.agreed(run)[0] and so.filled(run, []) == []
    run.person_decided_fields = []
    run.second_opinion["labels"] = {}
    assert not so.agreed(run)[1] and so.filled(run, []) == []
    run.human_approved = True
    assert not so.derived(run) and not so.filled(run, [])
    assert so.agreed(run) == (frozenset(), frozenset())
    run.human_approved = False
    run.fields["name"] = FieldValue(state=ValueState.SUPPORTED, literal="Changed")
    assert so.due(run) and so.agreed(run) == (frozenset(), frozenset())


def test_declared_agreed_and_filled_never_cover_identifier_or_pinned_mandatory_fields(tmp_path):
    profile = declared_profile(mandatory_fields=["catalogue_number", "name"],
        optional_fields=[spec["key"] for spec in FIELDS[2:]])
    run = ready(tmp_path, profile=profile).specimen.run
    obtained(run, name="Trilobita")
    assert not so.agreed(run)[0]
    assert "catalogue_number" not in so.judged_keys(run)
    reasons = ["label_unsettled:name", "mandatory_unresolved:name", "mandatory_unresolved:catalogue_number"]
    assert so.unflagged(run, reasons) == reasons
    run.fields["name"] = FieldValue(state=ValueState.NOT_PRESENT)
    assert "name" not in so.agreed(run)[1] and so.filled(run, []) == []
    obtained(run)
    assert "name" not in so.agreed(run)[1]
    # Even a forged stored identifier verdict and blank cannot enter a judged-field loop.
    run.second_opinion["fields"]["catalogue_number"] = {
        "compared": "PE 12345", "verdict": so.AGREES_VERDICT}
    run.second_opinion["answer"]["catalogue_number"] = {"value": "PE 54321", "evidence": "L1"}
    assert not any("catalogue_number" in group for group in so.agreed(run))


@pytest.mark.parametrize("number_supported", (True, False))
def test_an_agreement_removes_only_its_mark_from_a_mandatory_value_never_an_identifier_hold(tmp_path, number_supported):
    profile = declared_profile(mandatory_fields=["catalogue_number", "name"],
        optional_fields=[spec["key"] for spec in FIELDS[2:]])
    rig = ready(tmp_path, profile=profile)
    run = rig.specimen.run
    assert any(code.startswith("marked:name:") and code.endswith(so.NOT_CHECKED) for code in run.reasons)
    if not number_supported:
        run.fields["catalogue_number"] = FieldValue(state=ValueState.NOT_PRESENT)
    done = run_opinion(rig, Opinion(answer_for(profile, name="Trilobita")))
    assert done.second_opinion["status"] == so.OBTAINED
    assert not any(code.startswith("marked:name:") for code in done.reasons)
    assert not so.agreed(done)[0]  # Mandatory values never lift a label's separate doubt.
    if number_supported:
        assert done.disposition == Disposition.CLEARED
    else:
        assert done.disposition == Disposition.REVIEW
        assert "mandatory_unresolved:catalogue_number" in done.reasons


@pytest.mark.parametrize(("first", "second", "equal"), [
    ("Puerto Ibañez", "Puerto Ibanez", True), ("Aus bus Smith, 1900", "Aus bus", False),
    ("1.5", "15", False), ("-80", "80", False), ("1.001", "1.00", False),
    ("Yakima County", "Yakima", False), ("1,5", "1.5", False), ("", "", False),
])
def test_declared_text_comparison_is_exactly_the_generic_collection_method_rule(tmp_path, first, second, equal):
    rig = ready(tmp_path)
    run = rig.specimen.run
    run.fields["name"] = FieldValue(state=ValueState.SUPPORTED, literal=first)
    opinion = Opinion(answer_for(step.profile_of(run), name=second))
    result = so.obtain(run, model_factory=opinion.factory, crops=lambda: {r.id: b"png" for r in run.regions},
        price=so.route_price(run), seconds=90, meter_factory=so._cost_meter)
    assert result.status == so.OBTAINED
    assert so.same("collection_method", first, second) is equal
    if first:
        assert (result.fields["name"]["verdict"] == so.AGREES_VERDICT) is equal
    else:
        assert "name" not in result.fields


def test_shared_dates_and_place_units_keep_their_rules_and_no_insect_exception_runs(tmp_path, monkeypatch):
    fields = [*FIELDS, *({"key": key, "label": key, "kind": "shared", "group": "date", "meaning": key}
        for key in ("date_visited_from", "date_visited_to"))]
    profile = declared_profile(fields=fields, optional_fields=[spec["key"] for spec in fields[1:]])
    rig = ready(tmp_path, profile=profile)
    run = rig.specimen.run
    for key, text in {"date_visited_from": "1946-09", "date_visited_to": "1946-09-06",
            "province_state": "Davao Prov.", "county": "Yakima County", "collectors": "J.S. Stanford"}.items():
        run.fields[key] = FieldValue(state=ValueState.SUPPORTED, literal=text)
    monkeypatch.setattr(so, "_same_taxon", lambda *args: pytest.fail("no taxon rule"))
    monkeypatch.setattr(so, "_blank_on_unmatched", lambda *args: pytest.fail("no unmatched rule"))
    monkeypatch.setattr(so, "_no_verbatim_date", lambda *args: pytest.fail("no verbatim rule"))
    monkeypatch.setattr(so, "_a_reader_differs", lambda *args: pytest.fail("no habitat rule"))
    opinion = Opinion(answer_for(profile, name="Trilobita", date_visited_from="1946-09-06",
        date_visited_to="1946-09-06", province_state="Davao", county="Yakima", collectors="J.S.Stanford"))
    result = so.obtain(run, model_factory=opinion.factory, crops=lambda: {r.id: b"png" for r in run.regions},
        price=so.route_price(run), seconds=90, meter_factory=so._cost_meter)
    assert result.status == so.OBTAINED
    assert result.fields["date_visited_from"]["verdict"] == so.DIFFERS_VERDICT
    assert all(result.fields[key]["verdict"] == so.AGREES_VERDICT
        for key in ("date_visited_to", "province_state", "county", "collectors"))
    so.record(run, result, attempt=1, at="2099-01-01T00:00:00+00:00")
    assert dict(so.derived(run)) == {"date_visited_from": so.DIFFERS}
    assert not set(so.agreed(run)[0]) & {"date_visited_from", "date_visited_to"}
