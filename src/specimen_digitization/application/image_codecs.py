"""Optional local decoders in a bounded child process. No global PIL registration."""

from __future__ import annotations

from hashlib import sha256
from importlib.metadata import PackageNotFoundError, version
from io import BytesIO
import json
import math
import os
from pathlib import Path
import signal
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import Iterable, Literal

from PIL import Image, ImageOps
from pydantic import Field

from .collection_profiles import FrozenRecord
from .image_quality import (
    ImageLimits,
    ViewTransform,
    orientation_transform,
    orientation_view,
)


SAM_MAX_PIXELS = 16_000_000
SAM_MAX_BYTES = 25_000_000
# The deflate level of the PNG copy the bounded child makes of a fitted or converted photo (over 16 MP,
# MPO, HEIC, DNG) and of the canonical copy made from it (docs/execution/BULK_PHOTO_INTAKE.md, "What bounds
# the decode"). Pillow's default, 6, was two thirds to four fifths of the child's CPU for a fitted photo and
# bought nothing where the 25 MB limit binds: on the museum's detailed frames level 3 gave a copy no larger
# than level 6 did. The view of an unfitted JPEG, PNG or TIFF (image_quality.orientation_view) is not
# written here and keeps its bytes.
PNG_COMPRESS_LEVEL = 3


def encode_png(image: Image.Image) -> bytes:
    buffer = BytesIO()
    image.save(buffer, format="PNG", compress_level=PNG_COMPRESS_LEVEL)
    return buffer.getvalue()


def png_byte_bound(width: int, height: int) -> int:
    """The most bytes an 8-bit RGB PNG of this size takes, whatever its pixels and deflate level.

    Each row is a filter byte and three bytes a pixel. Deflate never needs more than nine bits for a byte
    (a literal in the fixed code), so 9/8 of that; the kilobyte covers the signature, header and chunk frames.
    """
    raw = height * (3 * width + 1)
    return raw + raw // 8 + 1024


class CodecPolicy(FrozenRecord):
    version: str = "local-codecs-v1"
    enable_heic: bool = False
    enable_mpo: bool = False
    fit_max_pixels: int = Field(default=SAM_MAX_PIXELS, gt=0, le=SAM_MAX_PIXELS)
    fit_source_limits: ImageLimits = ImageLimits(max_pixels=50_000_000)
    approved_raw_families: tuple[Literal["DNG"], ...] = ()
    heif_package_version: str = "1.7.0"
    raw_package_version: str = "0.27.1"
    limits: ImageLimits = ImageLimits()
    # CPU: the child's work on a fitted photo is bounded by pixels, not by the file: a source of at most
    # 50 MP decoded and fitted once, then at most three PNG copies of 16 MP or less, the third small enough
    # to fit whatever its content. At the speed inferred for production (not measured), that bound would
    # take about 13 of these 20 seconds and the costliest museum photo about 10: estimates, 1.9 times
    # what was measured on a developer machine (docs/execution/BULK_PHOTO_INTAKE.md, "What bounds the decode"). Wall time adds start-up and file I/O.
    wall_seconds: float = Field(default=30, gt=0, le=30)
    cpu_seconds: int = Field(default=20, ge=1, le=20)
    memory_bytes: int = Field(default=1_500_000_000, ge=256_000_000, le=2_000_000_000)
    max_output_bytes: int = Field(default=SAM_MAX_BYTES, ge=1024, le=SAM_MAX_BYTES)
    require_memory_limit: bool = True


def codec_policy_for(
    formats: Iterable[str], base: CodecPolicy | None = None
) -> CodecPolicy:
    """Gate optional formats by profile and injected policy; preserve other limits."""
    formats = tuple(formats)
    return (base or CodecPolicy()).model_copy(
        update={
            "enable_heic": "HEIC" in formats and (base is None or base.enable_heic),
            "enable_mpo": "MPO" in formats and (base is None or base.enable_mpo),
        }
    )


class CodecCapability(FrozenRecord):
    family: str
    status: Literal["available", "disabled", "missing", "version_mismatch"]
    package: str
    installed_version: str | None
    required_version: str | None = None
    reason: str


