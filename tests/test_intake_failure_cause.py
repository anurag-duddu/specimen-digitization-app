"""Why a staged photo's transfer failed, and the path a large photo takes through bulk intake.

On 2026-12-04 thirty-four collection photos over 12 MiB ended "needs attention" with the code
transfer_failed in production. Nothing recorded why: the worker's handler kept no trace of the
exception. These tests hold the record it now keeps (fixed codes, never the exception's message),
and the path those photos took: 1 MiB chunks over HTTP, saved, staged by the worker, and a failed
one retried from the draft without its bytes being sent again.
"""
import hashlib
import http
import io
import json
import logging
import random
import re
import sys

from fastapi.testclient import TestClient
from PIL import Image
import pytest

from specimen_digitization.application.api import SYNTHETIC_COLLECTION, local_app
from specimen_digitization.application.domain import Principal, Scope
from specimen_digitization.application.intake_models import DraftInput, DraftItemInput
from specimen_digitization.application.intake_worker import IntakeWorker
from specimen_digitization.application.storage import Missing
from specimen_digitization.application.workflow import OperationalBlock
from test_application import HEADERS, PREFIX, TOKEN, image_bytes
from test_bulk_intake import ROOT, draft

MIB = 2 ** 20
LOGGER_NAME = "specimen_digitization.application.intake_worker"
# A provider's own words: a signed address and a credential. Neither may be kept anywhere.
PROVIDER_TEXT = "GET https://storage.example.test/o/photo?X-Signature=3f9d2c denied for key-7719"


class ProviderError(Exception):
    """Shaped like a requests or storage-client error: a response that keeps its status."""

    def __init__(self, text, status):
        super().__init__(text)
        self.response = type("Response", (), {"status_code": status})()


def principal():
    return Principal(user_id="synthetic-reviewer", role="reviewer", scope=Scope(
        organization_id=PREFIX.split("/")[-1], collection_id=SYNTHETIC_COLLECTION))


def queued(service, p, data, *, declared=None):
    """An item whose bytes are all stored and whose staging is queued, as after the last chunk."""
    batch = service.create_draft(p, DraftInput(client_id="cause"))
    item = service.add_item(p, batch["id"], DraftItemInput(
        client_id="photo", filename="photo.png", media_type="image/png", size_bytes=len(data),
        sha256=hashlib.sha256(declared or data).hexdigest(), source={"provider": "files"}))
    current = service.item(p, item["id"])
    current.update(chunks=[{"ref": service.blobs.put(data)}], offset=len(data))
    service.save(p, "intake_item", current)
    service.enqueue(p, item["id"], "stage", wake=False)
    return item["id"]


def stepped_clock(service, monkeypatch):
    """The worker's clock, moved by hand past each retry's wait."""
    moment = [service.clock()]
    monkeypatch.setattr(service, "clock", lambda: moment[0])
    return moment


def failing_reads(service, monkeypatch, error):
    def refuse(ref):
        raise error
    monkeypatch.setattr(service.blobs, "get", refuse)


def lines(caplog):
    return [record.getMessage() for record in caplog.records if record.name == LOGGER_NAME]


