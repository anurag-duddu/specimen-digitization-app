"""No crop leaves for a reader larger than its provider accepts (2026-12-04).

23 of 223 collection photos ended `processing_blocked`: the crop a reader is sent
was an unscaled PNG of the whole region, up to 24.6 MB, and a provider refused it.
A new run pins a bound on the crop; within it a crop is byte for byte what it
was, beyond it the crop is scaled down. A run without the pin keeps the unscaled
crop, so the digests its observations recorded still match.

The pin and its numbers are written out here, not imported, so these tests fail
on the code before the bound by their assertions.
"""

import hashlib
import io
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from specimen_digitization.application import region_pixels
from specimen_digitization.application.domain import Asset, Region
from specimen_digitization.application.region_pixels import region_png
from specimen_digitization.application.storage import LocalBlobs
from specimen_digitization.application.workflow import crop_bytes

KEY = "reader_crop_bound"
# The first version, which runs begun before 2026-12-19 pinned (they keep it).
PIN_V1 = {
    "version": "reader-crop-bound-v1",
    "max_side": 3_072,
    "max_pixels": 8_000_000,
    "max_bytes": 8_000_000,
}
# The bound a new run pins: the first one and an aspect ratio of at most 32:1
# (test_reader_crop_aspect.py).
PIN = {**PIN_V1, "version": "reader-crop-bound-v2", "max_aspect": 32}


def legacy_png(image, region):
    """`region_png` as it was before the bound, copied from origin/main 016a357a."""
    crop = image.crop(
        (region.x, region.y, region.x + region.width, region.y + region.height)
    ).convert("RGB")
    transpose = {
        1: Image.Transpose.ROTATE_270,
        2: Image.Transpose.ROTATE_180,
        3: Image.Transpose.ROTATE_90,
    }.get(region.rotation_quarter_turns)
    if transpose is not None:
        crop = crop.transpose(transpose)
    output = io.BytesIO()
    crop.save(output, format="PNG")
    return output.getvalue()


def photo(width, height, *, noise=False):
    """A deterministic photo: a gradient with a grid, or incompressible noise."""
    if noise:
        seed = hashlib.sha256(b"reader-crop-bound").digest()
        data = hashlib.shake_256(seed).digest(width * height * 3)
        return Image.frombytes("RGB", (width, height), data)
    image = Image.linear_gradient("L").resize((width, height)).convert("RGB")
    draw = ImageDraw.Draw(image)
    for x in range(0, width, 97):
        draw.line([(x, 0), (x, height)], fill=(200, 30, 30))
    for y in range(0, height, 61):
        draw.line([(0, y), (width, y)], fill=(30, 30, 200))
    return image


def region(x, y, width, height, turns=0):
    return Region(asset_id="asset", x=x, y=y, width=width, height=height, order=0,
        rotation_quarter_turns=turns, method="test", version="1")


def specimen_with(tmp_path, image, dependencies):
    """A specimen whose stored photo is `image`, and its blob store."""
    blobs = LocalBlobs(tmp_path / "blobs")
    output = io.BytesIO()
    image.save(output, format="PNG")
    data = output.getvalue()
    asset = Asset(
        id="asset", sha256=hashlib.sha256(data).hexdigest(), blob_ref=blobs.put(data),
        media_type="image/png", size_bytes=len(data), width=image.width, height=image.height,
        filename="photo.png", uploader="tester",
    )
    return SimpleNamespace(asset=asset, run=SimpleNamespace(dependencies=dependencies)), blobs


def size_of(png):
    with Image.open(io.BytesIO(png)) as image:
        return image.size


# ---- a new run pins the bound -----------------------------------------------------------------


def test_a_production_run_pins_the_crop_bound():
    from specimen_digitization.application.domain import Profile, Run
    from specimen_digitization.application.production import ProductionAdapters

    run = Run(profile=Profile(first_pass_route="first-pass-glm"))
    pins = ProductionAdapters.pin_dependencies(SimpleNamespace(classifier=None), run)
    assert pins[KEY] == PIN