def codec_capabilities(policy: CodecPolicy) -> tuple[CodecCapability, ...]:
    result = [
        CodecCapability(
            family="JPEG/PNG/TIFF",
            status="available",
            package="Pillow",
            installed_version=version("Pillow"),
            reason="subject_to_profile_formats",
        )
    ]
    for family, package, enabled, required in (
        ("HEIC", "pillow-heif", policy.enable_heic, policy.heif_package_version),
        (
            "DNG",
            "rawpy",
            "DNG" in policy.approved_raw_families,
            policy.raw_package_version,
        ),
    ):
        try:
            installed = version(package)
        except PackageNotFoundError:
            installed = None
        status = (
            "disabled"
            if not enabled
            else "missing"
            if installed is None
            else "version_mismatch"
            if installed != required
            else "available"
        )
        result.append(
            CodecCapability(
                family=family,
                status=status,
                package=package,
                installed_version=installed,
                required_version=required,
                reason="codec_" + status,
            )
        )
    return tuple(result)


class DecodeProvenance(FrozenRecord):
    """A view in the canonical grid, with optional scaling to the stored source.

    When fitted, x_original = x * source_width / width (likewise y), where
    width/height are the fitted stored-grid dimensions in transform. Apply
    the orientation transform only between that grid and the displayed view.
    """

    source_width: int | None = Field(default=None, exclude_if=lambda v: v is None)
    source_height: int | None = Field(default=None, exclude_if=lambda v: v is None)
    original_sha256: str
    derivative_sha256: str
    family: str
    actual_format: str
    codec: str
    codec_version: str
    native_library_version: str | None = None
    algorithm_version: str = "bounded-codec-png-v1"
    coordinate_space: Literal[
        "original_pixel_edges",
        "decoded_heif_primary_pixel_edges",
        "raw_active_area_pixel_edges",
        "scaled_original_pixel_edges",
        "scaled_decoded_heif_primary_pixel_edges",
        "scaled_raw_active_area_pixel_edges",
    ]
    transform: ViewTransform
    sensor_crop: tuple[int, int, int, int] | None = None
    conversion: tuple[str, ...]
    memory_limit_enforced: bool
    cpu_limit_enforced: bool
    metadata_policy: Literal["strip_all"] = "strip_all"


class DecodeResult(FrozenRecord):
    status: Literal["decoded", "blocked", "rejected"]
    input_sha256: str
    size_bytes: int
    family: str
    reason: str
    provenance: DecodeProvenance | None = None


def _family(data: bytes, hint: str) -> str:
    # Hints choose a restricted decoder, never establish file validity.
    normalized = hint.upper().lstrip(".")
    if _is_dng(data):
        return "DNG"
    if normalized in {"DNG", "RAW", "CR2", "CR3", "NEF", "ARW", "RAF", "ORF", "RW2"}:
        return normalized
    if data[4:8] == b"ftyp" and any(
        brand in data[8:64] for brand in (b"heic", b"heix", b"hevc", b"hevx", b"mif1")
    ):
        return "HEIC"
    if normalized == "MPO":
        return "MPO"
    if normalized in {"HEIC", "HEIF"}:
        return "HEIC"
    return "RASTER"


# EXIF orientation to the transpose that displays it (as ImageOps.exif_transpose).
_ORIENTATION_TRANSPOSE = {
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_270,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_90,
}


