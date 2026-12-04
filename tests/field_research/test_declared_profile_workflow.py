"""Each published collection that declares its fields, through the workflow's own steps.

The run is bound to the published profile as `collection_profiles.preview_registry` selects it
for a local run (state "testing" made active, nothing else changed), carried through the first
pass, adjudicate and parse (test_step.build_rig), then stepped by the workflow: field research
(scripted experts, the step's own checks, apply and finalize), then the fields' second opinion.
No model and no source is called.
"""

import pytest
from test_declared_profile_step import LACKS, script_for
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


def stepped(tmp_path, profile, number, answers):
    """The run after the workflow's steps from the plan handover to its end; the saved specimen."""
    key = profile.catalogue_number.field
    text = f"{number}\n{NAME}"
    candidates = [(field, reading, literal, literal)
        for field, literal in ((key, number), ("name", NAME)) for reading in ("1A", "1B")]
    rig = build_rig(tmp_path, text, candidates=candidates, profile=profile)
    assert set(rig.specimen.run.fields) == set(step.field_keys(profile))
    mounted(rig, script_for(rig, **answers))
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
def test_a_label_with_its_catalogue_number_clears_with_every_other_value_marked_not_checked(tmp_path, profile_id):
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
    # The second opinion covers the insect fields only: no call, and the settled name says so.
    assert (run.second_opinion["status"], run.second_opinion["reason"]) == (
        second_opinion.NOT_OBTAINED, "profile_not_covered")
    assert dict(second_opinion.derived(run, step.run_readings(run))) == {"name": second_opinion.NOT_CHECKED}
    assert [code for code in run.open_reasons if code.startswith("marked:")] == [
        f"marked:name:{run.regions[0].id}:{second_opinion.NOT_CHECKED}"]
    # No reading writes any other field: each stays empty, and an optional field's doubt is
    # kept open beside the record, never a hold (step.split_reasons).
    empty = set(run.fields) - {key, "name"}
    assert all(not run.fields[field].literal for field in empty)
    assert all(code.partition(":")[2].split(":")[0] in run.fields for code in run.open_reasons)
    # What the API shows: the profile's fields, each under its own key.
    shown = review_summary.project_fields({field: value.model_dump(mode="json") for field, value in run.fields.items()})
    assert set(shown) == set(run.fields)
    attention = review_summary.attention_fields(shown, [*run.reasons, *run.open_reasons])
    assert "name" in attention and key not in attention and attention <= set(run.fields)


@pytest.mark.parametrize("profile_id", sorted(DECLARED))
def test_a_label_without_a_catalogue_number_of_its_form_is_held_for_a_person(tmp_path, profile_id):
    profile = DECLARED[profile_id]
    key = profile.catalogue_number.field
    run = stepped(tmp_path, profile, "uncatalogued", {key: LACKS, "name": resolved(NAME)})

    assert (run.stage, run.blocker, run.disposition) == ("finalized", None, Disposition.REVIEW)
    assert f"mandatory_unresolved:{key}" in run.reasons
    assert not run.fields[key].literal and run.fields[key].state != ValueState.SUPPORTED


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
