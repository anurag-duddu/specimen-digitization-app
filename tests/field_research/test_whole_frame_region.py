"""A label photo in which the label finder separates no label is read whole and held.

Measured on the paid baseline of 2026-12-03 (27 photos of the nine new collections on main): 6
photos got no region at all, so no reader ran. In each the label fills the frame (cloth tape, a
tag close-up, two cards edge to edge) and SAM's "label" prompt has nothing to separate it from.
Under the rule the nine profiles pin (`CoverageRule.no_region`), the whole photo is the one
region: the readers read it, the coverage stays unconfirmed and the record is held with a code
of its own. An insect run keeps what it had: no region, no reading.
"""

import hashlib
import json
import sys

import pytest
import test_step as rig_module
from test_declared_profile_step import script_for
from test_second_opinion import Opinion
from test_step import build_rig, make_specimen, mounted, resolved

from specimen_digitization.application import label_coverage
from specimen_digitization.application.collection_profiles import (
    CollectionProfile,
    CoverageRule,
    preview_registry,
    published_registry,
)
from specimen_digitization.application.domain import Disposition, Region, ValueState
from specimen_digitization.application.label_coverage import (
    WHOLE_FRAME,
    WHOLE_FRAME_REASON,
    check_run,
    whole_frame_region,
)
from specimen_digitization.application.region_pixels import region_png
from specimen_digitization.application.storage import LocalBlobs
from specimen_digitization.field_research import second_opinion, step

USES_SECOND_OPINION = True

PUBLISHED = published_registry(environ={})
PREVIEW = preview_registry(PUBLISHED)
DECLARED = {profile.id: profile for profile in PREVIEW.profiles if profile.declares_fields}
INSECTS = [profile for profile in PUBLISHED.profiles if not profile.declares_fields]
NAME = "Aus bus Smith"


def no_region_found(blobs, profile=None):
    """A run as the segment step holds it when SAM's valid answer has no region."""
    specimen = make_specimen(blobs) if profile is None else make_specimen(blobs, profile=profile)
    run = specimen.run
    run.regions, run.observations = [], []
    answer = {"cross_check": {"concept": "text", "detections": []}}
    raw = json.dumps(answer, sort_keys=True).encode()
    run.segmentation = dict(answer, validation="valid", input_sha256=specimen.asset.sha256,
        blob_ref=blobs.put(raw), sha256=hashlib.sha256(raw).hexdigest())
    run.coverage_confirmed = False
    return specimen


def test_the_nine_profiles_pin_the_rule_and_the_insect_profiles_cannot():
    assert len(DECLARED) == 9 and INSECTS
    for profile in DECLARED.values():
        assert profile.segmentation_settings.coverage.no_region == "whole_frame_held"
    for profile in INSECTS:
        rule = profile.segmentation_settings.coverage
        assert rule.no_region is None and "no_region" not in rule.model_dump(mode="json")
        raw = profile.model_dump(mode="json")
        raw["segmentation_settings"]["coverage"]["no_region"] = "whole_frame_held"
        with pytest.raises(ValueError, match="only a profile that declares its fields"):
            CollectionProfile.model_validate(raw)
    with pytest.raises(ValueError):
        CoverageRule.model_validate(dict(INSECTS[0].segmentation_settings.coverage.model_dump(), no_region="confirm"))


@pytest.mark.parametrize("profile_id", sorted(DECLARED))
def test_no_region_found_makes_the_whole_photo_the_one_region_and_holds(tmp_path, profile_id):
    specimen = no_region_found(LocalBlobs(tmp_path / "blobs"), DECLARED[profile_id])
    check_run(specimen)
    run, asset = specimen.run, specimen.asset

    [region] = run.regions
    assert (region.x, region.y, region.width, region.height) == (0, 0, asset.width, asset.height)
    assert (region.asset_id, region.method, region.order) == (asset.id, WHOLE_FRAME, 0)
    assert region.crop_ref is None and region.mask_ref is None
    # The readers' pixels are the photo's own (workflow.crop_bytes cuts them at read time).
    from PIL import Image
    import io

    image = Image.open(io.BytesIO(LocalBlobs(tmp_path / "blobs").get(asset.blob_ref)))
    assert Image.open(io.BytesIO(region_png(image, region))).size == (asset.width, asset.height)
    assert run.coverage_confirmed is False
    assert run.coverage_check["outcome"] == "unconfirmed"
    assert run.coverage_check["reason_codes"] == ["label_coverage_unconfirmed", WHOLE_FRAME_REASON]
    assert run.coverage_check["region_count"] == 1

    # A repeated segment step (the adapter answers with no region again) makes the same region.
    first = region.model_dump(mode="json")
    run.regions = []
    check_run(specimen)
    assert [r.model_dump(mode="json") for r in run.regions] == [first]