def test_a_run_pinned_before_the_bound_is_pinned_again_without_it():
    """Its pins stay the ones it stored, so its crops and every comparison with the
    stored pins (the evidence pilot's) are unchanged."""
    from specimen_digitization.application.domain import Profile, Run
    from specimen_digitization.application.production import ProductionAdapters
    from specimen_digitization.application.human_field_carry import KEY as CARRY_KEY

    adapters = SimpleNamespace(classifier=None)
    run = Run(profile=Profile(first_pass_route="first-pass-glm"))
    first = ProductionAdapters.pin_dependencies(adapters, run)
    # As the code before the bound stored them.
    run.dependencies = {key: value for key, value in first.items() if key != KEY}
    again = ProductionAdapters.pin_dependencies(adapters, run)
    assert KEY not in again and again == run.dependencies
    # A run pinned with the bound keeps it when it is pinned again (after classify).
    run.dependencies = dict(first)
    assert ProductionAdapters.pin_dependencies(adapters, run) == first
    # A new run that only carries a person's fields forward has no pins yet: it gets the bound.
    run.dependencies = {CARRY_KEY: {}}
    assert ProductionAdapters.pin_dependencies(adapters, run)[KEY] == PIN


def test_an_evidence_pilot_begun_before_the_bound_resumes(tmp_path, monkeypatch):
    from specimen_digitization.application.storage import digest
    from test_evidence_pilot import pilot

    repo, principal, subject, _launch, workflow, _calls = pilot(tmp_path, monkeypatch)
    begun = workflow.step(principal, subject.id)
    assert begun.run.dependencies[KEY] == PIN
    # The run as the code before the bound stored it: no bound, its marker over those pins.
    pins = {key: value for key, value in begun.run.dependencies.items()
        if key not in (KEY, "evidence_pilot")}
    marker = {**begun.run.dependencies["evidence_pilot"], "runtime_pins_sha256": digest(pins)}
    begun.run.dependencies = {**pins, "evidence_pilot": marker}
    repo.save(principal, begun, begun.version, "pinned-before-the-bound", digest(marker))
    resumed = workflow.step(principal, subject.id)
    assert resumed.run.blocker is None and KEY not in resumed.run.dependencies
    assert resumed.run.dependencies["evidence_pilot"] == marker


def test_an_evidence_pilot_begun_with_the_bound_resumes(tmp_path, monkeypatch):
    from test_evidence_pilot import pilot

    _repo, principal, subject, _launch, workflow, _calls = pilot(tmp_path, monkeypatch)
    workflow.step(principal, subject.id)
    resumed = workflow.step(principal, subject.id)
    assert resumed.run.blocker is None and resumed.run.dependencies[KEY] == PIN


def test_the_model_child_is_given_the_runs_crop_bound(tmp_path, monkeypatch):
    """The child cuts the crop it sends, so the bound must cross to it."""
    from specimen_digitization.application import model_runtime

    seen = {}

    def run_isolated(function, payload, *args, **kwargs):
        seen.update(payload)
        raise RuntimeError("stop here")

    monkeypatch.setattr(model_runtime, "run_isolated", run_isolated)
    monkeypatch.setattr(model_runtime, "model_trace_context", lambda *a, **k: {})
    monkeypatch.setattr(model_runtime, "tenant_ids", lambda specimen: {})
    monkeypatch.setattr(model_runtime, "declared_profile_for_run", lambda run: None)
    from specimen_digitization.application.domain import Profile, Run

    specimen, blobs = specimen_with(tmp_path, photo(40, 30), {})
    specimen.id = "specimen"
    specimen.run = Run(profile=Profile(), dependencies={"routes": {}, "prompts": {}, KEY: PIN, "other": 1})
    with pytest.raises(RuntimeError, match="stop here"):
        model_runtime.invoke_model(
            SimpleNamespace(blobs=blobs, model_effect=None), specimen, "transcribe",
            region=region(0, 0, 40, 30), route="handwriting-qwen",
        )
    assert seen["dependencies"] == {"routes": {}, "prompts": {}, KEY: PIN}


