"""The workflow's own quality check, for one JPEG, under every published collection profile.

A paid sample (2026-12-03, 27 photos) was blocked whole at this step and cost nothing: the nine
profiles that declare their fields list HEIC, and `collection_runtime.quality_check` handed a
profile's whole format list to `ImageLimits`, which takes JPEG, PNG and TIFF only, for a photo
with no processing derivative (every JPEG). No offline test ran the step under those profiles.
The step now keeps the formats it can decode directly (#483); this test runs it under each
profile as `preview_registry` selects them, so a format a profile lists that the step cannot
take fails here and not in a paid run.
"""

import hashlib
from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image

from specimen_digitization.application.collection_profiles import preview_registry, published_registry
from specimen_digitization.application.collection_runtime import quality_check
from specimen_digitization.application.domain import Asset

PREVIEW = preview_registry(published_registry(environ={}))
DECLARED = [profile for profile in PREVIEW.profiles if profile.declares_fields]


def label_photo() -> bytes:
    """A small JPEG with dark strokes on a pale card: sharp, exposed and one frame."""
    image = Image.new("RGB", (640, 480), (236, 232, 220))
    for row in range(40, 440, 40):
        for column in range(40, 600, 24):
            image.paste((30, 30, 30), (column, row, column + 12, row + 18))
    out = BytesIO()
    image.save(out, format="JPEG", quality=90)
    return out.getvalue()


class Blobs:
    def __init__(self, raw: bytes):
        self.raw = raw

    def get(self, ref):
        assert ref == "blob-1"
        return self.raw


def checked(profile):
    """The step's answer for the JPEG on a run that pins this profile, and the photo's asset."""
    raw = label_photo()
    asset = Asset(sha256=hashlib.sha256(raw).hexdigest(), blob_ref="blob-1", media_type="image/jpeg",
        size_bytes=len(raw), width=640, height=480, filename="label.jpg", uploader="tester")
    specimen = SimpleNamespace(asset=asset, run=SimpleNamespace(profile_snapshot=profile.model_dump(mode="json")))
    return quality_check(specimen, Blobs(raw)), asset


def test_nine_collections_declare_their_fields_and_list_formats_the_step_cannot_decode_itself():
    assert len(DECLARED) == 9
    assert all(profile.allowed_input_formats == ("JPEG", "PNG", "HEIC", "MPO") for profile in DECLARED)


@pytest.mark.parametrize("profile", PREVIEW.profiles, ids=lambda profile: profile.id)
def test_a_jpeg_passes_the_quality_check_under_each_published_profile(profile):
    issue, asset = checked(profile)
    assert issue is None
    assert asset.quality_diagnostics["status"] == "valid" and asset.quality_diagnostics["format"] == "JPEG"