def _fit_size(size: tuple[int, int], max_pixels: int) -> tuple[int, int]:
    """The largest aspect-preserving integer size within max_pixels."""
    width, height = size
    factor = math.sqrt(max_pixels / (width * height))
    width, height = max(1, int(width * factor)), max(1, int(height * factor))
    if width * height > max_pixels:
        if width >= height:
            width = max(1, max_pixels // height)
        else:
            height = max(1, max_pixels // width)
    return width, height


def _is_dng(data: bytes) -> bool:
    if len(data) < 8 or data[:4] not in (b"II*\x00", b"MM\x00*"):
        return False
    endian = "<" if data[:2] == b"II" else ">"
    offset = struct.unpack_from(endian + "I", data, 4)[0]
    if offset + 2 > len(data):
        return False
    count = struct.unpack_from(endian + "H", data, offset)[0]
    if count > 4096 or offset + 2 + 12 * count > len(data):
        return False
    for index in range(count):
        entry = offset + 2 + 12 * index
        tag, kind, length = struct.unpack_from(endian + "HHI", data, entry)
        if tag == 50706 and kind == 1 and length == 4:
            return data[entry + 8] == 1
    return False


def decode_image(
    data: bytes,
    format_hint: str = "",
    policy: CodecPolicy = CodecPolicy(),
    *,
    fit: bool = False,
) -> tuple[DecodeResult, bytes | None]:
    digest = sha256(data).hexdigest()
    family = _family(data, format_hint)

    def fail(status, reason):
        return DecodeResult(
            status=status,
            input_sha256=digest,
            size_bytes=len(data),
            family=family,
            reason=reason,
        ), None

    if not data or len(data) > policy.limits.max_bytes:
        return fail("rejected", "empty_or_oversize_input")
    if family == "MPO" and not policy.enable_mpo:
        return fail("blocked", "codec_disabled")
    if family not in {"RASTER", "HEIC", "DNG", "MPO"}:
        return fail("blocked", "raw_family_not_approved")
    if family in {"HEIC", "DNG"}:
        capability = next(c for c in codec_capabilities(policy) if c.family == family)
        if capability.status != "available":
            return fail("blocked", capability.reason)
    with TemporaryDirectory(prefix="specimen-codec-") as directory:
        root = Path(directory)
        (root / "input").write_bytes(data)
        request = dict(
            directory=directory, family=family,
            policy=policy.model_dump(mode="json"), fit=fit
        )
        try:
            completed = subprocess.run(
                [sys.executable, "-m", __name__, "--decode-worker"],
                input=json.dumps(request).encode(),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=policy.wall_seconds,
                check=False,
                env={
                    **{
                        key: os.environ[key]
                        for key in (
                            "PATH",
                            "PYTHONPATH",
                            "VIRTUAL_ENV",
                            "SYSTEMROOT",
                            "LANG",
                        )
                        if key in os.environ
                    },
                    "OMP_NUM_THREADS": "1",
                    # The runtime image's user has no passwd entry, so an import that asks for the home directory
                    # fails without HOME; the child gets its own private directory. Telemetry plugins have no place
                    # in the decoder (pydantic loads them at import).
                    "HOME": directory,
                    "PYDANTIC_DISABLE_PLUGINS": "__all__",
                },
            )
        except subprocess.TimeoutExpired:
            return fail("blocked", "codec_wall_timeout")
        result_path, output_path = root / "result.json", root / "output.png"
        if completed.returncode == -signal.SIGXCPU:
            return fail("blocked", "codec_cpu_limit")
        if completed.returncode != 0 or not result_path.is_file():
            return fail("blocked", "codec_process_failed_or_resource_limit")
        if result_path.stat().st_size > 32_000:
            return fail("blocked", "codec_result_limit_exceeded")
        record = json.loads(result_path.read_text())
        if "error" in record:
            return fail(record["status"], record["error"])
        if (
            not output_path.is_file()
            or output_path.stat().st_size > policy.max_output_bytes
        ):
            return fail("blocked", "codec_output_limit_exceeded")
        output = output_path.read_bytes()
        provenance = DecodeProvenance.model_validate(record)
        if (
            provenance.original_sha256 != digest
            or provenance.derivative_sha256 != sha256(output).hexdigest()
        ):
            return fail("blocked", "codec_digest_mismatch")
        return DecodeResult(
            status="decoded",
            input_sha256=digest,
            size_bytes=len(data),
            family=family,
            reason="decoded_local",
            provenance=provenance,
        ), output


def _certain_fit_size(size: tuple[int, int], max_bytes: int) -> tuple[int, int]:
    """This size, or the same shape scaled down until no PNG of it can exceed max_bytes."""
    width, height = size
    factor = 1.0
    while png_byte_bound(width, height) > max_bytes and (width, height) != (1, 1):
        # The bound is 9/8 of the pixel rows plus a constant; the first step lands just above or below
        # the answer and the 0.999 steps settle the integer rounding.
        rows = png_byte_bound(width, height) - 1024
        factor *= min(0.999, math.sqrt(max(1, max_bytes - 1024) / rows))
        width, height = max(1, int(size[0] * factor)), max(1, int(size[1] * factor))
    return width, height


def _limits(policy: CodecPolicy) -> tuple[bool, bool]:
    import resource

    cpu = memory = False
    try:
        # The soft limit ends the child with SIGXCPU, which the parent reports as codec_cpu_limit; with the
        # hard limit at the same second the kernel sends SIGKILL instead, and that reads like any other kill.
        # A process cannot raise the hard limit it inherited, so the extra second is taken only where there
        # is room for it, and an inherited limit below the policy's stays the limit.
        inherited = resource.getrlimit(resource.RLIMIT_CPU)[1]
        hard = policy.cpu_seconds + 1
        if inherited != resource.RLIM_INFINITY:
            hard = min(hard, inherited)
        resource.setrlimit(resource.RLIMIT_CPU, (min(policy.cpu_seconds, hard), hard))
        cpu = True
    except (ValueError, OSError):
        pass
    for limit, value in (
        (resource.RLIMIT_FSIZE, policy.max_output_bytes),
        (resource.RLIMIT_CORE, 0),
    ):
        try:
            resource.setrlimit(limit, (value, value))
        except (ValueError, OSError):
            pass
    try:
        resource.setrlimit(
            resource.RLIMIT_AS, (policy.memory_bytes, policy.memory_bytes)
        )
        memory = True
    except (ValueError, OSError):
        pass
    return cpu, memory


def _check_size(width: int, height: int, limits: ImageLimits):
    if (
        min(width, height) <= 0
        or max(width, height) > limits.max_axis
        or width * height > limits.max_pixels
    ):
        raise ValueError("resolution_limit_exceeded")


def _decode_worker(request: dict) -> None:
    root = Path(request["directory"])
    policy = CodecPolicy.model_validate(request["policy"])
    cpu, memory = _limits(policy)
    if policy.require_memory_limit and not memory:
        (root / "result.json").write_text(
            json.dumps(dict(status="blocked", error="memory_limit_unavailable"))
        )
        return
    try:
        data = (root / "input").read_bytes()
        family = request["family"]
        crop = None
        native_version = None
        fit = request.get("fit", False)
        prefit_view_size = None
        limits = policy.fit_source_limits if fit else policy.limits
        source_width = source_height = None
        if family == "RASTER" and not fit:
            output, old = orientation_view(data, policy.limits)
            with Image.open(BytesIO(data)) as header:
                actual_format = header.format
            transform = old.transform
            codec, codec_version = "Pillow", version("Pillow")
            coordinate_space = "original_pixel_edges"
            conversion = ("exif_orientation", "rgb8", "metadata_strip")
        elif family == "MPO" or (family == "RASTER" and fit):
            if family == "MPO" and not policy.enable_mpo:
                (root / "result.json").write_text(
                    json.dumps(dict(status="blocked", error="codec_disabled"))
                )
                return
            with Image.open(BytesIO(data)) as frame0:
                actual_format = frame0.format
                if family == "MPO":
                    if actual_format != "MPO":
                        raise ValueError("mpo_signature_missing")
                else:
                    if actual_format not in {"JPEG", "PNG", "TIFF"}:
                        raise ValueError("unsupported_or_unapproved_format")
                    if getattr(frame0, "n_frames", 1) != 1:
                        raise ValueError("multi_frame_image_not_supported")
                _check_size(*frame0.size, limits)
                orientation = frame0.getexif().get(274, 1)
                if type(orientation) is not int or orientation not in range(1, 9):
                    raise ValueError("invalid_exif_orientation")
                # Pillow reports a TIFF's size already oriented and applies its
                # orientation while loading; JPEG and MPO keep the stored grid.
                tiff = actual_format == "TIFF"
                stored_size = (
                    frame0.size[::-1]
                    if tiff and orientation >= 5
                    else frame0.size
                )
                transform = orientation_transform(*stored_size, orientation)
                # Never seek: Pillow's initial MPO frame is the JPEG at offset zero.
                frame0.load()
                stored = frame0 if frame0.mode == "RGB" else frame0.convert("RGB")
                if tiff:
                    # These pixels are already the view; the generic fit below
                    # shrinks them.
                    if stored.size != (transform.view_width, transform.view_height):
                        raise ValueError("tiff_orientation_mismatch")
                    orientation = 1
                elif fit and stored.width * stored.height > policy.fit_max_pixels:
                    # Shrink the stored grid before orienting, so only one
                    # full-size raster is ever held (memory, not pixels).
                    prefit_view_size = transform.view_width, transform.view_height
                    stored = stored.resize(
                        _fit_size(stored.size, policy.fit_max_pixels),
                        Image.Resampling.LANCZOS,
                        reducing_gap=3.0,
                    )
                method = _ORIENTATION_TRANSPOSE.get(orientation)
                image = stored.transpose(method) if method is not None else stored
                if image is frame0:
                    image = frame0.copy()
            coordinate_space = "original_pixel_edges"
            codec, codec_version = "Pillow", version("Pillow")
            conversion = (("mpo_primary_frame",) if family == "MPO" else ()) + (
                "exif_orientation", "rgb8", "metadata_strip"
            )
        elif family == "HEIC":
            import pillow_heif

            actual_format = "HEIC"
            # Keep libheif security limits enabled; no global Pillow registration.
            if pillow_heif.options.DISABLE_SECURITY_LIMITS:
                raise ValueError("codec_security_limits_disabled")
            if pillow_heif.get_file_mimetype(data) not in {"image/heic", "image/heif"}:
                raise ValueError("heic_signature_missing")
            heif = pillow_heif.open_heif(BytesIO(data), convert_hdr_to_8bit=True)
            if len(heif) != 1:
                raise ValueError("multi_frame_image_not_supported")
            _check_size(*heif.size, limits)
            image = Image.frombytes(
                heif.mode, heif.size, heif.data, "raw", heif.mode, heif.stride
            ).convert("RGB")
            # libheif applies container transforms; EXIF must not rotate twice.
            transform = orientation_transform(image.width, image.height, 1)
            coordinate_space = "decoded_heif_primary_pixel_edges"
            codec, codec_version = "pillow-heif", pillow_heif.__version__
            native_version = pillow_heif.libheif_info()["libheif"]
            conversion = (
                "libheif_container_orientation",
                "hdr_to_rgb8",
                "metadata_strip",
                "encoded_grid_to_primary_mapping_unavailable",
            )
        elif family == "DNG":
            import rawpy

            actual_format = "DNG"
            # DNG identity is checked from its container, not extension alone.
            if not _is_dng(data):
                raise ValueError("dng_signature_missing")
            with rawpy.RawPy() as raw:
                raw.open_buffer(BytesIO(data))
                sizes = raw.sizes
                _check_size(sizes.raw_width, sizes.raw_height, limits)
                if sizes.pixel_aspect != 1 or sizes.flip not in {0, 3, 5, 6}:
                    raise ValueError("raw_geometry_not_supported")
                raw.unpack()
                rgb = raw.postprocess(
                    user_flip=0,
                    output_bps=8,
                    no_auto_bright=True,
                    use_auto_wb=False,
                    use_camera_wb=False,
                )
                image = Image.fromarray(rgb, "RGB")
                _check_size(image.width, image.height, limits)
                if image.size != (sizes.width, sizes.height):
                    raise ValueError("raw_active_area_mapping_mismatch")
                orientation = {0: 1, 3: 3, 5: 8, 6: 6}[sizes.flip]
                transform = orientation_transform(
                    image.width, image.height, orientation
                )
                image.info["exif"] = b""
                exif = Image.Exif()
                exif[274] = orientation
                image.info["exif"] = exif.tobytes()
                image = ImageOps.exif_transpose(image)
                crop = (sizes.left_margin, sizes.top_margin, sizes.width, sizes.height)
            coordinate_space = "raw_active_area_pixel_edges"
            codec, codec_version = "rawpy", rawpy.__version__
            native_version = ".".join(map(str, rawpy.libraw_version))
            conversion = (
                "libraw_demosaic",
                "no_auto_bright",
                "default_white_balance",
                "srgb8",
                "native_flip_to_exif",
                "metadata_strip",
            )
        else:
            raise ValueError("raw_family_not_approved")
        if family != "RASTER" or fit:
            initial_size = prefit_view_size or image.size
            if fit and image.width * image.height > policy.fit_max_pixels:
                image = image.resize(
                    _fit_size(image.size, policy.fit_max_pixels),
                    Image.Resampling.LANCZOS,
                    reducing_gap=3.0,
                )
            clean = Image.new("RGB", image.size)
            clean.paste(image)
            image.close()

            output = encode_png(clean)
            if fit:
                # At most two more copies. The first is sized from the bytes the copy before it took. If
                # that is still too large, the second is also held to a size whose PNG fits whatever its
                # pixels are, so the child's work never depends on how a photo happens to compress.
                for certain in (False, True):
                    if len(output) <= policy.max_output_bytes:
                        break
                    factor = math.sqrt(policy.max_output_bytes / len(output)) * 0.97
                    size = (
                        max(1, int(clean.width * factor)),
                        max(1, int(clean.height * factor)),
                    )
                    if certain:
                        size = _certain_fit_size(size, policy.max_output_bytes)
                    clean = clean.resize(
                        size, Image.Resampling.LANCZOS, reducing_gap=3.0
                    )
                    output = encode_png(clean)
                if clean.size != initial_size:
                    source_width = transform.original_width
                    source_height = transform.original_height
                    width, height = clean.size
                    if transform.orientation >= 5:
                        width, height = height, width
                    transform = orientation_transform(width, height, transform.orientation)
                    coordinate_space = "scaled_" + coordinate_space
                    conversion += ("fit_sam_input_lanczos",)
        if len(output) > policy.max_output_bytes:
            raise ValueError("codec_output_limit_exceeded")
        (root / "output.png").write_bytes(output)
        provenance = DecodeProvenance(
            source_width=source_width,
            source_height=source_height,
            original_sha256=sha256(data).hexdigest(),
            derivative_sha256=sha256(output).hexdigest(),
            family=family,
            actual_format=actual_format,
            codec=codec,
            codec_version=codec_version,
            native_library_version=native_version,
            coordinate_space=coordinate_space,
            transform=transform,
            sensor_crop=crop,
            conversion=conversion,
            memory_limit_enforced=memory,
            cpu_limit_enforced=cpu,
        )
        (root / "result.json").write_text(provenance.model_dump_json())
    except (ImportError, MemoryError) as error:
        reason = (
            "codec_runtime_unavailable"
            if isinstance(error, ImportError)
            else "codec_memory_limit"
        )
        (root / "result.json").write_text(
            json.dumps(dict(status="blocked", error=reason))
        )
    except Exception as error:
        safe_reasons = {
            "resolution_limit_exceeded",
            "multi_frame_image_not_supported",
            "codec_security_limits_disabled",
            "dng_signature_missing",
            "heic_signature_missing",
            "mpo_signature_missing",
            "tiff_orientation_mismatch",
            "invalid_exif_orientation",
            "unsupported_or_unapproved_format",
            "raw_geometry_not_supported",
            "raw_active_area_mapping_mismatch",
            "codec_output_limit_exceeded",
        }
        reason = (
            str(error)
            if type(error) is ValueError and str(error) in safe_reasons
            else "malformed_or_unsupported_codec_input"
        )
        # Never echo untrusted metadata, paths, codec diagnostics or source contents.
        (root / "result.json").write_text(
            json.dumps(dict(status="rejected", error=reason))
        )


if __name__ == "__main__" and sys.argv[1:] == ["--decode-worker"]:
    _decode_worker(json.loads(sys.stdin.buffer.read(32_000)))