@pytest.mark.parametrize("index", range(len(INSECTS)))
def test_an_insect_run_with_no_region_stays_unread_as_before(tmp_path, index):
    specimen = no_region_found(LocalBlobs(tmp_path / "blobs"), INSECTS[index])
    check_run(specimen)
    run = specimen.run
    assert run.regions == [] and run.coverage_confirmed is False
    assert run.coverage_check["reason_codes"] == [
        "label_coverage_unconfirmed", "zero_regions", "label_region_count_out_of_range"]
    # The run's extra reason is read from the check's record alone (step.scientific_reasons).
    assert not label_coverage.whole_frame_read(run)


def test_the_rule_adds_nothing_when_the_finder_found_a_label_or_its_answer_was_not_valid(tmp_path):
    profile = DECLARED["zoology_fishes_labels"]
    rule = profile.segmentation_settings.coverage
    blobs = LocalBlobs(tmp_path / "blobs")

    found = make_specimen(blobs, profile=profile)
    found.run.segmentation = {"validation": "valid", "cross_check": {"concept": "text", "detections": []}}
    assert whole_frame_region(rule, found) is None
    check_run(found)
    assert [r.method for r in found.run.regions] == ["synthetic_fixture_region"]
    assert found.run.coverage_confirmed is True and found.run.coverage_check["reason_codes"] == []

    invalid = no_region_found(blobs, profile)
    invalid.run.segmentation["validation"] = "malformed"
    assert whole_frame_region(rule, invalid) is None
    unanswered = no_region_found(blobs, profile)
    unanswered.run.segmentation = {}
    assert whole_frame_region(rule, unanswered) is None


def read_whole(monkeypatch):
    """The rig's specimen as the segment step leaves a photo with no region found: its one
    region (the rig's is the whole 100 x 100 photo already) made by the check, read by both
    readers."""
    original = rig_module.make_specimen

    def make(blobs, text=rig_module.TEXT, other=None, *, profile=None):
        specimen = original(blobs, text, other, profile=profile)
        run = specimen.run
        [fixture] = run.regions
        empty = no_region_found(blobs, profile)
        run.segmentation, run.regions, run.coverage_confirmed = empty.run.segmentation, [], False
        check_run(specimen)
        [whole] = run.regions
        assert (whole.x, whole.y, whole.width, whole.height) == (
            fixture.x, fixture.y, fixture.width, fixture.height)
        # The readers read the region the check made.
        for observation in run.observations:
            observation.region_id, observation.input_crop_ref = whole.id, None
        run.completed_steps = [name.replace(fixture.id, whole.id) for name in run.completed_steps]
        return specimen

    monkeypatch.setattr(sys.modules[rig_module.__name__], "make_specimen", make)


