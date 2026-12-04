"""Offline intake contract: frame zero, fitted coordinates and retained evidence."""

import hashlib
import io
import json
import random
import struct
import sys
import time

import pytest
from PIL import Image, ImageDraw, ImageOps

from specimen_digitization.application.image_codecs import CodecPolicy, codec_policy_for, decode_image
from specimen_digitization.application.intake_image import verify_photo
from specimen_digitization.application.storage import LocalBlobs


def policy(**kwargs):
    # Same explicit host exception as test_image_codecs: Darwin has no RLIMIT_AS.
    return CodecPolicy(require_memory_limit=sys.platform != "darwin", **kwargs)


def encoded(image, fmt="JPEG", orientation=1):
    out = io.BytesIO()
    if fmt == "JPEG":
        exif = Image.Exif()
        exif[274] = orientation
        image.save(out, fmt, quality=95, subsampling=0, exif=exif)
    else:
        image.save(out, fmt)
    return out.getvalue()


def square_image(size=(240, 160)):
    image = Image.new("RGB", size, "red")
    ImageDraw.Draw(image).rectangle((size[0] // 4, size[1] // 4, size[0] // 2, size[1] // 2), fill="blue")
    return image


def mpo(orientation=1):
    first = square_image()
    second = Image.new("RGB", first.size, "green")
    exif = Image.Exif()
    exif[274] = orientation
    out = io.BytesIO()
    first.save(out, "MPO", save_all=True, append_images=[second], quality=95, subsampling=0, exif=exif)
    return out.getvalue()


def verify(data, blobs, active=None, media="image/jpeg", size=None):
    return verify_photo(data, dict(media_type=media, width=size[0] if size else None,
                                   height=size[1] if size else None), blobs, active)


def as_specimen(result, data):
    from test_sam_canonical_source import fixed

    specimen = fixed()
    asset = specimen.asset.model_copy(update={**result, "sha256": hashlib.sha256(data).hexdigest(),
                                                "size_bytes": len(data)})
    return specimen.model_copy(update={"asset": asset})


def region(specimen, x, y, width, height):
    from specimen_digitization.application.domain import Region

    return Region(asset_id=specimen.asset.id, x=x, y=y, width=width, height=height,
                  order=0, method="fixture", version="1")


def blue(pixel):
    assert pixel[2] > 180 and pixel[0] < 70 and pixel[1] < 70


@pytest.mark.parametrize("orientation", [1, 6, 8])
def test_mpo_primary_frame_canonical_view_and_crop(tmp_path, orientation):
    from specimen_digitization.application.source_pixels import source_image
    from specimen_digitization.application.workflow import crop_bytes

    data = mpo(orientation)
    blobs = LocalBlobs(tmp_path)
    active = codec_policy_for(("JPEG", "PNG", "MPO"), policy(enable_mpo=True))
    result = verify(data, blobs, active, size=(240, 160))
    assert blobs.get(result["blob_ref"]) == data
    assert (result["width"], result["height"]) == (240, 160)
    assert result["media_type"] == "image/jpeg"
    metadata = result["processing_derivative"]
    assert metadata["actual_format"] == "MPO" and metadata["codec"] == "Pillow"
    assert metadata["conversion"] == ["mpo_primary_frame", "exif_orientation", "rgb8", "metadata_strip"]
    assert "source_width" not in metadata and "source_height" not in metadata
    assert metadata["coordinate_space"] == "original_pixel_edges"
    specimen = as_specimen(result, data)
    with source_image(specimen.asset, blobs) as image:
        blue(image.getpixel((90, 60)))
        assert image.getpixel((10, 10))[0] > 180
    for key in ("processing_derivative", "view_derivative"):
        with Image.open(io.BytesIO(blobs.get(result[key]["blob_ref"]))) as image:
            assert image.format == "PNG" and getattr(image, "n_frames", 1) == 1 and not image.info
            assert all(g < 70 for r, g, b in image.get_flattened_data())
    pixels = crop_bytes(blobs, specimen, region(specimen, 75, 50, 20, 20))
    with Image.open(io.BytesIO(pixels)) as image:
        blue(image.getpixel((10, 10)))
    with Image.open(io.BytesIO(data)) as original:
        expected = ImageOps.exif_transpose(original).convert("RGB")
        with Image.open(io.BytesIO(blobs.get(result["view_derivative"]["blob_ref"]))) as view:
            assert view.tobytes() == expected.tobytes()


def test_mpo_corrupt_offsets_still_decode_physical_frame_zero(tmp_path):
    data = bytearray(mpo())
    start = data.index(b"MPF\0") + 4
    endian = "<" if data[start:start + 2] == b"II" else ">"
    ifd = start + struct.unpack_from(endian + "I", data, start + 4)[0]
    count = struct.unpack_from(endian + "H", data, ifd)[0]
    for index in range(count):
        entry = ifd + 2 + index * 12
        if struct.unpack_from(endian + "H", data, entry)[0] == 0xB002:
            offset = start + struct.unpack_from(endian + "I", data, entry + 8)[0]
            struct.pack_into(endian + "I", data, offset + 8, 123456789)
            struct.pack_into(endian + "I", data, offset + 16 + 8, 987654321)
            break
    else:
        pytest.fail("fixture has no MP entries")
    blobs = LocalBlobs(tmp_path)
    result = verify(bytes(data), blobs, policy(enable_mpo=True))
    with Image.open(io.BytesIO(blobs.get(result["processing_derivative"]["blob_ref"]))) as image:
        blue(image.getpixel((90, 60)))
        assert image.getpixel((10, 10))[0] > 180


@pytest.mark.parametrize("active", [None, codec_policy_for(("JPEG", "PNG"))])
def test_mpo_disabled_keeps_exact_refusal(tmp_path, active):
    assert decode_image(mpo(), "MPO", active or CodecPolicy())[0].reason == "codec_disabled"
    with pytest.raises(ValueError, match="^Image decoder format not supported$"):
        verify(mpo(), LocalBlobs(tmp_path), active)


@pytest.mark.parametrize("orientation", [1, 6])
def test_fitted_grid_crop_and_mapping_to_original(tmp_path, orientation):
    from specimen_digitization.application.source_pixels import source_image
    from specimen_digitization.application.workflow import crop_bytes

    data = encoded(square_image(), orientation=orientation)
    blobs = LocalBlobs(tmp_path)
    active = policy(fit_max_pixels=10_000)
    result = verify(data, blobs, active, size=(240, 160))
    specimen = as_specimen(result, data)
    width, height = result["width"], result["height"]
    metadata = result["processing_derivative"]
    assert width * height <= active.fit_max_pixels
    assert len(blobs.get(metadata["blob_ref"])) <= active.max_output_bytes
    assert (metadata["source_width"], metadata["source_height"]) == (240, 160)
    assert metadata["transform"]["original_width"] == width
    assert metadata["transform"]["original_height"] == height
    assert metadata["transform"]["orientation"] == orientation
    assert result["pixel_basis"] == metadata["coordinate_space"] == "scaled_original_pixel_edges"
    assert metadata["conversion"][-1] == "fit_sam_input_lanczos"
    assert blobs.get(result["blob_ref"]) == data
    x, y = int(width * .375), int(height * .375)
    with source_image(specimen.asset, blobs) as image:
        assert image.size == (width, height)
        blue(image.getpixel((x, y)))
    pixels = crop_bytes(blobs, specimen, region(specimen, x - 2, y - 2, 4, 4))
    with Image.open(io.BytesIO(pixels)) as image:
        blue(image.getpixel((2, 2)))
    with Image.open(io.BytesIO(data)) as original:
        blue(original.getpixel((int(x * metadata["source_width"] / width),
                                int(y * metadata["source_height"] / height))))
    with pytest.raises(ValueError, match="^Declared image dimensions mismatch$"):
        verify(data, blobs, active, size=(239, 160))


def test_byte_fitting_and_exhausted_output_limit(tmp_path, monkeypatch):
    from specimen_digitization.application import image_codecs

    noise = Image.frombytes("RGB", (200, 160), random.Random(8).randbytes(200 * 160 * 3))
    data = encoded(noise, "PNG")
    active = policy(max_output_bytes=4_000)
    assert len(data) > active.max_output_bytes
    result, output = decode_image(data, "RASTER", active, fit=True)
    assert result.status == "decoded", result.reason
    assert len(output) <= active.max_output_bytes
    assert result.provenance.source_width == 200
    assert result.provenance.source_height == 160
    with Image.open(io.BytesIO(output)) as image:
        assert image.width * image.height < 200 * 160
    # Force an encoder that cannot satisfy the cap, to exercise all three retries.
    (tmp_path / "input").write_bytes(data)
    saves = []

    def cannot_fit(self, fp, **kwargs):
        saves.append(self.size)
        fp.write(b"x" * (active.max_output_bytes + 1))

    monkeypatch.setattr(image_codecs, "_limits", lambda _: (True, True))
    monkeypatch.setattr(Image.Image, "save", cannot_fit)
    image_codecs._decode_worker(dict(directory=str(tmp_path), family="RASTER", fit=True,
                                    policy=active.model_dump(mode="json")))
    assert len(saves) == 4
    assert json.loads((tmp_path / "result.json").read_text()) == {
        "status": "rejected", "error": "codec_output_limit_exceeded"}


def test_fitted_sam_request_uses_derivative_and_fitted_dimensions(tmp_path, monkeypatch):
    from test_sam_canonical_source import sent_requests

    blobs = LocalBlobs(tmp_path / "blobs")
    data = encoded(square_image(), orientation=6)
    result = verify(data, blobs, policy(fit_max_pixels=10_000))
    derivative = result["processing_derivative"]
    requests = sent_requests(monkeypatch, tmp_path / "sam", as_specimen(result, data))
    for request in requests:
        assert request["blob_ref"] == derivative["blob_ref"]
        assert request["sha256"] == derivative["derivative_sha256"]
        assert request["width"] * request["height"] <= 10_000
        assert (request["width"], request["height"]) == (result["width"], result["height"])


def large_jpeg(size=(8192, 5464)):
    image = Image.linear_gradient("L").resize(size).convert("RGB")
    draw = ImageDraw.Draw(image)
    draw.rectangle((1000, 800, 2200, 1800), fill="blue")
    draw.ellipse((4000, 3000, 5000, 4000), fill="red")
    data = encoded(image)
    image.close()
    return data


@pytest.fixture(scope="module")
def large_files():
    return large_jpeg(), encoded(Image.new("RGB", (7072, 7072), "white"))


def test_real_size_default_policy_and_hard_ceiling(tmp_path, large_files, monkeypatch):
    from specimen_digitization.application import image_codecs

    original_decode = image_codecs.decode_image
    requested = []

    def host_decode(data, hint, active, **kwargs):
        requested.append(active)
        if sys.platform == "darwin":
            active = active.model_copy(update={"require_memory_limit": False})
        return original_decode(data, hint, active, **kwargs)

    monkeypatch.setattr(image_codecs, "decode_image", host_decode)
    blobs = LocalBlobs(tmp_path)
    started = time.monotonic()
    result = verify(large_files[0], blobs, size=(8192, 5464))
    elapsed = time.monotonic() - started
    print(f"8192x5464 verify_photo wall_seconds={elapsed:.3f}")
    assert requested == [CodecPolicy()]
    assert result["width"] * result["height"] <= 16_000_000
    assert len(blobs.get(result["processing_derivative"]["blob_ref"])) <= 25_000_000
    assert result["processing_derivative"]["source_width"] == 8192
    assert result["processing_derivative"]["source_height"] == 5464
    with pytest.raises(ValueError, match="^Decoded image resolution limit exceeded$"):
        verify(large_files[1], blobs)


def test_fitted_asset_regions_and_derivative_integrity(tmp_path):
    from specimen_digitization.application.integrity import EvidenceIntegrityError, verify_evidence

    blobs = LocalBlobs(tmp_path)
    data = encoded(square_image(), orientation=6)
    result = verify(data, blobs, policy(fit_max_pixels=10_000))
    specimen = as_specimen(result, data)
    specimen = specimen.model_copy(update={"run": specimen.run.model_copy(update={
        "regions": [region(specimen, 0, 0, result["width"], result["height"])],
    })})
    verify_evidence(specimen, blobs)
    ref = result["processing_derivative"]["blob_ref"]
    original_get = blobs.get_bounded
    blobs.get_bounded = lambda key, limit: b"altered" if key == ref else original_get(key, limit)
    with pytest.raises(EvidenceIntegrityError, match="evidence_integrity_failure"):
        verify_evidence(specimen, blobs)


@pytest.mark.parametrize("kind", ["over_ceiling", "mpo", "bytes", "unknown"])
def test_bulk_staging_rejection_is_actionable(tmp_path, large_files, kind):
    from specimen_digitization.application.api import local_app, SYNTHETIC_COLLECTION
    from specimen_digitization.application.domain import Principal, Scope
    from specimen_digitization.application.intake_models import DraftInput, DraftItemInput
    from specimen_digitization.application.intake_worker import IntakeWorker
    from test_application import TOKEN, PREFIX

    service = local_app(tmp_path, TOKEN).state.intake
    p = Principal(user_id="synthetic-reviewer", role="reviewer", scope=Scope(
        organization_id=PREFIX.split("/")[-1], collection_id=SYNTHETIC_COLLECTION))
    data = {"over_ceiling": large_files[1], "mpo": mpo(), "bytes": b"x" * 25_000_001,
            "unknown": b"not an image"}[kind]
    draft = service.create_draft(p, DraftInput(client_id="fit-errors"))
    # The byte-ceiling case models a remote reader returning too many bytes.
    size = min(len(data), 25_000_000)
    item = service.add_item(p, draft["id"], DraftItemInput(
        client_id="photo", filename="photo.jpeg", media_type="image/jpeg",
        size_bytes=size, sha256=hashlib.sha256(data).hexdigest(), source={"provider": "files"}))
    current = service.item(p, item["id"])
    current.update(chunks=[{"ref": service.blobs.put(data)}], offset=size)
    service.save(p, "intake_item", current)
    service.enqueue(p, item["id"], "stage", wake=False)
    IntakeWorker(service).drain(p)
    saved = service.item(p, item["id"])
    assert saved["state"] == "needs_attention"
    details = saved["error"]
    assert (details["code"], details["action"], details["retryable"]) == ("image_rejected", "replace", False)
    expected = {
        "over_ceiling": "Photos must be 50 megapixels or smaller, and at most 20,000 pixels on each side. Upload a smaller copy and keep the original.",
        "mpo": "This photo format is not accepted for this collection. Upload a JPEG or PNG copy and keep the original.",
        "bytes": "Photos must be 25 MB or smaller. Export a smaller copy, for example a JPEG at a lower quality setting, and upload that. Keep the original.",
        "unknown": "This photo could not be read. Upload it again or choose another file.",
    }
    assert details["message"] == expected[kind]


# The fixtures are encoded here, and JPEG/PNG encoder bytes differ between the macOS and Linux Pillow wheels,
# so byte digests cannot be pinned portably. Pinned instead: the whole record with each digest replaced by what
# it names ("original" or "view"), plus view pixels equal to the EXIF-transposed decode. Computed with this
# module's fixtures on origin/main e409d13d; the branch gives the same pins, and on one host the raw digests of
# main and the branch were byte-identical (docs/SESSION_LEARNINGS.md, MPO/fit CI entry).
INVARIANT_PINS = {
    "JPEG": "722c9def756852aedb76a1520e03ac9d57d9ef7b59941c6a2b90026810518323",  # pragma: allowlist secret
    "PNG": "304349c5d0f4e98fe266a99915754174e028c6f5a18e024723384790c841e63f",  # pragma: allowlist secret
}


def invariant_data(fmt):
    return encoded(square_image((3000, 2000)), orientation=6) if fmt == "JPEG" else encoded(square_image((1200, 900)), "PNG")


def invariant_record(result, data, blobs):
    view = blobs.get(result["view_derivative"]["blob_ref"])
    names = {hashlib.sha256(data).hexdigest(): "original", hashlib.sha256(view).hexdigest(): "view"}

    def name(value):
        if isinstance(value, dict):
            return {key: name(item) for key, item in value.items()}
        if isinstance(value, list):
            return [name(item) for item in value]
        if isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value):
            return names[value]  # A digest of anything else fails here.
        return value

    with Image.open(io.BytesIO(view)) as got, Image.open(io.BytesIO(data)) as original:
        want = ImageOps.exif_transpose(original).convert("RGB")
        assert got.format == "PNG" and got.mode == "RGB" and got.size == want.size
        assert got.tobytes() == want.tobytes()
    return hashlib.sha256(json.dumps(name(result), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@pytest.mark.parametrize("fmt", ["JPEG", "PNG"])
def test_insect_invariance_and_fit_false_raster(tmp_path, fmt):
    blobs = LocalBlobs(tmp_path)
    data = invariant_data(fmt)
    result = verify(data, blobs, codec_policy_for(("JPEG", "PNG")), media="image/jpeg" if fmt == "JPEG" else "image/png")
    assert invariant_record(result, data, blobs) == INVARIANT_PINS[fmt]
    assert blobs.get(result["blob_ref"]) == data
    assert result["processing_derivative"] is None
    assert result["pixel_basis"] == "original_pixel_edges"
    decoded, output = decode_image(data, "RASTER", policy())
    assert decoded.status == "decoded", decoded.reason
    assert output == blobs.get(result["view_derivative"]["blob_ref"])
    # Entire fit=False provenance equals the old record, with no new nullable fields.
    view = dict(result["view_derivative"])
    view.pop("blob_ref")
    assert decoded.provenance.model_dump(mode="json") == {
        **view, "family": "RASTER", "actual_format": fmt, "codec": "Pillow", "codec_version": "12.3.0",
        "native_library_version": None, "coordinate_space": "original_pixel_edges", "sensor_crop": None,
        "conversion": ["exif_orientation", "rgb8", "metadata_strip"],
        "memory_limit_enforced": sys.platform != "darwin", "cpu_limit_enforced": True,
        "metadata_policy": "strip_all", "algorithm_version": "bounded-codec-png-v1",
    }


def test_sam_limits_match_codec_contract():
    from specimen_digitization.application import image_codecs, sam3_server

    assert image_codecs.SAM_MAX_PIXELS == sam3_server.MAX_PIXELS == 16_000_000
    assert image_codecs.SAM_MAX_BYTES == sam3_server.MAX_BYTES == 25_000_000


def test_mpo_policy_gates_preserve_limits_and_worker_checks_source(tmp_path):
    from specimen_digitization.application.image_quality import ImageLimits

    active = policy(enable_mpo=True, fit_max_pixels=10_000, max_output_bytes=5_000,
                    fit_source_limits=ImageLimits(max_pixels=50_000))
    approved = codec_policy_for(iter(("JPEG", "MPO")), active)
    assert approved == active
    assert codec_policy_for(("MPO",)).enable_mpo
    assert not codec_policy_for(("JPEG",), active).enable_mpo
    assert not codec_policy_for(("MPO",), policy()).enable_mpo
    assert decode_image(encoded(square_image()), "MPO", active, fit=True)[0].reason == "mpo_signature_missing"
    invalid = encoded(square_image(), orientation=9)
    assert decode_image(invalid, "RASTER", active, fit=True)[0].reason == "invalid_exif_orientation"
    out = io.BytesIO()
    first = square_image()
    first.save(out, "TIFF", save_all=True, append_images=[first])
    assert decode_image(out.getvalue(), "RASTER", active, fit=True)[0].reason == "multi_frame_image_not_supported"
    # The source ceiling is checked before fitting or loading pixels.
    too_big = encoded(square_image((300, 200)))
    assert decode_image(too_big, "RASTER", active, fit=True)[0].reason == "resolution_limit_exceeded"


def test_canonical_png_parent_enforces_byte_limit(tmp_path, monkeypatch):
    active = policy(enable_mpo=True, max_output_bytes=5_000)
    real_save = Image.Image.save

    def oversized_canonical(self, fp, *args, **kwargs):
        real_save(self, fp, *args, **kwargs)
        fp.write(b"x" * active.max_output_bytes)

    data = mpo()
    monkeypatch.setattr(Image.Image, "save", oversized_canonical)
    with pytest.raises(ValueError, match="^Canonical image byte limit exceeded$"):
        verify(data, LocalBlobs(tmp_path), active)


def test_heic_fit_retains_primary_grid_source_dimensions(tmp_path):
    from test_image_codecs import heic

    data = heic(6)
    active = policy(enable_heic=True, fit_max_pixels=1_000)
    unfitted, _ = decode_image(data, "HEIC", active)
    assert unfitted.status == "decoded", unfitted.reason
    original_size = (unfitted.provenance.transform.original_width,
                     unfitted.provenance.transform.original_height)
    result = verify(data, LocalBlobs(tmp_path), active, media="image/heic", size=original_size)
    assert result["width"] * result["height"] <= active.fit_max_pixels
    assert result["pixel_basis"] == "scaled_decoded_heif_primary_pixel_edges"
    assert (result["processing_derivative"]["source_width"],
            result["processing_derivative"]["source_height"]) == original_size


def marked(size=(400, 300), box=(300, 60, 331, 91)):
    """Black, with a 32x32 red block at a known stored-grid position."""
    image = Image.new("RGB", size, "black")
    ImageDraw.Draw(image).rectangle(box, fill="red")
    return image


def red(pixel):
    assert pixel[0] > 180 and pixel[1] < 70 and pixel[2] < 70, pixel


def dark(pixel):
    assert max(pixel) < 60, pixel


def exif_matrix(orientation, w, h):
    """EXIF orientation as an edge affine, written out here independently of the code."""
    return {
        1: (1, 0, 0, 0, 1, 0), 2: (-1, 0, w, 0, 1, 0), 3: (-1, 0, w, 0, -1, h),
        4: (1, 0, 0, 0, -1, h), 5: (0, 1, 0, 1, 0, 0), 6: (0, -1, h, 1, 0, 0),
        7: (0, -1, h, -1, 0, w), 8: (0, 1, 0, -1, 0, w),
    }[orientation]


def check_exact_grid(result, blobs, orientation, source=(400, 300), fitted=(200, 150)):
    """Canonical, view and transform agree exactly; the block lands where the maths says."""
    meta = result["processing_derivative"]
    w, h = fitted
    assert (result["width"], result["height"]) == fitted
    assert (meta["source_width"], meta["source_height"]) == source
    matrix = exif_matrix(orientation, w, h)
    view_size = (h, w) if orientation >= 5 else (w, h)
    for transform in (meta["transform"], result["view_derivative"]["transform"]):
        assert tuple(transform["matrix"]) == matrix
        assert (transform["original_width"], transform["original_height"]) == fitted
        assert (transform["view_width"], transform["view_height"]) == view_size
        assert transform["orientation"] == orientation

    def to_view(x, y):
        a, b, c, d, e, f = matrix
        return a * x + b * y + c, d * x + e * y + f

    # Stored-grid block centre (316, 76) scales by the exact fitted/source ratios.
    cx, cy = 316 * w // source[0], 76 * h // source[1]
    with Image.open(io.BytesIO(blobs.get(meta["blob_ref"]))) as canonical:
        assert canonical.size == fitted
        red(canonical.getpixel((cx, cy)))
        dark(canonical.getpixel((20, h - 20)))
    vx, vy = to_view(cx + 0.5, cy + 0.5)
    with Image.open(io.BytesIO(blobs.get(result["view_derivative"]["blob_ref"]))) as view:
        assert view.size == view_size
        red(view.getpixel((int(vx), int(vy))))
        corner = to_view(20.5, h - 19.5)
        dark(view.getpixel((int(corner[0]), int(corner[1]))))


@pytest.mark.parametrize("orientation", range(1, 9))
def test_fitted_transform_and_pixels_are_exact_for_every_orientation(tmp_path, orientation):
    exif = Image.Exif()
    exif[274] = orientation
    out = io.BytesIO()
    marked().save(out, "PNG", exif=exif)
    data = out.getvalue()
    blobs = LocalBlobs(tmp_path)
    result = verify(data, blobs, policy(fit_max_pixels=30_000), media="image/png", size=(400, 300))
    check_exact_grid(result, blobs, orientation)


@pytest.mark.parametrize("compression", [None, "tiff_deflate"])
@pytest.mark.parametrize("orientation", [2, 3, 6, 8])
def test_fitted_tiff_orientation_is_applied_once(tmp_path, orientation, compression):
    # Pillow orients a TIFF while loading it; the fit must not orient it again.
    out = io.BytesIO()
    marked().save(out, "TIFF", tiffinfo={274: orientation}, compression=compression)
    data = out.getvalue()
    blobs = LocalBlobs(tmp_path)
    result = verify(data, blobs, policy(fit_max_pixels=30_000), media="image/tiff", size=(400, 300))
    check_exact_grid(result, blobs, orientation)


def flat_jpeg(size):
    out = io.BytesIO()
    Image.new("RGB", size, "white").save(out, "JPEG", quality=50)
    return out.getvalue()


# The museum camera's frame, 44.8 megapixels (27 of the 223 collection photos), and the
# first sizes past the fit's 50 megapixel source limit.
MUSEUM_FRAME = (8192, 5464)


def test_upload_admits_a_photo_up_to_the_fits_source_limit_without_declared_dimensions(tmp_path):
    """Upload held photos to 40 megapixels while the fit behind it (PR #483) takes 50: the museum's
    44.8 megapixel photos were refused. Completion now checks the fit's own source limit."""
    from fastapi.testclient import TestClient
    from specimen_digitization.application.api import SYNTHETIC_ORG
    from specimen_digitization.application.domain import Scope
    from test_codec_runtime import SYNTHETIC_COLLECTION, codec_app, upload_codec

    with TestClient(codec_app(tmp_path)) as http:
        over = upload_codec(http, flat_jpeg((8000, 6300)), "image/jpeg")
        assert over.status_code != 200, over.text
        assert "resolution limit" in over.text
        fitted = upload_codec(http, flat_jpeg((5000, 4000)), "image/jpeg")
        assert fitted.status_code == 200, fitted.text
        museum = upload_codec(http, flat_jpeg(MUSEUM_FRAME), "image/jpeg")
        assert museum.status_code == 200, museum.text
        specimen = http.app.state.workflow.repository.get(
            Scope(organization_id=SYNTHETIC_ORG, collection_id=SYNTHETIC_COLLECTION),
            museum.json()["specimen_id"],
        )
        # Stored whole; what the pipeline decodes is the fitted copy, within 16 megapixels.
        asset = specimen.asset
        assert (asset.processing_derivative["source_width"],
                asset.processing_derivative["source_height"]) == MUSEUM_FRAME
        assert asset.width * asset.height <= 16_000_000
        assert asset.pixel_basis == "scaled_original_pixel_edges"


def test_a_museum_frame_staged_and_submitted_through_bulk_intake_reaches_the_pipeline_fitted(
    tmp_path, large_files, monkeypatch
):
    """The path the 223 collection photos take in the app: a 44.8 megapixel photo is staged
    over HTTP, saved and submitted, and the pipeline is handed its fitted copy. This already
    held before the upload route's limit moved (bulk staging has checked the fit's source
    limit since PR #483); it is pinned here so the two routes stay in step."""
    from fastapi.testclient import TestClient

    from specimen_digitization.application import image_codecs
    from specimen_digitization.application.api import SYNTHETIC_COLLECTION, local_app
    from specimen_digitization.application.domain import Scope
    from test_application import HEADERS, PREFIX, TOKEN
    from test_bulk_intake import ROOT, draft, stage, submit

    if sys.platform == "darwin":  # No address-space limit to set there (as the test above).
        original_decode = image_codecs.decode_image
        monkeypatch.setattr(image_codecs, "decode_image", lambda data, hint, active, **kwargs: original_decode(
            data, hint, active.model_copy(update={"require_memory_limit": False}), **kwargs))
    data = large_files[0]
    app = local_app(tmp_path, TOKEN)
    with TestClient(app) as client:
        batch = draft(client)
        added = client.post(ROOT + f"/drafts/{batch['id']}/items", headers=HEADERS, json={
            "client_id": "museum", "filename": "museum.jpg", "media_type": "image/jpeg",
            "size_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
            "photo_sensitive": False, "source": {"provider": "files"},
        })
        assert added.status_code == 200, added.text
        item = added.json()
        assert stage(client, item, data)["state"] == "ready"
        accepted = submit(client, batch, [item])
        assert accepted.status_code == 202, accepted.text
        state = client.get(ROOT + f"/submissions/{accepted.json()['id']}", headers=HEADERS).json()
        assert state["counts"] == {"sent": 1}
        scope = Scope(organization_id=PREFIX.split("/")[-1], collection_id=SYNTHETIC_COLLECTION)
        repository = app.state.workflow.repository
        [row] = repository.list(scope)
        specimen = repository.get(scope, row.id)
    asset = specimen.asset
    # Stored whole; what the pipeline decodes is the fitted copy, within 16 megapixels.
    assert asset.sha256 == hashlib.sha256(data).hexdigest() and asset.size_bytes == len(data)
    assert (asset.processing_derivative["source_width"],
            asset.processing_derivative["source_height"]) == MUSEUM_FRAME
    assert asset.width * asset.height <= 16_000_000
    assert asset.pixel_basis == "scaled_original_pixel_edges"
    # Handed to the pipeline: its run has begun on the fitted photo.
    assert "quality_check" in specimen.run.completed_steps, specimen.run.completed_steps


@pytest.mark.parametrize(
    ("size", "admitted"),
    [(MUSEUM_FRAME, True), ((10_000, 5_000), True), ((10_000, 5_001), False), ((8000, 6300), False)],
)
def test_registration_admits_declared_dimensions_up_to_the_fits_source_limit(tmp_path, size, admitted):
    """Registration refuses on the declared dimensions, before any byte is sent: the same limit
    completion checks on the decoded header."""
    from uuid import uuid4

    from fastapi.testclient import TestClient
    from test_codec_runtime import HEADERS, PREFIX, SYNTHETIC_COLLECTION, codec_app

    with TestClient(codec_app(tmp_path), raise_server_exceptions=False) as http:
        batch = http.post(PREFIX + "/batches", headers={**HEADERS, "Idempotency-Key": str(uuid4())},
            json={"collection_id": SYNTHETIC_COLLECTION, "display_name": "Synthetic size"}).json()
        response = http.post(PREFIX + "/batches/" + batch["batch_id"] + "/items",
            headers={**HEADERS, "Idempotency-Key": str(uuid4())},
            json={"client_item_id": str(uuid4()), "filename": "photo.jpg", "media_type": "image/jpeg",
                "size_bytes": 1000, "sha256": "0" * 64, "width": size[0], "height": size[1]})
    if admitted:
        assert response.status_code == 200, response.text
    else:
        assert response.status_code != 200
        assert "Image exceeds 50 megapixel decoding limit" in response.text


def test_one_canonical_decode_runs_at_a_time_in_a_process(tmp_path, monkeypatch):
    """The API serves eight requests at a time in 1 GiB and a 50 megapixel decode peaks near
    0.6 GB: uploads completing together decode one after another."""
    import threading

    from specimen_digitization.application import image_codecs, intake_image

    real = image_codecs.decode_image
    running, most = [], []

    def counted(*args, **kwargs):
        running.append(1)
        most.append(len(running))
        time.sleep(0.3)
        try:
            return real(*args, **kwargs)
        finally:
            running.pop()

    monkeypatch.setattr(image_codecs, "decode_image", counted)
    blobs = LocalBlobs(tmp_path)
    data = encoded(marked(), "PNG")
    widths = []

    def decode():
        widths.append(verify(data, blobs, policy(fit_max_pixels=30_000), media="image/png",
            size=(400, 300))["width"])

    threads = [threading.Thread(target=decode) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(120)
    assert widths == [200] * 4, widths
    assert most == [1] * 4, most
    assert not intake_image._ONE_DECODE.locked()


def test_the_decode_gate_is_not_held_while_the_fitted_copy_is_stored(tmp_path):
    """Storage has no deadline of its own: a stalled write must not hold every other decode."""
    from specimen_digitization.application import intake_image

    blobs = LocalBlobs(tmp_path)
    put, held = blobs.put, []

    def watched(data):
        held.append(intake_image._ONE_DECODE.locked())
        return put(data)

    blobs.put = watched
    result = verify(encoded(marked(), "PNG"), blobs, policy(fit_max_pixels=30_000),
        media="image/png", size=(400, 300))
    assert result["processing_derivative"] is not None
    # The fitted copy, the view and the original: none stored behind the gate.
    assert len(held) >= 3 and not any(held), held


def test_a_failed_canonical_decode_frees_the_next(tmp_path, monkeypatch):
    from specimen_digitization.application import image_codecs, intake_image

    def broken(*args, **kwargs):
        raise RuntimeError("decoder crashed")

    monkeypatch.setattr(image_codecs, "decode_image", broken)
    with pytest.raises(RuntimeError):
        verify(encoded(marked(), "PNG"), LocalBlobs(tmp_path), policy(fit_max_pixels=30_000),
            media="image/png", size=(400, 300))
    assert not intake_image._ONE_DECODE.locked()


def test_the_upload_ceiling_follows_the_deployments_codec_policy(tmp_path):
    """One number: a deployment whose policy lowers the fit's source limit lowers both checks."""
    from uuid import uuid4

    from fastapi.testclient import TestClient
    from specimen_digitization.application.api import SYNTHETIC_TEXT, create_app
    from specimen_digitization.application.image_quality import ImageLimits
    from specimen_digitization.application.storage import SQLiteRepository
    from specimen_digitization.application.workflow import SyntheticAdapters
    from test_codec_runtime import HEADERS, PREFIX, SYNTHETIC_COLLECTION, TOKEN, upload_codec

    blobs = LocalBlobs(tmp_path / "blobs")
    app = create_app(mode="synthetic", repository=SQLiteRepository(tmp_path / "state.db"), blobs=blobs,
        adapters=SyntheticAdapters(blobs, SYNTHETIC_TEXT), token=TOKEN,
        codec_policy=CodecPolicy(require_memory_limit=False,
            fit_source_limits=ImageLimits(max_pixels=20_000_000)))
    with TestClient(app, raise_server_exceptions=False) as http:
        over = upload_codec(http, flat_jpeg((6000, 4000)), "image/jpeg")
        assert over.status_code != 200 and "resolution limit" in over.text
        batch = http.post(PREFIX + "/batches", headers={**HEADERS, "Idempotency-Key": str(uuid4())},
            json={"collection_id": SYNTHETIC_COLLECTION, "display_name": "Synthetic size"}).json()
        declared = http.post(PREFIX + "/batches/" + batch["batch_id"] + "/items",
            headers={**HEADERS, "Idempotency-Key": str(uuid4())},
            json={"client_item_id": str(uuid4()), "filename": "photo.jpg", "media_type": "image/jpeg",
                "size_bytes": 1000, "sha256": "0" * 64, "width": 6000, "height": 4000})
        assert declared.status_code != 200
        assert "Image exceeds 20 megapixel decoding limit" in declared.text
        assert upload_codec(http, flat_jpeg((5000, 3900)), "image/jpeg").status_code == 200


def test_source_import_fits_an_object_over_the_sam_limit(tmp_path, monkeypatch):
    from specimen_digitization.application import source_import
    from specimen_digitization.application.image_quality import ImageLimits

    monkeypatch.setattr(source_import, "FIT_POLICY",
                        policy(fit_max_pixels=30_000, fit_source_limits=ImageLimits()))
    data = encoded(marked(), "PNG")
    blobs = LocalBlobs(tmp_path)
    media, dimensions, view, provenance, extras = source_import.verified_image(
        data, ("image/png",), blobs)
    assert media == "image/png" and dimensions == (200, 150)
    assert extras["pixel_basis"] == "scaled_original_pixel_edges"
    assert extras["processing_derivative"]["source_width"] == 400
    # Without blobs (no asset to attach a derivative to) the object is read as before.
    assert source_import.verified_image(data, ("image/png",))[4] == {}
    small = encoded(marked((150, 100), (10, 10, 20, 20)), "PNG")
    assert source_import.verified_image(small, ("image/png",), blobs)[4] == {}


@pytest.mark.parametrize("kind", ["MPO", "JPEG", "large JPEG"])
def test_intake_then_quality_check_under_a_profile_listing_heic_and_mpo(tmp_path, kind):
    from specimen_digitization.application.collection_runtime import quality_check

    formats = ("JPEG", "PNG", "HEIC", "MPO")
    blobs = LocalBlobs(tmp_path)
    data = mpo() if kind == "MPO" else encoded(square_image((5000, 4000) if kind == "large JPEG" else (240, 160)))
    result = verify(data, blobs, codec_policy_for(formats, policy(enable_mpo=True)))
    specimen = as_specimen(result, data)
    specimen = specimen.model_copy(update={"run": specimen.run.model_copy(
        update={"profile_snapshot": {"allowed_input_formats": list(formats)}})})
    # MPO and the fitted JPEG are checked through their derivative, the small JPEG directly.
    assert (result["processing_derivative"] is None) is (kind == "JPEG")
    assert quality_check(specimen, blobs) is None, specimen.asset.quality_diagnostics
