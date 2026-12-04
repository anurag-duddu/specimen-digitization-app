"""Resolve retained evidence bytes before any final disposition is persisted."""

import hashlib
import json

from PIL import Image

from .domain import Specimen
from .storage import BlobStore
from .region_pixels import crop_bound_of, region_png


class EvidenceIntegrityError(RuntimeError):
    """Retained evidence cannot currently substantiate the stored graph."""


# Google evidence: its stored record keeps exactly these (G26, rule 1.6).
GOOGLE = "google-maps-geocoding"
GOOGLE_KEPT = frozenset({"place_id", "outcome", "response_sha256"})


def verify_evidence(specimen: Specimen, blobs: BlobStore) -> None:
    """Check bytes and graph associations; missing storage is an operational block."""

    def require(condition):
        if not condition:
            raise EvidenceIntegrityError("evidence_integrity_failure")

    def read(ref, expected=None):
        require(bool(ref))
        data = blobs.get(ref)
        if expected is not None:
            require(hashlib.sha256(data).hexdigest() == expected)
        return data

    try:
        asset, run = specimen.asset, specimen.run
        original = read(asset.blob_ref, asset.sha256)
        if asset.view_derivative:
            view = asset.view_derivative
            require(view["original_sha256"] == asset.sha256)
            read(view["blob_ref"], view["derivative_sha256"])
        if run.segmentation:
            require(run.segmentation["input_sha256"] == asset.sha256)
            read(run.segmentation["blob_ref"], run.segmentation["sha256"])
        for metadata in [
            *run.phase_results.values(),
            *run.reading_metadata.values(),
            *run.reading_declarations,
            *run.disagreements,
            *run.authority_receipts.values(),
            *run.authority_results.values(),
        ]:
            read(metadata["blob_ref"], metadata["sha256"])
        for metadata in run.authority_results.values():
            result = json.loads(read(metadata["blob_ref"], metadata["sha256"]))
            if result.get("raw_ref") or result.get("response_sha256"):
                require(
                    bool(result.get("raw_ref")) and bool(result.get("response_sha256"))
                )
                read(result["raw_ref"], result["response_sha256"])
        if run.classification.get("raw_response_ref"):
            require(bool(run.classification_raw_sha256))
            read(run.classification["raw_response_ref"], run.classification_raw_sha256)
        if run.profile_snapshot:
            from .collection_profiles import CollectionProfile

            published = CollectionProfile.model_validate(run.profile_snapshot)
            require(published.state == "active")
            for name in (
                "id",
                "version",
                "schema_version",
                "mandatory_fields",
                "synthetic",
                "institutional_policy_approved",
                "semantics_confirmed",
            ):
                require(getattr(published, name) == getattr(run.profile, name))
            require(published.model_routes == run.profile.routes)
        require(len(original) == asset.size_bytes)
        from .source_pixels import source_image

        with source_image(asset, blobs) as image:
            image.load()
            require(image.size == (asset.width, asset.height))
            if not asset.processing_derivative:
                require(Image.MIME.get(image.format) == asset.media_type)
            else:
                require(
                    asset.processing_derivative["coordinate_space"] == asset.pixel_basis
                )
            regions = {region.id: region for region in run.regions}
            require(len(regions) == len(run.regions))
            input_hashes = {}
            for region in run.regions:
                require(region.asset_id == asset.id)
                require(region.x + region.width <= asset.width)
                require(region.y + region.height <= asset.height)
                crop = region_png(image, region, crop_bound_of(run))
                input_hashes[region.id] = hashlib.sha256(crop).hexdigest()
                if region.crop_ref:
                    require(read(region.crop_ref) == crop)
                if region.mask_ref:
                    read(region.mask_ref)
            observations = {o.id: o for o in run.observations}
            require(len(observations) == len(run.observations))
            for observation in run.observations:
                require(observation.region_id in regions)
                require(bool(observation.raw_sha256))
                read(observation.raw_ref, observation.raw_sha256)
                from .reading_declarations import effective_declarations

                effective_declarations(specimen, observation, blobs)
                expected_input = (
                    asset.sha256
                    if run.profile.synthetic
                    else input_hashes[observation.region_id]
                )
                require(observation.input_sha256 == expected_input)
                if observation.input_asset_id is not None:
                    require(observation.input_asset_id == asset.id)
                if observation.input_crop_ref is not None:
                    read(observation.input_crop_ref, observation.input_sha256)
            from .first_pass import g19_pick
            from .reading_units import UNITS, declared_profile_for_run, problems as unit_problems

            decisions = {d.region_id: d for d in run.first_pass_decisions}
            # A profile that declares its fields (collection_profiles.FieldSpec): a unit's advice
            # names only those fields, as the first pass checked it.
            declared = declared_profile_for_run(run)
            # A run's recorded path: a run the old first pass processed (removed in WP 1.8,
            # docs/execution/units/PLAN.md) keeps that path's checks below until it is moved
            # to the units path (workflow.move_to_units).
            units_path = run.first_pass_path == UNITS
            # Units path: decisions select no reading and give `uncertain` verdicts; the
            # transcripts' verdicts are `uncertain`.
            require(not units_path or all(
                d.selected_observation_id is None
                and all(difference.verdict == "uncertain" for difference in d.differences)
                for d in run.first_pass_decisions
            ))
            require(not units_path or all(
                difference.verdict == "uncertain"
                for transcript in run.transcripts
                for difference in transcript.differences
            ))
            held = {entry.label for entry in run.reading_units}
            require(len(held) == len(run.reading_units))
            from .first_pass import person_decided
            from .reading_units import PERSON

            for entry in run.reading_units:
                # Checked with `problems` against the entry's region's text source: on the units
                # path a person's transcript (first_pass.person_decided), keyed PERSON, else its
                # observations.
                require(entry.label in regions)
                transcript = next((t for t in run.transcripts if t.region_id == entry.label), None)
                texts = (
                    {PERSON: transcript.text}
                    if units_path and transcript is not None and person_decided(transcript)
                    else {
                        o.id: o.literal_text
                        for o in run.observations
                        if o.region_id == entry.label
                    }
                )
                require(not unit_problems(entry, texts, profile=declared))
            if units_path and "adjudicate" in run.completed_steps:
                # Once adjudicate has run: an entry for each region whose observations hold text.
                require(all(
                    region.id in held
                    for region in run.regions
                    if any(
                        o.literal_text.strip()
                        for o in run.observations
                        if o.region_id == region.id
                    )
                ))
            for transcript in run.transcripts:
                require(transcript.region_id in regions)
                # A region no reader read (every reader's attempts failed) keeps
                # a transcript with no text and no readings, and the queue
                # decision sends it to review. A transcript that holds text
                # must still trace to the readings it came from.
                require(
                    bool(transcript.observation_ids)
                    or not (transcript.resolved or transcript.text)
                )
                require(
                    all(
                        ident in observations
                        and observations[ident].region_id == transcript.region_id
                        for ident in transcript.observation_ids
                    )
                )
                call = transcript.first_pass_call
                if call is not None:
                    # The first pass's own call: its responses, its region and
                    # its input, the crop the readers saw (HARNESS.md section 4).
                    require(call.region_id == transcript.region_id)
                    read(call.raw_ref, call.raw_sha256)
                    require(
                        call.input_sha256
                        == (
                            asset.sha256
                            if run.profile.synthetic
                            else input_hashes[call.region_id]
                        )
                    )
                    if call.input_asset_id is not None:
                        require(call.input_asset_id == asset.id)
                    if call.input_crop_ref is not None:
                        read(call.input_crop_ref, call.input_sha256)
                if transcript.actor is None:
                    # A machine record, one no reviewer's decision has changed,
                    # holds its region's readings and decision (HARNESS.md 4).
                    literals = {
                        observations[ident].literal_text
                        for ident in transcript.observation_ids
                    }
                    require(transcript.text is None or transcript.text in literals)
                    selected = transcript.selected_observation_id
                    decision = decisions.get(transcript.region_id)
                    if decision is not None and units_path:
                        # Units path: the transcript is `first_pass` or `identical_readings` and
                        # holds the decision's call.
                        require(transcript.decision_kind in {"first_pass", "identical_readings"})
                        require(transcript.first_pass_call == decision.call)
                    elif decision is not None:
                        require(transcript.decision_kind == "first_pass")
                    if transcript.decision_kind == "first_pass":
                        require(decision is not None)
                        require(transcript.first_pass_call == decision.call)
                        require(selected == decision.selected_observation_id)
                        require(g19_pick(selected, transcript.differences) == selected)
                    if transcript.decision_kind in {"identical_readings", "first_pass"}:
                        if selected is None:
                            require(transcript.text is None)
                        else:
                            require(selected in transcript.observation_ids)
                            require(
                                transcript.text == observations[selected].literal_text
                            )
            for evidence in run.evidence:
                if evidence.asset_id is not None:
                    require(evidence.asset_id == asset.id)
                if evidence.region_id is not None:
                    require(evidence.region_id in regions)
                require(
                    all(
                        ident in observations
                        and observations[ident].region_id == evidence.region_id
                        for ident in evidence.observation_ids
                    )
                )
                if evidence.kind == "literal":
                    require(evidence.asset_id == asset.id)
                    require(bool(evidence.observation_ids))
                if evidence.raw_ref or evidence.digest:
                    require(bool(evidence.raw_ref) and bool(evidence.digest))
                    if evidence.source == GOOGLE:
                        # The stored record holds only what G26 lets us keep, and
                        # the digest is Google's full response's (DATA_CONTRACT.md
                        # 79-81), so the record must name that digest.
                        try:
                            kept = json.loads(read(evidence.raw_ref))
                        except ValueError:  # Not a record: corrupt evidence.
                            kept = None
                        require(isinstance(kept, dict) and set(kept) == GOOGLE_KEPT)
                        require(kept["response_sha256"] == evidence.digest)
                    else:
                        read(evidence.raw_ref, evidence.digest)
            for lookup in run.lookups:
                if (
                    lookup.raw_ref
                    or lookup.digest
                    or lookup.status.value in {"success", "ambiguous"}
                ):
                    require(bool(lookup.raw_ref) and bool(lookup.digest))
                    read(lookup.raw_ref, lookup.digest)
    except EvidenceIntegrityError:
        raise
    except Exception as exc:
        # Storage access errors and decode failures cannot become scientific outcomes.
        raise EvidenceIntegrityError("evidence_integrity_failure") from exc