@pytest.mark.parametrize("error, cause", [
    (OperationalBlock("object_storage_unavailable"), "OperationalBlock:object_storage_unavailable"),
    (ProviderError(PROVIDER_TEXT, 503), "ProviderError:http_503"),
    (Missing(PROVIDER_TEXT), "Missing"),
    (TimeoutError(PROVIDER_TEXT), "TimeoutError"),
])
def test_a_failed_transfer_keeps_its_cause_and_never_the_message(tmp_path, monkeypatch, caplog, error, cause):
    service = local_app(tmp_path, TOKEN).state.intake
    p = principal()
    item_id = queued(service, p, image_bytes())
    moment = stepped_clock(service, monkeypatch)
    failing_reads(service, monkeypatch, error)
    caplog.set_level(logging.WARNING, logger=LOGGER_NAME)

    IntakeWorker(service).drain(p)
    saved = service.item(p, item_id)
    assert saved["state"] == "waiting"
    # What the person is told is unchanged; the cause is beside it.
    assert saved["error"] == {
        "code": "transfer_failed", "action": "retry", "retryable": True, "cause": cause,
        "message": "Could not finish this transfer. Retry when access and connection are available.",
    }
    [line] = lines(caplog)
    fields = dict(part.split("=", 1) for part in line.split(": ", 1)[1].split(" "))
    assert line.startswith("Intake stage attempt failed: ")
    assert fields["target"] == item_id and fields["attempt"] == "1" and fields["next"] == "waiting"
    assert fields["code"] == "transfer_failed" and fields["cause"] == cause
    # Where: staging was entered in bulk_intake.stage, and the last line of this package the error
    # passed is the read inside it (the failing read itself is the test's, outside the package).
    assert re.fullmatch(r"bulk_intake\.stage:[0-9]+", fields["entered"])
    assert re.fullmatch(r"bulk_intake\.genexpr:[0-9]+", fields["raised"])

    for _ in range(3):
        moment[0] += 400
        IntakeWorker(service).drain(p)
    saved = service.item(p, item_id)
    assert saved["state"] == "needs_attention" and saved["error"]["cause"] == cause
    assert [re.search(r"attempt=(\d) next=(\w+)", line).groups() for line in lines(caplog)] == [
        ("1", "waiting"), ("2", "waiting"), ("3", "waiting"), ("4", "needs_attention")]
    # Nothing a provider wrote is kept: not in the log, the photo's record or the job's.
    job = next(d for d in service.repo.documents(p.scope, "intake_job") if d.get("target") == item_id)
    assert job["error"] == saved["error"]
    kept = "\n".join(lines(caplog)) + json.dumps([saved, job])
    for word in ("https://", "X-Signature", "3f9d2c", "key-7719", "denied"):
        assert word not in kept


def test_a_checksum_mismatch_is_told_apart_from_a_storage_failure(tmp_path, caplog):
    """Both end in transfer_failed. The cause says which: a ValueError raised in staging itself."""
    service = local_app(tmp_path, TOKEN).state.intake
    p = principal()
    item_id = queued(service, p, image_bytes(), declared=b"other bytes")
    caplog.set_level(logging.WARNING, logger=LOGGER_NAME)
    IntakeWorker(service).drain(p)
    assert service.item(p, item_id)["error"]["cause"] == "ValueError"
    [line] = lines(caplog)
    entered, raised = re.search(r"entered=(\S+) raised=(\S+)", line).groups()
    assert entered == raised and re.fullmatch(r"bulk_intake\.stage:[0-9]+", raised)


def test_a_rejected_photo_keeps_its_own_problem_and_is_logged(tmp_path, caplog):
    """A photo the decoder refuses already says why to the person; its record does not change."""
    service = local_app(tmp_path, TOKEN).state.intake
    p = principal()
    item_id = queued(service, p, b"not an image")
    caplog.set_level(logging.WARNING, logger=LOGGER_NAME)
    IntakeWorker(service).drain(p)
    saved = service.item(p, item_id)
    assert saved["state"] == "needs_attention"
    assert saved["error"] == {
        "code": "image_rejected", "action": "replace", "retryable": False,
        "message": "This photo could not be read. Upload it again or choose another file.",
    }
    [line] = lines(caplog)
    assert f"target={item_id} attempt=1 next=needs_attention code=image_rejected cause=ValueError " in line