@pytest.mark.parametrize("profile_id", sorted(DECLARED))
def test_a_photo_read_whole_settles_its_fields_and_is_held_with_its_own_code(tmp_path, monkeypatch, profile_id):
    """Through the workflow's own steps: the catalogue number and the name settle as on any
    label, and the record waits for a person for one countable reason."""
    read_whole(monkeypatch)
    profile = DECLARED[profile_id]
    rule = profile.catalogue_number
    key, digits = rule.field, "1234567"[: rule.min_digits]
    number = f"{rule.prefixes[0]} {digits}" if rule.prefixes else digits
    candidates = [(field, reading, literal, literal)
        for field, literal in ((key, number), ("name", NAME)) for reading in ("1A", "1B")]
    rig = build_rig(tmp_path, f"{number}\n{NAME}", candidates=candidates, profile=profile)
    mounted(rig, script_for(rig, **{key: resolved(number), "name": resolved(NAME)}))
    opinion = Opinion({spec.key: {"value": NAME if spec.key == "name" else None, "evidence": "L1"}
        for spec in profile.fields if spec.kind != "identifier"})
    rig.workflow.second_opinion = second_opinion.SecondOpinionStep(model_factory=opinion.factory)
    saved = rig.workflow.step(rig.principal, rig.specimen.id)
    while saved.run.stage not in {"finalized", "processing_blocked", "retry_scheduled"}:
        saved = rig.workflow.step(rig.principal, rig.specimen.id)
    run = saved.run

    assert (run.stage, run.blocker) == ("finalized", None)
    assert [region.method for region in run.regions] == [WHOLE_FRAME]
    assert (run.fields[key].state, run.fields[key].literal) == (ValueState.SUPPORTED, number)
    assert (run.fields["name"].state, run.fields["name"].literal) == (ValueState.SUPPORTED, NAME)
    assert run.disposition == Disposition.REVIEW
    assert run.reasons == ["label_coverage_unconfirmed", WHOLE_FRAME_REASON]
    assert label_coverage.whole_frame_read(run)


def test_the_whole_frame_code_holds_a_record_on_its_own():
    """split_reasons holds every code it does not know as a field's doubt (fail closed)."""
    profile = DECLARED["zoology_birds_labels"]
    run = type("Run", (), {"fields": {}, "label_language_handling": {}, "profile_snapshot": profile.model_dump(mode="json")})()
    holds, open_ = step.split_reasons(run, [WHOLE_FRAME_REASON], mandatory=profile.mandatory_fields)
    assert (holds, open_) == ([WHOLE_FRAME_REASON], [])


def test_a_region_is_a_plain_region_record():
    region = Region(asset_id="a", x=0, y=0, width=10, height=10, order=0, method=WHOLE_FRAME,
        version=label_coverage.VERSION)
    assert Region.model_validate(region.model_dump(mode="json")) == region


class NoLabelFound(rig_module.SeeingFirstPass):
    """The label finder's valid answer with no region, as production's adapter stores it."""

    def segment(self, specimen):
        specimen.run.segmentation = no_region_found(self.blobs, None).run.segmentation | {
            "input_sha256": specimen.asset.sha256}
        return []


@pytest.mark.parametrize("profile_id", ("zoology_fishes_labels", "geology_fossil_invertebrates_labels"))
def test_the_workflows_segment_step_hands_the_whole_photo_to_every_reader(tmp_path, profile_id):
    """The real segment step: the adapter answers with no region, and the next steps are one
    reading of the whole photo per reader route."""
    from datetime import datetime, timezone

    from specimen_digitization.application.storage import SQLiteRepository
    from specimen_digitization.application.workflow import Workflow

    profile = DECLARED[profile_id]
    blobs = LocalBlobs(tmp_path / "blobs")
    specimen = make_specimen(blobs, profile=profile)
    run = specimen.run
    run.regions, run.observations, run.coverage_confirmed = [], [], False
    run.completed_steps = ["pin_dependencies", "classify", "quality_check"]
    # The published stage reservations, so the segment step can reserve (test_step.build_rig).
    run.profile.execution = run.profile.execution.model_copy(update={
        "stage_cost_reservations": profile.processing.stage_cost_micros})
    repository = SQLiteRepository(tmp_path / "records.sqlite")
    principal = rig_module.worker_principal()
    workflow = Workflow(repository, blobs, NoLabelFound(blobs, rig_module.TEXT),
        clock=lambda: datetime(2026, 12, 3, 12, tzinfo=timezone.utc))
    created = repository.create(principal, specimen, "intake", "intake")
    assert workflow.next_step(created.run) == "segment"

    segmented = workflow.step(principal, created.id).run
    assert segmented.blocker is None
    [region] = segmented.regions
    assert region.method == WHOLE_FRAME
    assert (region.width, region.height) == (created.asset.width, created.asset.height)
    assert segmented.coverage_check["reason_codes"] == ["label_coverage_unconfirmed", WHOLE_FRAME_REASON]
    assert workflow.next_step(segmented) == f"transcribe:{region.id}:{profile.model_routes[0]}"
