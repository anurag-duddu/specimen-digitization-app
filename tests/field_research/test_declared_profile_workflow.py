"""Each published collection that declares its fields, through the workflow's own steps.

The run is bound to the published profile as `collection_profiles.preview_registry` selects it
for a local run (state "testing" made active, nothing else changed), carried through the first
pass, adjudicate and parse (test_step.build_rig), then stepped by the workflow: field research
(scripted experts, the step's own checks, apply and finalize), then the fields' second opinion.
No paid model or network source is called; the second opinion is a FunctionModel.
"""

import pytest
from test_declared_profile_step import LACKS, script_for
from test_second_opinion import Opinion
from test_step import build_rig, mounted, resolved

from specimen_digitization.application import review_summary
from specimen_digitization.application.collection_profiles import (
    INSECT_ONLY_FIELD_KEYS,
    preview_registry,
    published_registry,
)
from specimen_digitization.application.domain import Disposition, ValueState
from specimen_digitization.application.workflow import FIELD_RESEARCH
from specimen_digitization.field_research import second_opinion, step

USES_SECOND_OPINION = True

PREVIEW = preview_registry(published_registry(environ={}))
DECLARED = {profile.id: profile for profile in PREVIEW.profiles if profile.declares_fields}
NAME = "Aus bus Smith"


def written_number(profile) -> str:
    """A catalogue number as the profile's labels write one: its first series, or bare digits."""
    rule = profile.catalogue_number
    digits = "1234567"[: rule.min_digits]
    return f"{rule.prefixes[0]} {digits}" if rule.prefixes else digits


def stepped(tmp_path, profile, number, answers, *, line=None, proposed=True):
    """The run after the workflow's steps from the plan handover to its end; the saved specimen.
    The label writes `line` (by default the number alone) above the name; the organiser proposes
    `number` for the catalogue number unless `proposed` is False."""
    key = profile.catalogue_number.field
    text = f"{line or number}\n{NAME}"
    candidates = [(field, reading, literal, literal)
        for field, literal in (((key, number),) if proposed else ()) + (("name", NAME),) for reading in ("1A", "1B")]
    rig = build_rig(tmp_path, text, candidates=candidates, profile=profile)
    assert set(rig.specimen.run.fields) == set(step.field_keys(profile))
    mounted(rig, script_for(rig, **answers))
    opinion = Opinion({spec.key: {"value": NAME if spec.key == "name" else None, "evidence": "L1"}
        for spec in profile.fields if spec.kind != "identifier"})
    rig.workflow.second_opinion = second_opinion.SecondOpinionStep(model_factory=opinion.factory)
    saved = rig.workflow.step(rig.principal, rig.specimen.id)
    while saved.run.stage not in {"finalized", "processing_blocked", "retry_scheduled"}:
        saved = rig.workflow.step(rig.principal, rig.specimen.id)
    stored = rig.repository.get(rig.principal.scope, rig.specimen.id)
    assert stored.run.model_dump(mode="json") == saved.run.model_dump(mode="json")
    return stored.run


def test_nine_collections_declare_their_fields():
    assert len(DECLARED) == 9
    assert all(profile.state == "active" for profile in DECLARED.values())
    assert all(PREVIEW.resolve(profile.collection_id).profile.id == profile.id for profile in DECLARED.values())


@pytest.mark.parametrize("profile_id", sorted(DECLARED))
def test_a_label_with_its_catalogue_number_clears_with_the_agreed_name_checked(tmp_path, profile_id):
    profile = DECLARED[profile_id]
    key, number = profile.catalogue_number.field, written_number(profile)
    run = stepped(tmp_path, profile, number, {key: resolved(number), "name": resolved(NAME)})

    assert (run.stage, run.blocker, run.disposition, run.reasons) == ("finalized", None, Disposition.CLEARED, [])
    assert FIELD_RESEARCH in run.completed_steps
    assert set(run.fields) == set(step.field_keys(profile)) and not set(run.fields) & INSECT_ONLY_FIELD_KEYS
    catalogue = run.fields[key]
    assert (catalogue.state, catalogue.literal, catalogue.parsed) == (ValueState.SUPPORTED, number, number)
    assert [row.locator for row in run.evidence if row.id in catalogue.evidence_ids
        and row.locator.startswith("check:")] == ["check:catalog_number_validator"]
    assert (run.fields["name"].state, run.fields["name"].literal) == (ValueState.SUPPORTED, NAME)
    # The profile's name is judged, while its validated identifier is never judged.
    assert run.second_opinion["status"] == second_opinion.OBTAINED
    assert list(run.second_opinion["fields"]) == ["name"]
    assert run.second_opinion["fields"]["name"]["verdict"] == second_opinion.AGREES_VERDICT
    assert dict(second_opinion.derived(run, step.run_readings(run))) == {}
    assert [code for code in run.open_reasons if code.startswith("marked:")] == []
    # No reading writes any other field: each stays empty, and an optional field's doubt is
    # kept open beside the record, never a hold (step.split_reasons).
    empty = set(run.fields) - {key, "name"}
    assert all(not run.fields[field].literal for field in empty)
    assert all(code.partition(":")[2].split(":")[0] in run.fields for code in run.open_reasons)
    # What the API shows: the profile's fields, each under its own key.
    shown = review_summary.project_fields({field: value.model_dump(mode="json") for field, value in run.fields.items()})
    assert set(shown) == set(run.fields)
    attention = review_summary.attention_fields(shown, [*run.reasons, *run.open_reasons])
    assert "name" not in attention and key not in attention and attention <= set(run.fields)