# ---- a crop within the bound is byte for byte what it was -------------------------------------


@pytest.mark.parametrize("turns", [0, 1, 2, 3])
@pytest.mark.parametrize(
    "box",
    [
        (10, 20, 900, 400),  # an insect slide's label
        (0, 0, 3_072, 2_000),  # exactly at the side bound
        (5, 5, 2_600, 3_072),  # just under 8 megapixels, at the side bound
        (0, 0, 1, 1),
    ],
)
def test_a_crop_within_the_bound_is_byte_for_byte_the_crop_before_the_bound(tmp_path, box, turns):
    image = photo(3_100, 3_100)
    label = region(*box, turns)
    before = legacy_png(image, label)
    assert len(before) <= PIN["max_bytes"]
    specimen, blobs = specimen_with(tmp_path, image, {KEY: PIN})
    # What a reader, the first pass and the second opinion are sent (crop_bytes), and what
    # the integrity check recomputes (region_png with the run's bound).
    assert crop_bytes(blobs, specimen, label) == before
    assert region_png(image, label, PIN) == before
    assert region_png(image, label) == before


def test_a_run_without_the_pin_keeps_its_unscaled_crop(tmp_path):
    """Every run started before the bound: the digests it recorded still match."""
    image = photo(4_752, 3_168)
    whole = region(0, 0, 4_752, 3_168)
    specimen, blobs = specimen_with(tmp_path, image, {"routes": {}})
    crop = crop_bytes(blobs, specimen, whole)
    assert crop == legacy_png(image, whole)
    assert size_of(crop) == (4_752, 3_168)


# ---- a crop beyond the bound is scaled down ----------------------------------------------------


@pytest.mark.parametrize(
    ("width", "height", "expected"),
    [
        # The whole frame of a 15 megapixel label photo (17 of the 23 blocked photos).
        (4_752, 3_168, (3_072, 2_048)),
        (3_168, 4_752, (2_048, 3_072)),
        # The wide crops Nemotron refused at 3.3 to 6.6 MB (five photos).
        (4_677, 1_056, (3_072, 694)),
        (3_774, 626, (3_072, 510)),
        # Nearly square: the pixel bound decides, under the side bound.
        (3_072, 3_000, (2_862, 2_795)),
    ],
)
def test_a_crop_beyond_the_bound_is_scaled_to_fit_it(tmp_path, width, height, expected):
    image = photo(width, height)
    label = region(0, 0, width, height)
    specimen, blobs = specimen_with(tmp_path, image, {KEY: PIN})
    crop = crop_bytes(blobs, specimen, label)
    scaled = size_of(crop)
    assert scaled == expected
    assert max(scaled) <= PIN["max_side"] and scaled[0] * scaled[1] <= PIN["max_pixels"]
    assert len(crop) <= PIN["max_bytes"]
    # The aspect ratio never grows (the short side is rounded up), so a crop a provider's
    # aspect limit accepts is not pushed over it.
    assert max(scaled) * min(width, height) <= min(scaled) * max(width, height)
    # The same crop every time: its digest is recorded and recomputed.
    assert crop_bytes(blobs, specimen, label) == crop


def test_a_crop_over_the_byte_bound_is_scaled_until_it_fits(tmp_path):
    """Within the side and pixel bounds, yet its PNG is over the byte bound (noise does
    not compress: about three bytes a pixel)."""
    image = photo(2_400, 2_000, noise=True)
    label = region(0, 0, 2_400, 2_000)
    assert len(legacy_png(image, label)) > PIN["max_bytes"]
    specimen, blobs = specimen_with(tmp_path, image, {KEY: PIN})
    crop = crop_bytes(blobs, specimen, label)
    width, height = size_of(crop)
    assert len(crop) <= PIN["max_bytes"]
    assert width < 2_400 and height < 2_000
    # Scaled no further than the bytes need: more than half the bound is used.
    assert len(crop) > PIN["max_bytes"] // 2
    assert abs(width * 2_000 - height * 2_400) <= 2_400
    assert crop_bytes(blobs, specimen, label) == crop


