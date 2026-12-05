"""What the bounded decode child spends on a fitted photo, what bounds that work, and how a stop at its
CPU limit is named.

Production, 2026-12-05 (main 86ad0d83): a 19.4 MB, 44.8 megapixel museum JPEG, retried alone, ended
`transfer_failed` with the cause `OperationalBlock:image_codec_codec_process_failed_or_resource_limit`: the
child that fits a large photo for segmentation exited without a result. The same photo decodes on a
developer's machine under the same limits, in 5 to 10 CPU-seconds of the 10 allowed, and two thirds to four
fifths of that is PNG compression at Pillow's default level; a refit pays for it again. The limit, lowered below
what the photo costs on the machine at hand, gives exactly that cause. That the CPU limit ended the child
in production is inferred from this, not observed. So nothing here can fail at
production's limits on a fast machine: these tests hold the work itself (the level both copies are compressed
at, how many copies the child may make, what a stop at the CPU limit is called), and the last one runs the
costliest photo intake accepts under the default limits, which is the real check on hardware as slow as
production's.
"""
import io
import json
import random
import resource
import signal
import subprocess
import sys

import pytest
from PIL import Image

from specimen_digitization.application import image_codecs
from specimen_digitization.application.image_codecs import CodecPolicy, decode_image
from specimen_digitization.application.intake_image import verify_photo
from specimen_digitization.application.storage import LocalBlobs


def policy(**kwargs):
    # Same explicit host exception as test_image_codecs: Darwin has no RLIMIT_AS. Every other limit is the
    # default one.
    return CodecPolicy(require_memory_limit=sys.platform != "darwin", **kwargs)


