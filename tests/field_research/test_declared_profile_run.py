"""Run-level behavior for fields outside the insect contract."""

import pytest
from test_declared_profile_step import declared_rig, script_for
from test_second_opinion import Opinion, step_paid
from test_step import resolved, settle

from specimen_digitization.application import (
    barcode,
    policy,
    review_summary,
    second_opinion_step,
)
from specimen_digitization.application.domain import FieldValue, ValueState
from specimen_digitization.field_research import derive, second_opinion, step

USES_SECOND_OPINION = True


def test_second_opinion_is_obtained_with_its_own_call_and_reservation(tmp_path):
    rig = declared_rig(tmp_path)
    settle(rig, script_for(rig, catalogue_number=resolved("PE 12345"), name=resolved("Trilobita")))
    run = rig.specimen.run
    second_opinion_step.mark_due(run)
    assert run.stage == second_opinion.STEP
    before = run.usage.model_dump()
    paid = list(run.paid_calls)

    profile = step.profile_of(run)
    answer = {spec.key: {"value": "Trilobita" if spec.key == "name" else None, "evidence": ""}
        for spec in profile.fields if spec.kind != "identifier"}
    opinion = Opinion(answer)
    rig.workflow.second_opinion = second_opinion.SecondOpinionStep(model_factory=opinion.factory)
    saved = second_opinion_step.run_step(rig.workflow, rig.principal, rig.specimen, rig.specimen.version)
    assert saved.run.stage == "finalized"
    assert saved.run.second_opinion["status"] == second_opinion.OBTAINED
    assert "reason" not in saved.run.second_opinion
    assert len(opinion.requests) == 1
    assert saved.run.usage.steps == before["steps"] + 1
    assert saved.run.paid_calls[:-1] == paid
    assert step_paid(saved.run)[0]["reserved_micros"] == second_opinion.CAP_MICROS
    assert not second_opinion.due(saved.run)
    assert dict(second_opinion.derived(saved.run)) == {}


def test_old_second_opinion_agreement_never_covers_a_declared_field(tmp_path):
    rig = declared_rig(tmp_path)
    settle(rig, script_for(rig, catalogue_number=resolved("PE 12345"), name=resolved("Trilobita")))
    run = rig.specimen.run
    run.second_opinion = {"status": second_opinion.OBTAINED,
        "fields": {"name": {"compared": "Trilobita", "verdict": second_opinion.AGREES_VERDICT}},
        "answer": {"horizon": {"value": "Jurassic", "evidence": "label 1"}}}
    assert dict(second_opinion.derived(run)) == {"name": second_opinion.NOT_CHECKED}
    assert second_opinion.agreed(run) == (frozenset(), frozenset())
    assert second_opinion.filled(run, []) == []
    reasons = ["label_unsettled:name", "mandatory_unresolved:horizon"]
    assert second_opinion.unflagged(run, reasons) == reasons
    assert second_opinion.asked_values(run) == {"name": "Trilobita"}


def test_declared_barcode_route_reads_no_pixels_and_confirms_nothing(tmp_path, monkeypatch):
    rig = declared_rig(tmp_path)
    monkeypatch.setattr(barcode, "decode", lambda *args: pytest.fail("no insect barcode decode"))
    assert barcode.record(rig.specimen.run, rig.specimen, rig.blobs) is None
    assert barcode.stored_code(rig.specimen.run) is None
    assert step.code_confirmed(rig.specimen.run) == frozenset()
    # Assert the refusal is at the profile boundary, before reading source pixels.
    from specimen_digitization.application import source_pixels
    monkeypatch.setattr(source_pixels, "source_image", lambda *args: pytest.fail("no pixel read"))
    assert barcode.record(rig.specimen.run, rig.specimen, rig.blobs) is None