# ---- the photo's colour profile, which no scaling shrinks ----------------------------------------


def profile_bytes(length):
    """Bytes that do not compress, standing for a colour profile of that length."""
    return hashlib.shake_256(b"colour-profile").digest(length)


def jpeg_with_profile(image, profile):
    """The photo as an ordinary JPEG original carrying the profile, opened as intake keeps it."""
    output = io.BytesIO()
    image.save(output, format="JPEG", quality=90, icc_profile=profile)
    return Image.open(io.BytesIO(output.getvalue()))


def test_a_profile_larger_than_the_byte_bound_is_left_out_and_the_pixels_are_kept():
    """A JPEG under the upload limit can carry a profile over 8 MB. The crop still fits
    the bound, and its pixels are not scaled away to make room for the profile."""
    image = jpeg_with_profile(photo(900, 400), profile_bytes(9_000_000))
    label = region(0, 0, 900, 400)
    assert len(legacy_png(image, label)) > PIN["max_bytes"]
    crop = region_png(image, label, PIN)
    assert len(crop) <= PIN["max_bytes"]
    with Image.open(io.BytesIO(crop)) as sent:
        assert "icc_profile" not in sent.info
        assert sent.size == (900, 400) and sent.tobytes() == image.convert("RGB").tobytes()
    assert region_png(image, label, PIN) == crop
    # Without a bound the crop is what it was, profile and all.
    assert region_png(image, label) == legacy_png(image, label)


@pytest.mark.parametrize("length", [3_000, 1_000_000])
def test_a_profile_within_an_eighth_of_the_bound_stays_on_a_scaled_crop(length):
    """Counted against the byte bound: the pixels are scaled until both fit."""
    profile = profile_bytes(length)
    image = jpeg_with_profile(photo(2_400, 2_000, noise=True), profile)
    label = region(0, 0, 2_400, 2_000)
    assert len(legacy_png(image, label)) > PIN["max_bytes"]
    crop = region_png(image, label, PIN)
    assert PIN["max_bytes"] // 2 < len(crop) <= PIN["max_bytes"]
    with Image.open(io.BytesIO(crop)) as sent:
        assert sent.info["icc_profile"] == profile
        assert sent.width < 2_400 and abs(sent.width * 2_000 - sent.height * 2_400) <= 2_400


def test_a_crop_within_the_byte_bound_keeps_any_profile_byte_for_byte():
    image = jpeg_with_profile(photo(900, 400), profile_bytes(2_000_000))
    label = region(0, 0, 900, 400)
    crop = region_png(image, label, PIN)
    assert crop == legacy_png(image, label) and len(crop) <= PIN["max_bytes"]
    # The same profile on a crop over the bound is left out: it is over an eighth of it.
    noisy = jpeg_with_profile(photo(2_400, 2_000, noise=True), profile_bytes(2_000_000))
    scaled = region_png(noisy, region(0, 0, 2_400, 2_000), PIN)
    with Image.open(io.BytesIO(scaled)) as sent:
        assert "icc_profile" not in sent.info and len(scaled) <= PIN["max_bytes"]


def test_a_bound_no_crop_can_meet_is_refused_not_passed_over():
    """Only under a bound this code never pins (crop_bound_of refuses it for a run)."""
    with pytest.raises(ValueError, match="reader_crop_bound_unreachable"):
        region_png(photo(40, 30), region(0, 0, 40, 30), {**PIN, "max_bytes": 10})


