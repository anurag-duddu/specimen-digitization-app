"""No crop leaves for a reader or a first pass longer than 32 times its width (2026-12-19).

Insects specimen 48a71d53-0ec2-50ff-af47-958c302122e5 ended `processing_blocked`
with `model_request_rejected`: its segmentation region 5f26ca51 is 467 by 10 px,
and Baseten (handwriting-nemotron and first-pass-glm) answered HTTP 400
"media_aspect_ratio_limit: Media aspect ratio exceeds 40:1". A probe the same day
refused 467 by 10 and 10 by 467 and accepted 467 by 12, 400 by 10 and 2,400 by 60.

A new run pins the second version of the crop bound, which pads such a crop with
white on its short side, centred, so every reader is sent all of the region's own
pixels. A run that pinned the first version keeps it and its crops.

The numbers are written out here, not imported, so these tests fail on the code
before the change by their assertions.
"""

import io
from types import SimpleNamespace

import pytest
from PIL import Image

from specimen_digitization.application.workflow import crop_bytes
from test_reader_crop_bound import KEY, PIN_V1, photo, region, size_of, specimen_with

# The production record's region, and the provider's refusal threshold.
SLIVER = (467, 10)
PROVIDER_LIMIT = 40


def new_run_pins():
    from specimen_digitization.application.domain import Profile, Run
    from specimen_digitization.application.production import ProductionAdapters

    run = Run(profile=Profile(first_pass_route="first-pass-glm"))
    return ProductionAdapters.pin_dependencies(SimpleNamespace(classifier=None), run)


def aspect(size):
    return max(size) / min(size)


def pixels(png):
    with Image.open(io.BytesIO(png)) as image:
        return image.convert("RGB")


@pytest.mark.parametrize("turns", [0, 1, 2, 3])
def test_a_new_runs_crop_of_a_467_by_10_region_is_within_the_providers_aspect(tmp_path, turns):
    image = photo(600, 200)
    specimen, blobs = specimen_with(tmp_path, image, {KEY: new_run_pins()[KEY]})
    crop = crop_bytes(blobs, specimen, region(50, 80, *SLIVER, turns))
    size = size_of(crop)
    assert aspect(size) <= PROVIDER_LIMIT
    # Padded to 32:1 (467 / 32 rounded up is 15), never scaled: the long side is the region's.
    assert size == ((467, 15) if turns % 2 == 0 else (15, 467))


def test_the_padding_is_white_and_the_regions_own_pixels_are_kept_centred(tmp_path):
    image = photo(600, 200)
    specimen, blobs = specimen_with(tmp_path, image, {KEY: new_run_pins()[KEY]})
    padded = pixels(crop_bytes(blobs, specimen, region(50, 80, *SLIVER)))
    unpadded = pixels(crop_bytes(blobs, SimpleNamespace(asset=specimen.asset,
        run=SimpleNamespace(dependencies={KEY: PIN_V1})), region(50, 80, *SLIVER)))
    assert unpadded.size == SLIVER
    # Centred: (15 - 10) // 2 = 2 white rows above the region's 10 rows, 3 below.
    top = (15 - 10) // 2
    assert padded.crop((0, top, 467, top + 10)).tobytes() == unpadded.tobytes()
    for row in [*range(top), *range(top + 10, 15)]:
        assert set(padded.crop((0, row, 467, row + 1)).getdata()) == {(255, 255, 255)}


def test_a_long_strip_is_scaled_to_the_side_bound_then_padded(tmp_path):
    specimen, blobs = specimen_with(tmp_path, photo(8_000, 20), {KEY: new_run_pins()[KEY]})
    size = size_of(crop_bytes(blobs, specimen, region(0, 9, 8_000, 2)))
    assert size == (3_072, 96)


def test_a_crop_within_32_to_1_is_byte_for_byte_the_first_versions(tmp_path):
    image = photo(600, 200)
    new, blobs = specimen_with(tmp_path, image, {KEY: new_run_pins()[KEY]})
    old, _ = specimen_with(tmp_path, image, {KEY: PIN_V1})
    for label in (region(0, 0, 600, 200), region(10, 10, 320, 10), region(5, 5, 94, 174, 1)):
        assert crop_bytes(blobs, new, label) == crop_bytes(blobs, old, label)


def test_a_run_pinned_under_the_first_version_keeps_it_and_its_crops(tmp_path):
    """Pinned again (after classify, or after this code ships mid-run), it keeps the
    first version, so the digests its readings recorded still match."""
    from specimen_digitization.application.domain import Profile, Run
    from specimen_digitization.application.production import ProductionAdapters

    adapters = SimpleNamespace(classifier=None)
    run = Run(profile=Profile(first_pass_route="first-pass-glm"))
    run.dependencies = {**ProductionAdapters.pin_dependencies(adapters, run), KEY: dict(PIN_V1)}
    again = ProductionAdapters.pin_dependencies(adapters, run)
    assert again[KEY] == PIN_V1 and again == run.dependencies
    specimen, blobs = specimen_with(tmp_path, photo(600, 200), {KEY: again[KEY]})
    assert size_of(crop_bytes(blobs, specimen, region(50, 80, *SLIVER))) == SLIVER