def test_the_cause_is_fixed_codes_whatever_the_exception_holds():
    from specimen_digitization.application.intake_worker import failure_cause

    def raised(error):
        try:
            raise error
        except Exception as caught:
            return failure_cause(caught)

    class Awkward(Exception):
        @property
        def code(self):
            raise RuntimeError(PROVIDER_TEXT)

    google_like = type("Forbidden", (Exception,), {"code": http.HTTPStatus.FORBIDDEN})
    assert raised(google_like(PROVIDER_TEXT))[0] == "Forbidden:http_403"
    assert raised(ProviderError(PROVIDER_TEXT, 429))[0] == "ProviderError:http_429"
    # A status is a status only as a number in range; a flag or a string is not one.
    assert raised(type("Odd", (Exception,), {"code": True})())[0] == "Odd"
    assert raised(type("Odd", (Exception,), {"status_code": "503 " + PROVIDER_TEXT})())[0] == "Odd"
    assert raised(type("Odd", (Exception,), {"code": 9000})())[0] == "Odd"
    # A block is a code by contract; one that is not a code is not repeated.
    assert raised(OperationalBlock("image_codec_codec_wall_timeout"))[0] == (
        "OperationalBlock:image_codec_codec_wall_timeout")
    assert raised(OperationalBlock(PROVIDER_TEXT))[0] == "OperationalBlock:unrecognized"
    # Reading the exception can itself fail; recording never does.
    assert raised(Awkward(PROVIDER_TEXT)) == ("Awkward", "unrecognized", "unrecognized")
    for error in (google_like(PROVIDER_TEXT), ProviderError(PROVIDER_TEXT, 503), ValueError(PROVIDER_TEXT),
                  OperationalBlock(PROVIDER_TEXT), Awkward(PROVIDER_TEXT)):
        cause, entered, last = raised(error)
        assert re.fullmatch(r"[A-Za-z0-9_:]+", cause)
        # Raised in this test, outside the package: no place in the package to name.
        assert (entered, last) == ("unrecognized", "unrecognized")


def noise_png():
    """Noise that no encoder shrinks, a 4.4 megapixel photo read without the fitting decoder. Its size
    depends on the encoder's build: 13,991,275 bytes (13.3 MiB, 14 chunks) with Pillow's zlib-ng, which
    codes noise at more than 8 bits a byte; about 12.6 MiB (13 chunks) if the encoder stores it as it is."""
    size = (2600, 1700)
    out = io.BytesIO()
    Image.frombytes("RGB", size, random.Random(20261204).randbytes(size[0] * size[1] * 3)).save(
        out, "PNG", compress_level=1)
    return out.getvalue(), "image/png", size


def detailed_jpeg():
    """An 18.2 megapixel frame of fine detail, over 12 MiB as a JPEG: like the museum's frames it is
    fitted by the decoder, and its first fitted copy is over the 25 MB limit, so it is fitted again."""
    tile = Image.frombytes("RGB", (2600, 1750), random.Random(7).randbytes(2600 * 1750 * 3))
    out = io.BytesIO()
    tile.resize((5200, 3500), Image.Resampling.BICUBIC).save(out, "JPEG", quality=92)
    return out.getvalue(), "image/jpeg", (5200, 3500)


def send(client, batch, data, media_type, name):
    """As the app sends a file: declared whole, then 1 MiB chunks each at its offset."""
    added = client.post(ROOT + f"/drafts/{batch['id']}/items", headers=HEADERS, json={
        "client_id": name, "filename": name, "media_type": media_type, "size_bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(), "photo_sensitive": False,
        "source": {"provider": "files"},
    })
    assert added.status_code == 200, added.text
    item = added.json()
    for offset in range(0, len(data), MIB):
        sent = client.put(ROOT + f"/items/{item['id']}/content", content=data[offset:offset + MIB],
                          headers={**HEADERS, "Upload-Offset": str(offset)})
        assert sent.status_code == 200, sent.text
        assert sent.json()["offset"] == min(offset + MIB, len(data))
    return item


def worker_staged(app, monkeypatch):
    """Production's shape: saving queues the staging and a worker does it. The local app otherwise
    stages inside the save request."""
    service = app.state.intake
    monkeypatch.setattr(service, "synthetic", False)
    monkeypatch.setattr(service, "dispatch_intake", lambda p: {"status": "requested"})
    return service


def without_address_space_limit(monkeypatch):
    from specimen_digitization.application import image_codecs

    if sys.platform == "darwin":  # No address-space limit to set there.
        original = image_codecs.decode_image
        monkeypatch.setattr(image_codecs, "decode_image", lambda data, hint, active, **kwargs: original(
            data, hint, active.model_copy(update={"require_memory_limit": False}), **kwargs))


def state_of(client, batch, item):
    listed = client.get(ROOT + f"/drafts/{batch['id']}/items", headers=HEADERS)
    assert listed.status_code == 200, listed.text
    return next(row for row in listed.json()["items"] if row["id"] == item["id"])


