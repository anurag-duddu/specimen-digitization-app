"""Declared profile evidence, settlement and finalize through the offline research rig."""

import json
import sys
from pathlib import Path

import pytest
from test_step import Scripted, answering, build_rig, resolved, settle

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from declared_profile_support import declared_profile

from specimen_digitization.application import policy
from specimen_digitization.application.collection_profiles import (
    INSECT_ONLY_FIELD_KEYS,
    published_registry,
)
from specimen_digitization.application.domain import Disposition, ValueState
from specimen_digitization.field_research import second_opinion, step
from specimen_digitization.field_research.contracts import FieldAnswer

USES_SECOND_OPINION = True

LACKS = FieldAnswer(outcome="label_lacks_value", explanation="No reading states it.")


def declared_rig(tmp_path, number="PE 12345", name="Trilobita", *, profile=None):
    text = f"catalogue_number: {number}\nname: {name}"
    candidates = [(key, reading, literal, f"{key}: {literal}")
        for key, literal in (("catalogue_number", number), ("name", name)) for reading in ("1A", "1B")]
    return build_rig(tmp_path, text, candidates=candidates, profile=(profile or declared_profile()).model_copy(update={"state": "active"}))


def script_for(rig, **answers):
    scripts = {key: answering(LACKS) for key in rig.specimen.run.fields}
    scripts.update({key: answering(answer) for key, answer in answers.items()})
    return Scripted(scripts)


def test_declared_catalogue_settles_with_profile_check_and_profile_only_marks(tmp_path):
    rig = declared_rig(tmp_path)
    settle(rig, script_for(rig, catalogue_number=resolved("PE 12345"), name=resolved("Trilobita")))
    run = rig.specimen.run
    number = run.fields["catalogue_number"]
    assert number.state == ValueState.SUPPORTED
    assert (number.literal, number.parsed, number.normalized) == ("PE 12345", "PE 12345", None)
    assert set(run.fields) == set(step.field_keys(declared_profile()))
    assert run.disposition == Disposition.CLEARED and not run.reasons
    rows = [row for row in run.evidence if row.id in number.evidence_ids
        and row.locator == "check:catalog_number_validator"]
    assert len(rows) == 1
    check = json.loads(rig.blobs.get(rows[0].raw_ref))["result"]
    assert check["status"] == "success" and "PE 12345" in rows[0].excerpt
    assert dict(second_opinion.derived(run, step.run_readings(run))) == {"name": second_opinion.NOT_CHECKED}
    assert any(code.startswith("marked:name:") and code.endswith(second_opinion.NOT_CHECKED)
        for code in run.open_reasons)
    assert not any(key in code for code in (*run.reasons, *run.open_reasons) for key in INSECT_ONLY_FIELD_KEYS)
    assert {task.key: task.tools for task in step.build_tasks(declared_rig(tmp_path / "tasks").specimen.run)[1]}[
        "catalogue_number"] == ("catalog_number_validator",)


@pytest.mark.parametrize("number", ["uncatalogued", "FMNH INS 12345", "12345"])
def test_declared_identifier_refused_by_its_rule_is_mandatory_unresolved(tmp_path, number):
    rig = declared_rig(tmp_path, number)
    settle(rig, script_for(rig, catalogue_number=resolved(number), name=resolved("Trilobita")))
    run = rig.specimen.run
    assert run.fields["catalogue_number"].state != ValueState.SUPPORTED
    assert not run.fields["catalogue_number"].literal
    assert not run.fields["catalogue_number"].parsed and not run.fields["catalogue_number"].normalized
    assert run.disposition == Disposition.REVIEW
    assert "mandatory_unresolved:catalogue_number" in run.reasons


def test_declared_identifier_stores_rule_read_while_preserving_literal(tmp_path):
    rig = declared_rig(tmp_path, "12345 PE")
    settle(rig, script_for(rig, catalogue_number=resolved("12345 PE")))
    value = rig.specimen.run.fields["catalogue_number"]
    assert (value.state, value.literal, value.parsed) == (ValueState.SUPPORTED, "12345 PE", "PE 12345")
    assert "mandatory_unresolved:catalogue_number" not in rig.specimen.run.reasons


