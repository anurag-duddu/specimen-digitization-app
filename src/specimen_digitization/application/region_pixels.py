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

The second version of the bound (``reader-crop-bound-v2``) also bounds the
crop's aspect ratio: a crop longer than ``MAX_ASPECT`` times its short side is
padded with white, centred, on its short side until it is not, so a sliver of a
region (467 by 10 px) is sent with all of its own pixels instead of refused. A
run that pinned the first version keeps it, and its crops, when it is pinned
again (``pinned_crop_bound``).
"""

import io
from math import isqrt

from PIL import Image

CROP_BOUND_KEY = "reader_crop_bound"
CROP_BOUND_VERSION = "reader-crop-bound-v2"
# Chosen from the 882 recorded reader calls of the 223 collection photos (2026-12-04):
# - side: Nemotron (Baseten) refused every crop whose long side, after its own
#   resize to about 3.2 megapixels, was 3,647 px or more, and accepted every one
#   of 3,492 px or less; the longest it accepted as sent was 3,326 px.
# - pixels: Qwen spends one token per 28 by 28 pixels, so 8 megapixels is about
#   10,200 tokens, which with a 4,096-token answer stays under the reader's
#   16,000-token limit (a 15 megapixel crop cost 15,342 input tokens).
# - bytes: Nemotron refused every crop of 16.44 MB or more and accepted every
#   one of 15.34 MB or less; Qwen (DeepInfra) refused 22.29 MB and more.
# - aspect: Baseten (Nemotron and the GLM first pass) answers HTTP 400
#   "media_aspect_ratio_limit: Media aspect ratio exceeds 40:1" (probe of
#   2026-12-19: 467 by 10 and 10 by 467 refused, 467 by 12, 400 by 10 and
#   2,400 by 60 accepted). A crop is padded to 32:1, under the limit with room for
#   a provider's own resize, which rounds each side to its patches.
MAX_SIDE = 3_072
MAX_PIXELS = 8_000_000
MAX_BYTES = 8_000_000
MAX_ASPECT = 32
_NUMBERS = ("max_side", "max_pixels", "max_bytes", "max_aspect")
# Every bound a run may have pinned, by version, number for number.
_BOUNDS = {
    "reader-crop-bound-v1": {
        "version": "reader-crop-bound-v1",
        "max_side": MAX_SIDE,
        "max_pixels": MAX_PIXELS,
        "max_bytes": MAX_BYTES,
    },
    CROP_BOUND_VERSION: {
        "version": CROP_BOUND_VERSION,
        "max_side": MAX_SIDE,
        "max_pixels": MAX_PIXELS,
        "max_bytes": MAX_BYTES,
        "max_aspect": MAX_ASPECT,
    },
}


def crop_bound_pin() -> dict:
    """The bound a new run pins."""
    return dict(_BOUNDS[CROP_BOUND_VERSION])


def pinned_crop_bound(pin) -> dict:
    """``pin`` as the known bound it is, with exact integers, or ValueError
    (``reader_crop_bound_invalid``) when it is not one, number for number."""
    version = pin.get("version") if isinstance(pin, dict) else None
    known = _BOUNDS.get(version) if isinstance(version, str) else None
    if (
        known is None
        or set(pin) != set(known)
        or any(
            type(pin[key]) not in (int, float) or pin[key] != known[key]
            for key in _NUMBERS
            if key in known
        )
    ):
        raise ValueError("reader_crop_bound_invalid")
    return dict(known)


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
    return pinned_crop_bound(pin)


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


def _padded(crop, max_aspect: int | None):
    """``crop`` centred on white, its short side grown until its long side is at
    most ``max_aspect`` times it; ``crop`` itself when it already is (or no
    aspect is bounded). The colour profile is kept."""
    if max_aspect is None:
        return crop
    long, short = max(crop.size), min(crop.size)
    need = -(-long // max_aspect)
    if short >= need:
        return crop
    size = (long, need) if crop.width >= crop.height else (need, long)
    padded = Image.new("RGB", size, (255, 255, 255))
    padded.paste(crop, ((size[0] - crop.width) // 2, (size[1] - crop.height) // 2))
    padded.info.update(crop.info)
    return padded


def _encode(crop, turn, profile: bool = True, max_aspect: int | None = None) -> bytes:
    if turn is not None:
        crop = crop.transpose(turn)
    crop = _padded(crop, max_aspect)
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
    aspect = None if bound is None else bound.get("max_aspect")
    png = _encode(scaled, transpose, max_aspect=aspect)
    if bound is None or len(png) <= bound["max_bytes"]:
        return png
    # Over the byte bound. The photo's colour profile is written into the crop
    # and no scaling shrinks it: one over an eighth of the bound is left out.
    profile = len(crop.info.get("icc_profile") or b"") <= bound["max_bytes"] // 8
    if not profile:
        png = _encode(scaled, transpose, profile, aspect)
    while len(png) > bound["max_bytes"] and max(size) > 1:
        # A PNG's bytes follow its pixel count: aim one thirty-second under the
        # side that would meet the byte bound, always scaling the full crop.
        long = max(size)
        root = isqrt(bound["max_bytes"] * 1_000_000 // len(png))
        size = _size_for(crop.width, crop.height, max(1, min(long - 1, long * root * 31 // 32_000)))
        png = _encode(crop.resize(size, Image.Resampling.LANCZOS), transpose, profile, aspect)
    if len(png) > bound["max_bytes"]:
        # Unreachable under a bound this code pins (crop_bound_of): one pixel
        # and a profile of an eighth of the bound are far within it.
        raise ValueError("reader_crop_bound_unreachable")
    return png