def test_declared_attention_counts_named_text_fields_once(tmp_path):
    rig = declared_rig(tmp_path)
    run = rig.specimen.run
    run.fields = {key: FieldValue(state=ValueState.NOT_PRESENT) for key in run.fields}
    run.fields["name"] = FieldValue(state=ValueState.SUPPORTED, literal="Trilobita")
    fields = review_summary.project_fields({key: value.model_dump(mode="json") for key, value in run.fields.items()})
    reasons = ["marked:name:L1:second_opinion_not_checked", "label_unsettled:name"]
    assert review_summary.attention_fields(fields, reasons) == {"name"}
    assert review_summary.review_summary(fields, reasons) == {"review": 1, "missing": len(fields) - 1}
    assert policy.checked_fields(run) == step.field_keys(step.profile_of(run))
    run.fields["catalogue_number"] = FieldValue(state=ValueState.SUPPORTED, literal="invalid")
    codes = policy.evaluate(run)
    assert "identifier_format:catalogue_number" in codes
    projected = review_summary.project_fields({key: value.model_dump(mode="json") for key, value in run.fields.items()})
    assert "catalogue_number" in review_summary.attention_fields(projected, codes)


def test_shared_date_checks_keep_working_without_date_identified(tmp_path):
    from declared_profile_support import FIELDS, declared_profile

    fields = [*FIELDS, *({"key": key, "label": key, "kind": "shared", "group": "collection", "meaning": key}
        for key in ("date_visited_from", "date_visited_to"))]
    profile = declared_profile(fields=fields, optional_fields=[spec["key"] for spec in fields[1:]])
    rig = declared_rig(tmp_path, profile=profile)
    run = rig.specimen.run
    run.fields["date_visited_from"] = FieldValue(state=ValueState.SUPPORTED, literal="2000-01-02",
        parsed="2000-01-02", layer="settled")
    run.fields["date_visited_to"] = FieldValue(state=ValueState.SUPPORTED, literal="2000-01-01",
        parsed="2000-01-01", layer="settled")
    reasons = step.scientific_reasons(run, step.work_states(run, profile, ()),
        mandatory=step.field_keys(profile), qualified=(), today=__import__("datetime").date(2026, 12, 3), allowed=())
    assert "date_order" in reasons
    assert "date_order" in policy.evaluate(run)
    assert "date_identified" not in run.fields


def test_derivations_cannot_fill_fields_missing_from_the_profile(tmp_path):
    rig = declared_rig(tmp_path)
    run = rig.specimen.run
    run.fields["date_visited_from"] = FieldValue(state=ValueState.SUPPORTED, literal="2000-01-01")
    run.fields["date_visited_to"] = FieldValue()
    assert derive.fill(run, eligible=["date_visited_to"], asset_id=rig.specimen.asset.id) == []
    assert run.fields["date_visited_to"].state == ValueState.UNKNOWN


def test_ordinary_lookup_skips_absent_taxon_on_declared_run(tmp_path):
    rig = declared_rig(tmp_path)
    run = rig.specimen.run
    run.completed_steps = [*run.completed_steps, "plan", "lookup_places"]
    # The ordinary scheduler can still select its historical lookup step.
    rig.workflow.adapters.lookup = lambda *args: pytest.fail("no taxon on this profile")
    rig.specimen = rig.repository.save(rig.principal, rig.specimen, rig.specimen.version, "lookup-ready", "lookup-ready")
    assert rig.workflow.next_step(rig.specimen.run) == "lookup"
    saved = rig.workflow.step(rig.principal, rig.specimen.id)
    assert "lookup" in saved.run.completed_steps
    assert saved.run.blocker is None and "taxon" not in saved.run.fields


def test_production_resolver_binds_profile_only_on_declared_path(tmp_path, monkeypatch):
    from specimen_digitization import model_gateway
    from specimen_digitization.application.collection_profiles import published_registry
    from specimen_digitization.field_research import experts

    class Gateway:
        def __init__(self, **kwargs):
            pass

        def route(self, route):
            pass

    monkeypatch.setenv("SPECIMEN_APPROVED_INFERENCE", "true")
    monkeypatch.setattr(model_gateway, "HuggingFaceModelGateway", Gateway)
    monkeypatch.setattr(experts, "make_resolver", lambda **kwargs: kwargs)
    profile = step.profile_of(declared_rig(tmp_path).specimen.run)
    result = step._production_resolver(None, profile, None)
    assert result["profile"] is profile and result["date_rules"] is profile.date_rules
    insect = step._production_resolver(None, published_registry().profiles[0], None)
    assert set(insect) == {"model_factory", "meter", "date_rules"}