@pytest.mark.parametrize("turns", [0, 1, 2, 3])
def test_a_point_of_the_region_keeps_its_place_in_the_scaled_crop(tmp_path, turns):
    """Scaling changes the crop's pixels only: a point at a fraction of the region is at
    the same fraction of the crop, in every rotation. (A region's geometry, which the app's
    overlays and the research requests use, is in the photo's pixels and is not the crop's.)"""
    width, height = 4_600, 3_000
    image = Image.new("RGB", (width + 200, height + 100), "white")
    draw = ImageDraw.Draw(image)
    origin = (120, 60)
    marks = {(255, 0, 0): (0.25, 0.20), (0, 160, 0): (0.70, 0.35), (0, 0, 255): (0.40, 0.85)}
    for colour, (fx, fy) in marks.items():
        cx, cy = origin[0] + fx * width, origin[1] + fy * height
        draw.rectangle([cx - 30, cy - 30, cx + 30, cy + 30], fill=colour)
    label = region(*origin, width, height, turns)
    specimen, blobs = specimen_with(tmp_path, image, {KEY: PIN})
    with Image.open(io.BytesIO(crop_bytes(blobs, specimen, label))) as crop:
        crop.load()
        assert max(crop.size) == PIN["max_side"]
        for colour, (fx, fy) in marks.items():
            # The fraction after `turns` clockwise quarter turns.
            rx, ry = [(fx, fy), (1 - fy, fx), (1 - fx, 1 - fy), (fy, 1 - fx)][turns]
            pixel = crop.getpixel((round(rx * crop.width), round(ry * crop.height)))
            assert all(abs(a - b) <= 8 for a, b in zip(pixel, colour)), (colour, pixel)


def test_the_scaled_pixels_are_the_same_on_every_platform():
    """The digest of a scaled crop is recorded by the reader and recomputed at finalize,
    possibly by another build: the scaled pixels (not the PNG stream, which the zlib build
    decides) are pinned here, from a photo built without any resampling."""
    image = photo(1_000, 400, noise=True)
    png = region_png(image, region(0, 0, 1_000, 400), {**PIN, "max_side": 512})
    with Image.open(io.BytesIO(png)) as crop:
        assert crop.size == (512, 205)
        digest = hashlib.sha256(crop.convert("RGB").tobytes()).hexdigest()
    assert "sha256:" + digest == SCALED_PIXELS


SCALED_PIXELS = "sha256:e06588093d1138bfdc0e9732cfd5e828cb707268e883e478ea7bd0003502b07a"  # pragma: allowlist secret (pixel digest)


# ---- the bound itself ---------------------------------------------------------------------------


def test_bounded_size_is_the_first_size_a_crop_is_encoded_at():
    assert region_pixels.bounded_size(4_752, 3_168, PIN) == (3_072, 2_048)
    assert region_pixels.bounded_size(4_752, 3_168, None) == (4_752, 3_168)
    assert region_pixels.bounded_size(900, 400, PIN) == (900, 400)
    # A strip longer than 40:1 keeps at least one pixel of height and its aspect or less.
    assert region_pixels.bounded_size(8_000, 2, PIN) == (3_072, 1)


@pytest.mark.parametrize(
    "pin",
    [
        "reader-crop-bound-v1",
        {**PIN, "version": "reader-crop-bound-v3"},
        # Each version's own keys: the first has no aspect, the second needs one.
        {**PIN_V1, "max_aspect": 32},
        {key: value for key, value in PIN.items() if key != "max_aspect"},
        {**PIN, "max_aspect": 40},
        # A version that is not a string is refused the same way, not with a TypeError.
        {**PIN, "version": []},
        {**PIN, "version": {}},
        {**PIN, "version": None},
        {**PIN, "max_side": 0},
        # The version's own numbers, no others.
        {**PIN, "max_side": 512},
        {**PIN, "max_bytes": 7_999_999},
        {**PIN, "max_pixels": 8_000_000.5},
        {**PIN, "max_side": float("nan")},
        {**PIN, "max_bytes": "8000000"},
        {**PIN, "max_pixels": True},
        {key: value for key, value in PIN.items() if key != "max_bytes"},
        {**PIN, "extra": 1},
    ],
)
def test_a_pin_that_is_not_a_known_bound_is_refused(tmp_path, pin):
    specimen, blobs = specimen_with(tmp_path, photo(40, 30), {KEY: pin})
    with pytest.raises(ValueError, match="reader_crop_bound_invalid"):
        crop_bytes(blobs, specimen, region(0, 0, 40, 30))