def detailed_jpeg(size, quality):
    """A frame of fine detail everywhere, like the museum's label photographs of rock and matrix: noise at
    half the size, enlarged, so a fitted copy of it compresses badly."""
    half = (size[0] // 2, size[1] // 2)
    tile = Image.frombytes("RGB", half, random.Random(7).randbytes(half[0] * half[1] * 3))
    out = io.BytesIO()
    tile.resize(size, Image.Resampling.BICUBIC).save(out, "JPEG", quality=quality)
    return out.getvalue()


def deflate_class(png):
    """The level class the encoder recorded in the first IDAT chunk's zlib header (RFC 1950, FLEVEL):
    0 fastest, 1 fast, 2 default, 3 maximum."""
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    at = 8
    while True:
        length = int.from_bytes(png[at:at + 4], "big")
        if png[at + 4:at + 8] == b"IDAT":
            return png[at + 9] >> 6
        at += 12 + length


def noise(size, seed=11):
    return Image.frombytes("RGB", size, random.Random(seed).randbytes(size[0] * size[1] * 3))


def test_neither_stored_copy_of_a_fitted_photo_is_compressed_at_the_default_level(tmp_path):
    """Default-level deflate was two thirds to four fifths of the child's CPU for a fitted photo, and the parent
    then paid it again for the canonical copy. Both copies are still PNG, still within the byte limit, and
    the pixels are the fitted photo's."""
    data = detailed_jpeg((5200, 3500), 92)
    blobs = LocalBlobs(tmp_path)
    result = verify_photo(data, dict(media_type="image/jpeg", width=None, height=None), blobs, policy())
    view = blobs.get(result["view_derivative"]["blob_ref"])
    canonical = blobs.get(result["processing_derivative"]["blob_ref"])
    assert result["processing_derivative"]["conversion"][-1] == "fit_sam_input_lanczos"
    assert (result["processing_derivative"]["source_width"],
            result["processing_derivative"]["source_height"]) == (5200, 3500)
    for copy in (view, canonical):
        assert len(copy) <= CodecPolicy().max_output_bytes
        assert deflate_class(copy) < 2
        with Image.open(io.BytesIO(copy)) as image:
            assert image.format == "PNG" and image.size == (result["width"], result["height"])
            assert image.width * image.height <= CodecPolicy().fit_max_pixels
    # Unrotated, the canonical copy is the view: one encoder, the same bytes.
    assert canonical == view


@pytest.mark.parametrize("size", [(1, 1), (1, 300), (300, 1), (64, 64), (257, 131), (640, 480)])
@pytest.mark.parametrize("level", [0, 1, 3, 6, 9])
def test_no_rgb_png_is_larger_than_its_byte_bound(size, level):
    out = io.BytesIO()
    noise(size).save(out, "PNG", compress_level=level)
    assert out.tell() <= image_codecs.png_byte_bound(*size) == most_a_png_can_take(size)


@pytest.mark.parametrize("size", [(4899, 3266), (3266, 4899), (16_000, 1_000), (40, 30)])
@pytest.mark.parametrize("limit", [25_000_000, 4_000_000, 20_000])
def test_the_certain_fit_keeps_the_shape_and_gives_up_little(size, limit):
    width, height = image_codecs._certain_fit_size(size, limit)
    assert image_codecs.png_byte_bound(width, height) <= limit
    if image_codecs.png_byte_bound(*size) <= limit:
        assert (width, height) == size
    else:
        assert width < size[0] and height < size[1]
        assert abs(width / height - size[0] / size[1]) <= 0.05 * size[0] / size[1]
        # Not needlessly small: a copy a twentieth larger each way could exceed the limit.
        assert image_codecs.png_byte_bound(int(width * 1.05) + 1, int(height * 1.05) + 1) > limit


def worker_with_encoder(tmp_path, monkeypatch, active, encoder):
    """The decode worker in this process, without its resource limits, writing PNG copies with `encoder`."""
    (tmp_path / "input").write_bytes(image_bytes(noise((200, 160), seed=8)))
    saves = []

    def save(self, fp, *args, **kwargs):
        saves.append(self.size)
        fp.write(b"x" * encoder(self.size))

    monkeypatch.setattr(image_codecs, "_limits", lambda _: (True, True))
    monkeypatch.setattr(Image.Image, "save", save)
    image_codecs._decode_worker(dict(directory=str(tmp_path), family="RASTER", fit=True,
                                    policy=active.model_dump(mode="json")))
    return saves, json.loads((tmp_path / "result.json").read_text())


def image_bytes(image):
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def most_a_png_can_take(size):
    """Stated here on its own, so the adversary below does not lean on the code it tests: rows of a filter
    byte and three bytes a pixel, nine bits for a byte at worst, a kilobyte of framing."""
    rows = size[1] * (3 * size[0] + 1)
    return rows + rows // 8 + 1024


def test_a_photo_that_shrinks_badly_is_still_fitted_and_by_the_third_copy(tmp_path, monkeypatch):
    """The adversary within the format: every copy takes one byte more than the limit for as long as a PNG
    of that size can. Sizing each copy from the last one's bytes then never arrives: before, the child made
    four copies and refused the photo. The third copy is now held to a size no PNG of which can exceed the
    limit, so the photo is fitted, and the child has made three copies, each smaller than the one before,
    whatever the photo."""
    active = policy(max_output_bytes=4_000)

    def as_large_as_the_format_allows(size):
        return min(most_a_png_can_take(size), active.max_output_bytes + 1)

    saves, result = worker_with_encoder(tmp_path, monkeypatch, active, as_large_as_the_format_allows)
    assert len(saves) == 3, saves
    assert "error" not in result, result
    assert saves[0] == (200, 160) and saves[1] == (193, 155)
    assert saves[2][0] * saves[2][1] < saves[1][0] * saves[1][1]
    assert most_a_png_can_take(saves[2]) <= active.max_output_bytes
    assert (result["source_width"], result["source_height"]) == (200, 160)
    assert (result["transform"]["original_width"], result["transform"]["original_height"]) == saves[2]
    assert len((tmp_path / "output.png").read_bytes()) <= active.max_output_bytes


def test_a_child_stopped_at_its_cpu_limit_ends_with_the_signal_that_names_the_limit():
    """With the hard limit at the same second as the soft one, Linux ends the child with SIGKILL, which
    is also what the memory killer sends."""
    code = ("from specimen_digitization.application.image_codecs import _limits, CodecPolicy\n"
            "_limits(CodecPolicy(cpu_seconds=1, require_memory_limit=False))\nwhile True: pass")
    child = subprocess.run([sys.executable, "-c", code], timeout=10,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    assert child.returncode == -signal.SIGXCPU


@pytest.mark.parametrize("inherited_hard,policy_seconds,installed", [
    (20, 20, (20, 20)),   # no room for the extra second: the equal pair, as before
    (15, 20, (15, 15)),   # an inherited limit below the policy's stays the limit
    (60, 20, (20, 21)),   # room: the hard limit is one second above the soft one
])
def test_the_cpu_limit_respects_the_hard_limit_the_child_inherited(inherited_hard, policy_seconds, installed):
    """A process cannot raise its hard limit. Asking for one second more than an inherited hard limit allows
    is refused whole, which would leave the inherited soft limit (here 10 s) and skip the limits that follow."""
    code = (
        "import resource\n"
        "from specimen_digitization.application.image_codecs import _limits, CodecPolicy\n"
        f"resource.setrlimit(resource.RLIMIT_CPU, (10, {inherited_hard}))\n"
        f"active = CodecPolicy(cpu_seconds={policy_seconds}, require_memory_limit=False)\n"
        "cpu, _ = _limits(active)\n"
        "print(cpu, *resource.getrlimit(resource.RLIMIT_CPU),\n"
        "      resource.getrlimit(resource.RLIMIT_FSIZE)[0] == active.max_output_bytes,\n"
        "      resource.getrlimit(resource.RLIMIT_CORE)[0])\n")
    child = subprocess.run([sys.executable, "-c", code], timeout=30, capture_output=True, text=True)
    assert child.returncode == 0, child.stderr
    assert child.stdout.split() == ["True", str(installed[0]), str(installed[1]), "True", "0"]


@pytest.mark.parametrize("returncode,reason", [
    (-signal.SIGXCPU, "codec_cpu_limit"),
    (-signal.SIGKILL, "codec_process_failed_or_resource_limit"),
    (-signal.SIGSEGV, "codec_process_failed_or_resource_limit"),
    (1, "codec_process_failed_or_resource_limit"),
    (0, "codec_process_failed_or_resource_limit"),
])
def test_a_stop_at_the_cpu_limit_is_reported_as_the_cpu_limit_and_no_other_ending_is(
        monkeypatch, returncode, reason):
    """Before, a child stopped at its CPU limit got `codec_process_failed_or_resource_limit`, the same
    words as a crash or a kill, so an item with that cause (as production stored) could not say whether
    a limit ended the child, or which."""
    def ended(command, **kwargs):
        return subprocess.CompletedProcess(command, returncode)

    monkeypatch.setattr(image_codecs.subprocess, "run", ended)
    result, output = decode_image(image_bytes(noise((24, 16))), "RASTER", policy(), fit=True)
    assert (result.status, result.reason, output) == ("blocked", reason, None)


def test_the_costliest_photo_intake_accepts_is_fitted_within_the_default_limits():
    """50 megapixels of fine detail in under 25 MB: the most pixels the child will load, and a fitted copy
    that is over the byte limit and has to be made again. On a developer's machine this also passed before
    the child's work was cut; it is the check for hardware as slow as production's, where CI runs it."""
    data = detailed_jpeg((8660, 5773), 75)
    assert 20_000_000 < len(data) <= 25_000_000
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    result, output = decode_image(data, "RASTER", policy(), fit=True)
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    used = after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime
    print(f"8660x5773 decode child cpu_seconds={used:.2f} of {CodecPolicy().cpu_seconds}")
    assert result.status == "decoded", result.reason
    assert len(output) <= CodecPolicy().max_output_bytes
    assert (result.provenance.source_width, result.provenance.source_height) == (8660, 5773)
    assert result.provenance.conversion[-1] == "fit_sam_input_lanczos"
    assert result.provenance.cpu_limit_enforced