def two_labels(rig, key, first, second):
    """Add a second label with two readers and organiser candidates, retaining the rig's first pass."""
    from specimen_digitization.application.harness import (
        ExtractionCandidate,
        ExtractionOutput,
        apply_candidates,
    )

    run = rig.specimen.run
    region = run.regions[0].model_copy(update={"id": "second-" + run.regions[0].id, "order": 1})
    run.regions.append(region)
    old_ids = {}
    for observation in list(run.observations):
        clone = observation.model_copy(deep=True)
        clone.id = f"second-{observation.id}"
        clone.region_id = region.id
        clone.literal_text = observation.literal_text.replace(first, second)
        raw = clone.literal_text.encode()
        import hashlib
        clone.raw_ref = rig.blobs.put(raw)
        clone.raw_sha256 = hashlib.sha256(raw).hexdigest()
        old_ids[observation.id] = clone.id
        run.observations.append(clone)
    for transcript in list(run.transcripts):
        run.transcripts.append(transcript.model_copy(update={"region_id": region.id,
            "text": transcript.text.replace(first, second),
            "observation_ids": [old_ids[ident] for ident in transcript.observation_ids],
            "selected_observation_id": old_ids.get(transcript.selected_observation_id),
            "first_pass_call": None, "decision_kind": "identical_readings"}))
    from test_step import seen_units

    from specimen_digitization.application.first_pass import alignment_units

    run.reading_units.append(seen_units(alignment_units(region.id,
        [observation for observation in run.observations if observation.region_id == region.id])))
    import hashlib
    raw = b"two labels organiser"
    apply_candidates(run, rig.specimen.asset.id, ExtractionOutput(candidates=[
        ExtractionCandidate(field_key=key, reading=reading, literal=literal, source_excerpt=f"{key}: {literal}")
        for literal, names in ((first, ("1A", "1B")), (second, ("2A", "2B"))) for reading in names]),
        rig.blobs.put(raw), hashlib.sha256(raw).hexdigest())


@pytest.mark.parametrize(("key", "first", "second"), [
    ("catalogue_number", "PE 1", "PE 2"), ("name", "Trilobita", "Brachiopoda")])
def test_two_declared_label_values_are_both_left_for_a_person(tmp_path, key, first, second):
    rig = declared_rig(tmp_path, number=first if key == "catalogue_number" else "PE 12345", name=first if key == "name" else "Trilobita")
    two_labels(rig, key, first, second)
    task_tools = {task.key: task.tools for task in step.build_tasks(rig.specimen.run)[1]}
    settle(rig, script_for(rig, **{key: resolved(first)}))
    run = rig.specimen.run
    assert run.fields[key].state == ValueState.AMBIGUOUS
    assert first in run.fields[key].reason and second in run.fields[key].reason
    assert f"mandatory_unresolved:{key}" in (*run.reasons, *run.open_reasons)
    assert run.disposition == Disposition.REVIEW
    assert task_tools["catalogue_number"] == ("catalog_number_validator",)


def test_declared_text_must_be_written_and_cannot_be_interpreted(tmp_path):
    rig = declared_rig(tmp_path)
    settle(rig, script_for(rig, catalogue_number=resolved("PE 12345"), name=resolved("Invented name")))
    assert rig.specimen.run.fields["name"].state != ValueState.SUPPORTED
    assert "mandatory_unresolved:name" in rig.specimen.run.open_reasons
    other = declared_rig(tmp_path / "normalized")
    settle(other, script_for(other, catalogue_number=resolved("PE 12345"),
        name=resolved("Trilobita", value="Trilobites")))
    assert other.specimen.run.fields["name"].state != ValueState.SUPPORTED


def test_only_pinned_declared_absences_clear(tmp_path):
    rig = declared_rig(tmp_path)
    settle(rig, script_for(rig, catalogue_number=resolved("PE 12345")))
    run = rig.specimen.run
    assert run.fields["horizon"].state == ValueState.NOT_PRESENT
    assert run.fields["horizon"].reason.startswith(step.NOT_ON_LABEL_REASON)
    assert "mandatory_unresolved:horizon" not in run.open_reasons
    assert "mandatory_unresolved:name" in run.open_reasons
    assert run.fields["name"].reason != step.NOT_ON_LABEL_REASON
    assert policy.checked_fields(run) == step.field_keys(declared_profile())
    assert not {"identifier_format", "taxonomy_lookup_missing", "date_precision_requires_review",
        "elevation_invalid:m", "elevation_invalid:ft"} & set(policy.evaluate(run))


def test_insect_snapshot_is_base_exact_and_declared_catalogue_uses_its_own_tools(tmp_path):
    from test_skeletal_disposition import comparable, everything_settles, settled_under

    _, run = settled_under(tmp_path, everything_settles, published_registry().profiles[0])
    snapshot = json.loads(Path(__file__).with_name("declared_profile_insect_baseline.json").read_text())
    assert json.loads(json.dumps(comparable(run))) == snapshot
    declared = declared_rig(tmp_path / "declared")
    assert next(task for task in step.build_tasks(declared.specimen.run)[1]
        if task.key == "catalogue_number").tools == ("catalog_number_validator",)