def test_the_pin_read_back_from_the_production_store_is_the_same_bound(tmp_path):
    """SQL Connect's Struct transport returns a document's whole numbers as doubles
    (3072.0). The pin is still the run's bound, and the crop is the same bytes."""
    from google.protobuf import json_format
    from google.protobuf.struct_pb2 import Struct

    stored = json_format.MessageToDict(json_format.ParseDict({KEY: PIN}, Struct()))
    assert type(stored[KEY]["max_side"]) is float
    image, label = photo(4_752, 3_168), region(0, 0, 4_752, 3_168)
    transported, blobs = specimen_with(tmp_path, image, stored)
    exact, _ = specimen_with(tmp_path, image, {KEY: PIN})
    bound = region_pixels.crop_bound_of(transported.run)
    assert bound == PIN and all(type(bound[key]) is int for key in ("max_side", "max_pixels", "max_bytes"))
    crop = crop_bytes(blobs, transported, label)
    assert crop == crop_bytes(blobs, exact, label) and size_of(crop) == (3_072, 2_048)
    # The byte loop's integer arithmetic too (a noise crop over the byte bound).
    noisy = photo(2_400, 2_000, noise=True)
    transported, blobs = specimen_with(tmp_path, noisy, stored)
    assert len(crop_bytes(blobs, transported, region(0, 0, 2_400, 2_000))) <= PIN["max_bytes"]


def test_a_run_pinned_through_the_production_store_is_pinned_again_with_the_bound():
    from google.protobuf import json_format
    from google.protobuf.struct_pb2 import Struct

    from specimen_digitization.application.domain import Profile, Run
    from specimen_digitization.application.production import ProductionAdapters
    from specimen_digitization.application.storage import digest

    adapters = SimpleNamespace(classifier=None)
    run = Run(profile=Profile(first_pass_route="first-pass-glm"))
    first = ProductionAdapters.pin_dependencies(adapters, run)
    run.dependencies = json_format.MessageToDict(json_format.ParseDict(first, Struct()))
    again = ProductionAdapters.pin_dependencies(adapters, run)
    assert again[KEY] == PIN and digest(again) == digest(run.dependencies) == digest(first)


# ---- the integrity check follows the run's pin -------------------------------------------------


def stored_specimen_with_wide_photo(tmp_path):
    """A finalized local specimen whose photo and one region are replaced by a 4,000 by
    1,200 photo read whole, with production crop hashing (as test_evidence_integrity does)."""
    from fastapi.testclient import TestClient

    from specimen_digitization.application.api import local_app
    from specimen_digitization.application.domain import Scope
    from test_application import TOKEN, intake

    app = local_app(tmp_path, TOKEN)
    with TestClient(app) as http:
        row = intake(http)
    specimen = app.state.workflow.repository.get(
        Scope(organization_id=row["organization_id"], collection_id=row["collection_id"]),
        row["specimen_id"],
    )
    blobs = LocalBlobs(tmp_path / "blobs")
    image = photo(4_000, 1_200)
    output = io.BytesIO()
    image.save(output, format="PNG")
    data = output.getvalue()
    asset, run = specimen.asset, specimen.run
    asset.sha256, asset.blob_ref = hashlib.sha256(data).hexdigest(), blobs.put(data)
    asset.media_type, asset.size_bytes, asset.width, asset.height = "image/png", len(data), 4_000, 1_200
    asset.view_derivative = None
    if run.segmentation:
        run.segmentation["input_sha256"] = asset.sha256
    run.profile.synthetic = False
    run.profile_snapshot = {}
    assert len(run.regions) == 1
    whole = run.regions[0]
    whole.x, whole.y, whole.width, whole.height = 0, 0, 4_000, 1_200
    return specimen, blobs, image, whole