@pytest.mark.parametrize("photo", [noise_png, detailed_jpeg])
def test_a_photo_sent_in_thirteen_or_more_chunks_is_staged_whole_by_the_worker(tmp_path, monkeypatch, photo):
    data, media_type, size = photo()
    assert 12 * MIB < len(data) <= 25_000_000
    without_address_space_limit(monkeypatch)
    app = local_app(tmp_path, TOKEN)
    service, p = worker_staged(app, monkeypatch), principal()
    with TestClient(app) as client:
        batch = draft(client)
        item = send(client, batch, data, media_type, "large")
        assert len(service.item(p, item["id"])["chunks"]) == -(-len(data) // MIB) >= 13
        saved = client.post(ROOT + f"/items/{item['id']}/save", headers=HEADERS)
        assert saved.status_code == 200, saved.text
        # The save only queued it; the worker ran after the response.
        assert saved.json()["state"] == "checking"
        after = state_of(client, batch, item)
        assert after["state"] == "ready" and after["error"] is None
    staged = service.item(p, item["id"])
    # Whole: the stored original is the file's own bytes.
    assert service.blobs.get(staged["asset"]["blob_ref"]) == data
    if media_type == "image/png":
        assert (staged["asset"]["width"], staged["asset"]["height"]) == size
        assert staged["asset"]["processing_derivative"] is None
    else:
        fitted = staged["asset"]["processing_derivative"]
        assert (fitted["source_width"], fitted["source_height"]) == size
        # Fitted twice: once to 16 megapixels, then smaller, because that copy was over 25 MB.
        assert staged["asset"]["width"] * staged["asset"]["height"] < 12_000_000
        assert len(service.blobs.get(fitted["blob_ref"])) <= 25_000_000


def test_a_failed_large_photo_is_retried_from_the_draft_without_sending_it_again(tmp_path, monkeypatch, caplog):
    data, media_type, _ = noise_png()
    app = local_app(tmp_path, TOKEN)
    service, p = worker_staged(app, monkeypatch), principal()
    moment = stepped_clock(service, monkeypatch)
    caplog.set_level(logging.WARNING, logger=LOGGER_NAME)
    with TestClient(app) as client:
        batch = draft(client)
        item = send(client, batch, data, media_type, "large")
        with monkeypatch.context() as outage:
            failing_reads(service, outage, ProviderError(PROVIDER_TEXT, 503))
            assert client.post(ROOT + f"/items/{item['id']}/save", headers=HEADERS).status_code == 200
            for _ in range(3):
                moment[0] += 400
                IntakeWorker(service).drain(p)
        failed = state_of(client, batch, item)
        assert failed["state"] == "needs_attention"
        assert (failed["error"]["code"], failed["error"]["cause"]) == ("transfer_failed", "ProviderError:http_503")
        assert len(lines(caplog)) == 4
        # A draft cannot be submitted with it, so the retry is the way on.
        current = client.get(ROOT + f"/drafts/{batch['id']}", headers=HEADERS).json()
        refused = client.post(ROOT + f"/drafts/{batch['id']}/submit", headers=HEADERS,
                              json={"expected_revision": current["revision"], "item_ids": [item["id"]]})
        assert refused.status_code == 409, refused.text
        # A retry while the fault lasts is one more attempt, not four.
        moment[0] += 400
        with monkeypatch.context() as outage:
            failing_reads(service, outage, ProviderError(PROVIDER_TEXT, 503))
            assert client.post(ROOT + f"/items/{item['id']}/retry", headers=HEADERS).status_code == 200
        assert state_of(client, batch, item)["state"] == "needs_attention"
        assert "attempt=5 next=needs_attention" in lines(caplog)[4] and len(lines(caplog)) == 5
        # The retry sends no bytes: the chunks are still stored.
        moment[0] += 400
        retried = client.post(ROOT + f"/items/{item['id']}/retry", headers=HEADERS)
        assert retried.status_code == 200, retried.text
        after = state_of(client, batch, item)
        assert after["state"] == "ready" and after["error"] is None
    staged = service.item(p, item["id"])
    assert service.blobs.get(staged["asset"]["blob_ref"]) == data
    assert len(lines(caplog)) == 5
