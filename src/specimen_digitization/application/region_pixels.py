"""Canonical original-coordinate ROI crop and explicit clockwise quarter turns.

A run may pin a bound on the crop (``run.dependencies[CROP_BOUND_KEY]``, set by
``ProductionAdapters.pin_dependencies``). A crop within the bound is cut and
encoded exactly as a run without the pin has it. A larger one is scaled down,
keeping its aspect, before it is encoded, so that no reader, first pass or
second opinion is sent a crop its provider refuses. A run without the pin (every
run started before the bound existed) keeps the unscaled crop, so the digests
its observations recorded still match.

The scaling changes the crop's pixels only. A region's geometry, which is what
later steps and the app's overlays use, stays in the photo's original pixels;
no model returns a position inside a crop.

A crop carries the photo's colour profile, which no scaling makes smaller. A
crop over the byte bound whose profile is more than an eighth of that bound is
encoded without the profile, so the pixels always have room to fit.
"""

import io
from math import isqrt

from PIL import Image

CROP_BOUND_KEY = "reader_crop_bound"
CROP_BOUND_VERSION = "reader-crop-bound-v1"
# Chosen from the 882 recorded reader calls of the 223 collection photos (2026-12-04):
# - side: Nemotron (Baseten) refused every crop whose long side, after its own
#   resize to about 3.2 megapixels, was 3,647 px or more, and accepted every one
#   of 3,492 px or less; the longest it accepted as sent was 3,326 px.
# - pixels: Qwen spends one token per 28 by 28 pixels, so 8 megapixels is about
#   10,200 tokens, which with a 4,096-token answer stays under the reader's
#   16,000-token limit (a 15 megapixel crop cost 15,342 input tokens).
# - bytes: Nemotron refused every crop of 16.44 MB or more and accepted every
#   one of 15.34 MB or less; Qwen (DeepInfra) refused 22.29 MB and more.
MAX_SIDE = 3_072
MAX_PIXELS = 8_000_000
MAX_BYTES = 8_000_000
_KEYS = frozenset({"version", "max_side", "max_pixels", "max_bytes"})


def crop_bound_pin() -> dict:
    """The bound a new run pins."""
    return {
        "version": CROP_BOUND_VERSION,
        "max_side": MAX_SIDE,
        "max_pixels": MAX_PIXELS,
        "max_bytes": MAX_BYTES,
    }


def crop_bound_of(run) -> dict | None:
    """The run's pinned crop bound, or None for a run that pins none.

    A pin that is not the bound this code pins, number for number, is refused
    (ValueError): reading it loosely would cut a crop other than the one the
    run's readers saw. The production store returns a document's whole numbers
    as doubles (SQL Connect's Struct transport), so a number is compared by
    value, and the bound returned always holds exact integers.
    """
    pin = (getattr(run, "dependencies", None) or {}).get(CROP_BOUND_KEY)
    if pin is None:
        return None
    known = crop_bound_pin()
    if (
        not isinstance(pin, dict)
        or set(pin) != _KEYS
        or pin["version"] != known["version"]
        or any(
            type(pin[key]) not in (int, float) or pin[key] != known[key]
            for key in ("max_side", "max_pixels", "max_bytes")
        )
    ):
        raise ValueError("reader_crop_bound_invalid")
    return known


def _size_for(width: int, height: int, long_side: int) -> tuple[int, int]:
    """The crop's size with its long side at ``long_side``. The short side is
    rounded up, so the aspect ratio never grows."""
    long, short = max(width, height), min(width, height)
    scaled = max(1, -(-short * long_side // long))
    return (long_side, scaled) if width >= height else (scaled, long_side)


def bounded_size(width: int, height: int, bound: dict | None) -> tuple[int, int]:
    """The size a crop of ``width`` by ``height`` is encoded at first: its own
    when it is within the bound's side and pixel count (or there is no bound),
    else the largest of the same aspect that is. Integer arithmetic only."""
    if bound is None:
        return width, height
    long, short = max(width, height), min(width, height)
    long_side = min(long, bound["max_side"])
    if _area(_size_for(width, height, long_side)) > bound["max_pixels"]:
        long_side = min(long_side, max(1, isqrt(bound["max_pixels"] * long // short)))
        while long_side > 1 and _area(_size_for(width, height, long_side)) > bound["max_pixels"]:
            long_side -= 1
    return (width, height) if long_side == long else _size_for(width, height, long_side)


def _area(size: tuple[int, int]) -> int:
    return size[0] * size[1]


def _encode(crop, turn, profile: bool = True) -> bytes:
    if turn is not None:
        crop = crop.transpose(turn)
    output = io.BytesIO()
    if profile:
        crop.save(output, format="PNG")
    else:
        crop.save(output, format="PNG", icc_profile=None)
    return output.getvalue()


def region_png(image, region, bound: dict | None = None):
    crop = image.crop(
        (region.x, region.y, region.x + region.width, region.y + region.height)
    ).convert("RGB")
    transpose = {
        1: Image.Transpose.ROTATE_270,
        2: Image.Transpose.ROTATE_180,
        3: Image.Transpose.ROTATE_90,
    }.get(region.rotation_quarter_turns)
    size = bounded_size(crop.width, crop.height, bound)
    scaled = crop if size == crop.size else crop.resize(size, Image.Resampling.LANCZOS)
    png = _encode(scaled, transpose)
    if bound is None or len(png) <= bound["max_bytes"]:
        return png
    # Over the byte bound. The photo's colour profile is written into the crop
    # and no scaling shrinks it: one over an eighth of the bound is left out.
    profile = len(crop.info.get("icc_profile") or b"") <= bound["max_bytes"] // 8
    if not profile:
        png = _encode(scaled, transpose, profile)
    while len(png) > bound["max_bytes"] and max(size) > 1:
        # A PNG's bytes follow its pixel count: aim one thirty-second under the
        # side that would meet the byte bound, always scaling the full crop.
        long = max(size)
        root = isqrt(bound["max_bytes"] * 1_000_000 // len(png))
        size = _size_for(crop.width, crop.height, max(1, min(long - 1, long * root * 31 // 32_000)))
        png = _encode(crop.resize(size, Image.Resampling.LANCZOS), transpose, profile)
    if len(png) > bound["max_bytes"]:
        # Unreachable under a bound this code pins (crop_bound_of): one pixel
        # and a profile of an eighth of the bound are far within it.
        raise ValueError("reader_crop_bound_unreachable")
    return png