def record_inputs(specimen, digest):
    for observation in specimen.run.observations:
        observation.input_sha256 = digest
    for decision in specimen.run.first_pass_decisions:
        decision.call.input_sha256 = digest
    for transcript in specimen.run.transcripts:
        if transcript.first_pass_call is not None:
            transcript.first_pass_call.input_sha256 = digest


def test_the_integrity_check_recomputes_the_crop_under_the_runs_pin(tmp_path):
    from specimen_digitization.application.integrity import EvidenceIntegrityError, verify_evidence

    specimen, blobs, image, whole = stored_specimen_with_wide_photo(tmp_path)
    unscaled = hashlib.sha256(legacy_png(image, whole)).hexdigest()
    # A run with the pin: its readers recorded the scaled crop, and that is what verifies.
    specimen.run.dependencies[KEY] = PIN
    scaled = crop_bytes(blobs, specimen, whole)
    assert size_of(scaled) == (3_072, 922)
    record_inputs(specimen, hashlib.sha256(scaled).hexdigest())
    verify_evidence(specimen, blobs)
    record_inputs(specimen, unscaled)
    with pytest.raises(EvidenceIntegrityError):
        verify_evidence(specimen, blobs)
    # A run without it (started before the bound): the unscaled crop it recorded verifies.
    del specimen.run.dependencies[KEY]
    verify_evidence(specimen, blobs)
    record_inputs(specimen, hashlib.sha256(scaled).hexdigest())
    with pytest.raises(EvidenceIntegrityError):
        verify_evidence(specimen, blobs)


def test_the_second_opinion_is_given_the_bounded_crops(tmp_path, monkeypatch):
    """`second_opinion_step.run_step` cuts the crops its request shows with the run's bound."""
    from specimen_digitization.application import second_opinion_step
    from specimen_digitization.field_research import second_opinion

    specimen, blobs, image, whole = stored_specimen_with_wide_photo(tmp_path)
    specimen.run.dependencies[KEY] = PIN
    seen = {}

    class Stop(BaseException):
        """Ends the step where the request would be sent (run_step catches Exception)."""

    def obtain(run, *, crops, **kwargs):
        seen.update(crops())
        raise Stop

    from datetime import datetime, timezone

    monkeypatch.setattr(second_opinion, "obtain", obtain)
    monkeypatch.setattr(second_opinion, "due", lambda run: True)
    monkeypatch.setattr(second_opinion, "open_intent", lambda run: False)
    monkeypatch.setattr(second_opinion, "route_price", lambda run: None)
    monkeypatch.setattr(second_opinion_step, "_refusal", lambda *a, **k: None)
    monkeypatch.setattr(second_opinion_step, "headroom", lambda specimen: 10**9)
    monkeypatch.setattr(second_opinion_step, "_reserve", lambda *a, **k: (None, None))
    monkeypatch.setattr(second_opinion_step, "_save_intent", lambda workflow, principal, specimen, revision: specimen)
    runner = SimpleNamespace(model_factory=None, meter_factory=None)
    workflow = SimpleNamespace(blobs=blobs, clock=lambda: datetime.now(timezone.utc), monotonic=lambda: 0.0,
        repository=None, second_opinion=runner)
    with pytest.raises(Stop):
        second_opinion_step.run_step(workflow, None, specimen, specimen.version)
    assert set(seen) == {whole.id}
    assert seen[whole.id] == crop_bytes(blobs, specimen, whole)
    assert size_of(seen[whole.id]) == (3_072, 922)
