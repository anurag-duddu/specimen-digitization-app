"""Shared validation for legacy upload completion and private draft staging."""
import io
import hashlib
import threading
from PIL import Image
from .image_codecs import CodecPolicy
from .image_quality import ImageLimits, orientation_view
from .workflow import OperationalBlock


# One decode child at a time in a process. The decode child of a photo at the fit's
# 50 megapixel source limit peaks near 0.5 GB for a JPEG and 0.6 GB for an RGBA PNG
# (measured, docs/DEPLOYMENT.md), and the API serves eight requests at a time in 1 GiB:
# two such children side by side would exhaust it. The gate is held for the child's call
# alone, which ends within the policy's wall-clock limit (CodecPolicy.wall_seconds, 15 s);
# a request waits for the decodes ahead of it, at most seven of them at eight requests.
_ONE_DECODE = threading.Lock()


def _canonical_decode(content, family, policy, blobs):
    from .image_codecs import decode_image

    # Only the child is behind the gate. What follows works on its copy within 16
    # megapixels, and storing that copy has no deadline of its own.
    with _ONE_DECODE:
        result, derivative = decode_image(content, family, policy, fit=True)
    if result.status == "blocked":
        raise OperationalBlock("image_codec_" + result.reason)
    if result.status != "decoded" or derivative is None:
        if result.reason == "resolution_limit_exceeded":
            raise ValueError("Decoded image resolution limit exceeded")
        raise ValueError("Invalid image: " + result.reason)
    provenance = result.provenance
    if family != "RASTER" and provenance.actual_format != family:
        raise ValueError("Decoded image family mismatch")
    # Invert the oriented view into its canonical (possibly fitted) stored grid.
    with Image.open(io.BytesIO(derivative)) as displayed:
        canonical = displayed.convert("RGB")
        inverse = {
            2: Image.Transpose.FLIP_LEFT_RIGHT,
            3: Image.Transpose.ROTATE_180,
            4: Image.Transpose.FLIP_TOP_BOTTOM,
            5: Image.Transpose.TRANSPOSE,
            6: Image.Transpose.ROTATE_90,
            7: Image.Transpose.TRANSVERSE,
            8: Image.Transpose.ROTATE_270,
        }.get(provenance.transform.orientation)
        if inverse is not None:
            canonical = canonical.transpose(inverse)
        dimensions = canonical.size
        pixels = io.BytesIO()
        canonical.save(pixels, format="PNG")
        canonical_bytes = pixels.getvalue()
    if len(canonical_bytes) > policy.max_output_bytes:
        raise ValueError("Canonical image byte limit exceeded")
    processing = dict(
        provenance.model_dump(mode="json"),
        blob_ref=blobs.put(canonical_bytes),
        derivative_sha256=hashlib.sha256(canonical_bytes).hexdigest(),
        canonicalization="inverse_view_affine_to_declared_pixel_basis",
    )
    declared_dimensions = (
        (provenance.source_width, provenance.source_height)
        if provenance.source_width is not None else dimensions
    )
    return derivative, provenance, processing, dimensions, declared_dimensions


def verify_photo(content, doc, blobs, codec_policy=None):
    policy = codec_policy or CodecPolicy()
    processing = None
    pixel_basis = "original_pixel_edges"
    special = doc["media_type"] in {
        "image/heic", "image/heif", "image/dng", "image/x-adobe-dng",
    }
    if special:
        family = "HEIC" if doc["media_type"] in {"image/heic", "image/heif"} else "DNG"
        derivative, provenance, processing, dimensions, declared_dimensions = _canonical_decode(
            content, family, policy, blobs
        )
        pixel_basis = provenance.coordinate_space
        actual_type = "image/heic" if family == "HEIC" else "image/dng"
    else:
        family = None
        try:
            with Image.open(io.BytesIO(content)) as image:
                image.verify()
            with Image.open(io.BytesIO(content)) as image:
                actual_type = Image.MIME.get(image.format)
                if image.format == "MPO":
                    if not policy.enable_mpo:
                        raise ValueError("Image decoder format not supported")
                    actual_type = "image/jpeg"
                    family = "MPO"
                if actual_type not in {"image/png", "image/jpeg", "image/tiff"}:
                    raise ValueError("Image decoder format not supported")
                if actual_type != doc["media_type"]:
                    raise ValueError("Declared image media type mismatch")
                limits = policy.fit_source_limits
                if image.width * image.height > limits.max_pixels or max(image.size) > limits.max_axis:
                    raise ValueError("Decoded image resolution limit exceeded")
                if image.width * image.height > policy.fit_max_pixels:
                    family = family or "RASTER"
                if family is None:
                    image.load()
                dimensions = image.size
        except (OSError, SyntaxError, EOFError, Image.DecompressionBombError) as exc:
            raise ValueError("Invalid or truncated image content") from exc
        if family is not None:
            derivative, provenance, processing, dimensions, declared_dimensions = _canonical_decode(
                content, family, policy, blobs
            )
            pixel_basis = provenance.coordinate_space
        else:
            derivative, provenance = orientation_view(
                content, ImageLimits(allowed_formats=("JPEG", "PNG", "TIFF"))
            )
            declared_dimensions = dimensions
    if doc["width"] is not None and declared_dimensions != (doc["width"], doc["height"]):
        raise ValueError("Declared image dimensions mismatch")

    view = dict(provenance.model_dump(mode="json"), blob_ref=blobs.put(derivative))
    return dict(media_type=actual_type, width=dimensions[0], height=dimensions[1],
                view_derivative=view, processing_derivative=processing,
                pixel_basis=pixel_basis, blob_ref=blobs.put(content))
