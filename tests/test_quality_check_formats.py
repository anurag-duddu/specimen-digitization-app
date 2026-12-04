"""quality_check on an original without a processing derivative, under a profile's input formats.

A profile may list formats that only reach the pipeline through a processing derivative (HEIC, MPO). They must
not break the check of a JPEG, PNG or TIFF original, and a format the profile does not list stays refused.
"""

import hashlib
import io
from types import SimpleNamespace
from typing import get_args

import pytest
from PIL import Image, ImageDraw

from specimen_digitization.application.collection_runtime import quality_check
from specimen_digitization.application.storage import LocalBlobs


def photo(fmt):
    image = Image.new("RGB", (640, 480), "white")
    draw = ImageDraw.Draw(image)
    for i in range(0, 640, 16):
        draw.line((i, 0, 640 - i, 480), fill=(i % 256, 40, 200 - i % 200), width=3)
        draw.rectangle((i, i % 480, i + 8, i % 480 + 8), fill="black")
    out = io.BytesIO()
    image.save(out, fmt)
    return out.getvalue()


def check(tmp_path, data, formats):
    blobs = LocalBlobs(tmp_path)
    snapshot = {} if formats is None else {"allowed_input_formats": list(formats)}
    specimen = SimpleNamespace(
        run=SimpleNamespace(profile_snapshot=snapshot),
        asset=SimpleNamespace(processing_derivative=None, blob_ref=blobs.put(data),
                              sha256=hashlib.sha256(data).hexdigest(), quality_diagnostics=None),
    )
    return quality_check(specimen, blobs), specimen.asset.quality_diagnostics


@pytest.mark.parametrize("fmt,formats", [("JPEG", ("JPEG", "PNG", "HEIC")), ("PNG", ("JPEG", "PNG", "HEIC")),
                                         ("JPEG", ("JPEG", "PNG", "HEIC", "MPO")), ("PNG", ("JPEG", "PNG", "MPO")),
                                         ("JPEG", ("HEIC", "JPEG"))])
def test_listed_direct_format_passes_beside_derivative_only_formats(tmp_path, fmt, formats):
    result, diagnostics = check(tmp_path, photo(fmt), formats)
    assert result is None, diagnostics
    assert diagnostics["status"] == "valid" and diagnostics["format"] == fmt


@pytest.mark.parametrize("fmt,formats", [("PNG", ("JPEG", "HEIC")), ("PNG", ("JPEG", "MPO")), ("TIFF", ("JPEG", "PNG")),
                                         ("JPEG", ("HEIC",)), ("JPEG", ("HEIC", "MPO")), ("TIFF", ("JPEG", "PNG", "HEIC"))])
def test_format_the_profile_does_not_list_is_still_refused(tmp_path, fmt, formats):
    result, diagnostics = check(tmp_path, photo(fmt), formats)
    assert result == "image_quality_rejected:unsupported_or_unapproved_format"
    assert diagnostics["status"] == "rejected" and diagnostics["format"] == fmt


@pytest.mark.parametrize("fmt,expected", [("JPEG", None), ("PNG", None),
                                          ("TIFF", "image_quality_rejected:unsupported_or_unapproved_format")])
def test_insect_formats_behave_as_before(tmp_path, fmt, expected):
    assert check(tmp_path, photo(fmt), ("JPEG", "PNG"))[0] == expected


@pytest.mark.parametrize("fmt", ["JPEG", "PNG", "TIFF"])
def test_snapshot_without_formats_keeps_its_default(tmp_path, fmt):
    assert check(tmp_path, photo(fmt), None)[0] is None


def test_direct_formats_are_exactly_what_the_limits_accept():
    from specimen_digitization.application.image_quality import DIRECT_FORMATS, ImageLimits

    (literal,) = get_args(ImageLimits.model_fields["allowed_formats"].annotation)[:1]
    assert DIRECT_FORMATS == get_args(literal) == ("JPEG", "PNG", "TIFF")
