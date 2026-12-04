"""SAM is sent the canonical pixels: a codec-decoded original as its derivative, others unchanged."""

import hashlib

import pytest

from specimen_digitization.application.collection_profiles import SegmentationSettings
from specimen_digitization.application.sam3_effect import canonical_sha256
from specimen_digitization.application.storage import LocalBlobs

from test_lane_sam_client import lane_specimen
from test_sam3_response_binding import expected_binding

# canonical_sha256 of the request both transports build for the fixed PNG specimen below, computed on the
# code before this change (d195250d): an ordinary insect run must send SAM exactly the same request.
ORDINARY_REQUEST_SHA256 = "7ef50000f12f31097db0fa8964a8a7dca0f1a1326ed737f9763c8c8080dc1186"  # pragma: allowlist secret


class Sent(Exception):
    pass


def fixed(derivative=None):
    specimen = lane_specimen()
    return specimen.model_copy(update={
        "id": "specimen-fixed",
        "run": specimen.run.model_copy(update={"id": "run-fixed"}),
        "asset": specimen.asset.model_copy(update={"id": "asset-fixed", "processing_derivative": derivative}),
    })


def heic_specimen():
    canonical = b"canonical png pixels"
    digest = hashlib.sha256(canonical).hexdigest()
    specimen = fixed()
    derivative = {"blob_ref": digest + ":9", "derivative_sha256": digest,
                  "original_sha256": specimen.asset.sha256, "coordinate_space": "canonical"}
    asset = specimen.asset.model_copy(update={"media_type": "image/heic", "filename": "label.heic",
                                              "processing_derivative": derivative})
    return specimen.model_copy(update={"asset": asset}), derivative


def sent_requests(monkeypatch, tmp_path, specimen):
    """The request each SAM transport would send, captured before any network call."""
    import specimen_digitization.application.bounded_effect as bounded
    from specimen_digitization.application import production

    captured = []

    def capture(_effect, payload, *_args, **_kwargs):
        captured.append(payload["request"])
        raise Sent

    monkeypatch.setattr(bounded, "run_isolated", capture)
    per_run = production.Sam3Service("https://sam.run.app", LocalBlobs(tmp_path), effect=lambda payload: b"")
    with pytest.raises(Sent):
        per_run.segment_per_run(specimen)
    pinned = production.Sam3Service("https://sam.run.app", LocalBlobs(tmp_path), effect=lambda payload: b"",
                                    expected=expected_binding({"sha256": captured[0]["sha256"]}))
    with pytest.raises(Sent):
        pinned._segment_with_settings(specimen, SegmentationSettings(prompt="label"))
    return captured


def test_a_heic_asset_reaches_sam_as_its_decoded_derivative_in_both_transports(monkeypatch, tmp_path):
    specimen, derivative = heic_specimen()
    requests = sent_requests(monkeypatch, tmp_path, specimen)
    assert len(requests) == 2
    for request in requests:
        assert (request["blob_ref"], request["sha256"]) == (derivative["blob_ref"], derivative["derivative_sha256"])
        assert (request["width"], request["height"]) == (specimen.asset.width, specimen.asset.height)
        assert specimen.asset.blob_ref not in request.values()


def test_an_ordinary_insect_run_sends_sam_the_same_request_as_before(monkeypatch, tmp_path):
    specimen = fixed()
    per_run, pinned = sent_requests(monkeypatch, tmp_path, specimen)
    assert (per_run["blob_ref"], per_run["sha256"]) == (specimen.asset.blob_ref, specimen.asset.sha256)
    assert canonical_sha256(per_run) == canonical_sha256(pinned) == ORDINARY_REQUEST_SHA256


def test_the_pinned_pilot_transport_refuses_a_derivative_against_its_original_binding(monkeypatch, tmp_path):
    """A frozen pilot binding names the original source, so a decoded HEIC fails closed before any call."""
    import specimen_digitization.application.bounded_effect as bounded
    from specimen_digitization.application import production
    from specimen_digitization.application.workflow import OperationalBlock

    specimen, _derivative = heic_specimen()
    monkeypatch.setattr(bounded, "run_isolated", lambda *_a, **_k: pytest.fail("No SAM call"))
    pinned = production.Sam3Service("https://sam.run.app", LocalBlobs(tmp_path), effect=lambda payload: b"",
                                    expected=expected_binding({"sha256": specimen.asset.sha256}))
    with pytest.raises(OperationalBlock, match="sam3_provenance_configuration_invalid"):
        pinned._segment_with_settings(specimen, SegmentationSettings(prompt="label"))