@pytest.mark.parametrize("profile_id", sorted(DECLARED))
def test_a_label_without_a_catalogue_number_of_its_form_is_held_for_a_person(tmp_path, profile_id):
    profile = DECLARED[profile_id]
    key = profile.catalogue_number.field
    run = stepped(tmp_path, profile, "uncatalogued", {key: LACKS, "name": resolved(NAME)})

    assert (run.stage, run.blocker, run.disposition) == ("finalized", None, Disposition.REVIEW)
    assert f"mandatory_unresolved:{key}" in run.reasons
    assert not run.fields[key].literal and run.fields[key].state != ValueState.SUPPORTED
    # The hold says why, as a code a count can read (step.catalogue_hold).
    assert holds(run) == [f"catalogue_number_uncatalogued:{key}"]


@pytest.mark.parametrize("profile_id", sorted(DECLARED))
def test_an_expert_cannot_clear_a_number_the_profile_rule_refuses(tmp_path, profile_id):
    """The step checks the literal again (the second enforcement): an insect-slide number is
    no catalogue number of these collections, whatever the expert answers."""
    profile = DECLARED[profile_id]
    key, number = profile.catalogue_number.field, "FMNH INS 0000 123 456"
    assert profile.catalogue_number.read(number) is None
    run = stepped(tmp_path, profile, number, {key: resolved(number), "name": resolved(NAME)})

    assert run.disposition == Disposition.REVIEW and f"mandatory_unresolved:{key}" in run.reasons
    assert run.fields[key].state != ValueState.SUPPORTED
    assert holds(run) == []  # An insect-slide number is none of the three counted cases.


def holds(run):
    return [code for code in (*run.reasons, *run.open_reasons) if code.split(":")[0] in step.CATALOGUE_HOLDS]


SERIES = sorted(profile_id for profile_id, profile in DECLARED.items() if not profile.catalogue_number.bare)


@pytest.mark.parametrize("profile_id", SERIES)
@pytest.mark.parametrize("proposed", (True, False))
def test_a_number_written_without_its_series_is_held_and_counted(tmp_path, profile_id, proposed):
    """Digits only, the series printed in the heading or absent: a person enters it. Counted
    whether the organiser proposes the digits or leaves the field empty."""
    profile = DECLARED[profile_id]
    key, rule = profile.catalogue_number.field, profile.catalogue_number
    heading = next(h for h in profile.field_spec(key).headings if not any(h.rstrip(" :.").endswith(p) for p in rule.prefixes))
    digits = "1234567"[: rule.min_digits + 1]
    assert rule.read(digits) is None
    run = stepped(tmp_path, profile, digits, {key: resolved(digits) if proposed else LACKS, "name": resolved(NAME)},
        line=f"{heading} {digits}", proposed=proposed)

    assert run.disposition == Disposition.REVIEW and f"mandatory_unresolved:{key}" in run.reasons
    assert holds(run) == [f"catalogue_number_without_series:{key}"]


@pytest.mark.parametrize("profile_id", sorted(DECLARED))
def test_a_cleared_record_and_an_insect_record_carry_no_catalogue_hold(tmp_path, profile_id):
    profile = DECLARED[profile_id]
    key, number = profile.catalogue_number.field, written_number(profile)
    run = stepped(tmp_path, profile, number, {key: resolved(number), "name": resolved(NAME)})
    assert run.disposition == Disposition.CLEARED and holds(run) == []
    assert step.catalogue_hold(run, "name") is None
    insect = build_rig(tmp_path / "insect").specimen.run
    assert all(step.catalogue_hold(insect, field) is None for field in insect.fields)


@pytest.mark.parametrize("profile_id", sorted(DECLARED))
def test_two_different_numbers_are_counted_as_differing(tmp_path, profile_id):
    """Either way the step can see it: its own refusal's reason (step.NUMBERS_DIFFER), or two
    numbers of the collection's form among the readers' texts kept for the field."""
    profile = DECLARED[profile_id]
    key, number = profile.catalogue_number.field, written_number(profile)
    other = number[:-1] + ("8" if number[-1] != "8" else "9")
    assert profile.catalogue_number.read(other) not in (None, profile.catalogue_number.read(number))
    run = stepped(tmp_path, profile, "uncatalogued", {key: LACKS, "name": resolved(NAME)})
    held = run.fields[key]

    refused = held.model_copy(update={"state": ValueState.AMBIGUOUS, "reason": f"{step.NUMBERS_DIFFER} Options: {number}; {other}."})
    run.fields[key] = refused
    assert step.catalogue_hold(run, key) == f"catalogue_numbers_differ:{key}"
    run.fields[key] = held.model_copy(update={"verbatim_by_observation": {"a": number, "b": other}})
    assert step.catalogue_hold(run, key) == f"catalogue_numbers_differ:{key}"
    run.fields[key] = held.model_copy(update={"verbatim_by_observation": {"a": number, "b": number}})
    assert step.catalogue_hold(run, key) == f"catalogue_number_uncatalogued:{key}"
