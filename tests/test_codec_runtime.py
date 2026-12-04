"""Optional real codecs through upload, worker, retained pixels and restart."""

import hashlib
import io
import sys
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from test_application import HEADERS, PREFIX, TOKEN, SYNTHETIC_COLLECTION
from test_image_codecs import heic, dng
from specimen_digitization.application.api import create_app, SYNTHETIC_TEXT, SYNTHETIC_ORG
from specimen_digitization.application.collection_profiles import published_registry
from specimen_digitization.application.image_codecs import CodecPolicy
from specimen_digitization.application.collection_runtime import application_registry
from specimen_digitization.application.storage import SQLiteRepository, LocalBlobs
from specimen_digitization.application.workflow import SyntheticAdapters, crop_bytes
from specimen_digitization.application.domain import Scope


def codec_app(root, enable=True):
    registry = application_registry(True)
    registry = registry.model_copy(
        update={
            "bindings": {SYNTHETIC_COLLECTION: "insects"},
            "profiles": tuple(
                profile.model_copy(
                    update={
                        "allowed_input_formats": ("JPEG", "PNG", "TIFF", "HEIC", "DNG")
                    }
                )
                for profile in registry.profiles
            )
        }
    )
    blobs = LocalBlobs(root / "blobs")
    repo = SQLiteRepository(root / "state.db")
    return create_app(
        mode="synthetic",
        repository=repo,
        blobs=blobs,
        adapters=SyntheticAdapters(blobs, SYNTHETIC_TEXT),
        token=TOKEN,
        profile_registry=registry,
        codec_policy=CodecPolicy(
            enable_heic=enable,
            approved_raw_families=("DNG",) if enable else (),
            require_memory_limit=False,
        ),
    )


def upload_codec(http, data, media, **dimensions):
    batch = http.post(
        PREFIX + "/batches",
        headers={**HEADERS, "Idempotency-Key": str(uuid4())},
        json={"collection_id": SYNTHETIC_COLLECTION, "display_name": "Synthetic codec"},
    ).json()
    response = http.post(
        PREFIX + "/batches/" + batch["batch_id"] + "/items",
        headers={**HEADERS, "Idempotency-Key": str(uuid4())},
        json={
            "client_item_id": str(uuid4()),
            "filename": "synthetic-codec",
            "media_type": media,
            "size_bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            **dimensions,
        },
    )
    assert response.status_code == 200, response.text
    item = response.json()
    chunk = http.put(item["upload_url"], headers=HEADERS, content=data).json()
    return http.post(
        PREFIX + "/uploads/" + item["upload_id"] + "/complete",
        headers={**HEADERS, "Idempotency-Key": str(uuid4())},
        json={"expected_revision": chunk["revision"]},
    )


@pytest.mark.parametrize("family", ["HEIC", "DNG"])
@pytest.mark.parametrize("orientation", [1, 3, 6, 8])
def test_real_optional_codec_intake_worker_crop_and_restart(
    tmp_path, family, orientation
):
    data = heic(orientation) if family == "HEIC" else dng(orientation)
    if family == "DNG":
        pytest.importorskip("rawpy")
    app = codec_app(tmp_path)
    with TestClient(app) as http:
        response = upload_codec(
            http, data, "image/heic" if family == "HEIC" else "image/dng"
        )
        assert response.status_code == 200, response.text
        row = response.json()
        path = PREFIX + "/specimens/" + row["specimen_id"]
        work = http.get(path + "/workspace", headers=HEADERS).json()
        assert work["disposition"] == "needs_human_review", work["blocker"]
        assert work["asset"]["sha256"] == hashlib.sha256(data).hexdigest()
        assert work["asset"]["pixel_basis"] == (
            "decoded_heif_primary_pixel_edges"
            if family == "HEIC"
            else "raw_active_area_pixel_edges"
        )
        access_path = PREFIX + "/assets/" + work["asset"]["id"] + "/access"
        access = http.get(access_path, headers=HEADERS).json()
        assert http.get(access["url"], headers=HEADERS).content == data
        view = http.get(access["view_url"], headers=HEADERS).content
        assert (
            hashlib.sha256(view).hexdigest()
            == work["asset"]["view_derivative"]["derivative_sha256"]
        )
        scope = Scope(
            organization_id=row["organization_id"], collection_id=row["collection_id"]
        )
        specimen = app.state.workflow.repository.get(scope, row["specimen_id"])
        pixels = crop_bytes(app.state.workflow.blobs, specimen, specimen.run.regions[0])
        assert Image.open(io.BytesIO(pixels)).size == (
            specimen.asset.width,
            specimen.asset.height,
        )
    restarted = codec_app(tmp_path)
    with TestClient(restarted) as http:
        restored = http.get(path + "/workspace", headers=HEADERS).json()
        assert restored["asset"] == work["asset"]
        approved = http.post(
            path + "/decisions",
            headers=HEADERS,
            json={
                "kind": "approve",
                "reason": "Synthetic codec evidence inspected",
                "expected_revision": restored["revision"],
                "base_record_version_id": restored["record_version_id"],
            },
        )
        assert (
            approved.status_code == 200 and approved.json()["disposition"] == "cleared"
        ), approved.text


def test_disabled_codec_retains_upload_without_specimen(tmp_path):
    app = codec_app(tmp_path, False)
    with TestClient(app) as http:
        result = upload_codec(http, b"fake heic", "image/heic")
        assert (
            result.status_code == 503
            and result.json()["error"]["message"] == "image_codec_codec_disabled"
        )
        with app.state.workflow.repository.connect() as db:
            assert db.execute("SELECT count(*) FROM records").fetchone()[0] == 0


def published_codec_app(root, *, approved=False, resolved=True, **kwargs):
    registry = published_registry(
        {SYNTHETIC_COLLECTION: "insects"} if resolved else {}, environ={}
    )
    insects = registry.resolve("insects").profile
    assert insects.id == "zoology_insects_slides"
    assert insects.allowed_input_formats == ("JPEG", "PNG")
    if approved:
        # A fixture profile; the published Insects policy remains unchanged.
        registry = registry.model_copy(update={"profiles": tuple(
            profile.model_copy(update={"allowed_input_formats": ("JPEG", "PNG", "HEIC")})
            for profile in registry.profiles
        )})
    blobs = LocalBlobs(root / "blobs")
    return create_app(
        mode="emulator",
        repository=SQLiteRepository(root / "state.db"),
        blobs=blobs,
        adapters=SyntheticAdapters(blobs, SYNTHETIC_TEXT),
        identity_verifier=lambda *_: "codec-reviewer",
        memberships=lambda _: [dict(organization_id=SYNTHETIC_ORG,
            collection_id=SYNTHETIC_COLLECTION, role="reviewer", can_view_sensitive=True)],
        profile_registry=registry,
        **kwargs,
    )


@pytest.fixture
def host_heic_decode(monkeypatch):
    """Keep real child decoding; only macOS needs the existing RLIMIT_AS exception.

    No codec policy is injected into the API. The strict default-policy test
    below separately exercises memory enforcement on Linux.
    """
    from specimen_digitization.application import image_codecs, image_preflight

    decode = image_codecs.decode_image
    policies = []

    def on_host(data, hint, policy, **kwargs):
        policies.append(policy)
        if sys.platform == "darwin":
            policy = policy.model_copy(update={"require_memory_limit": False})
        return decode(data, hint, policy, **kwargs)

    monkeypatch.setattr(image_codecs, "decode_image", on_host)
    monkeypatch.setattr(image_preflight, "decode_image", on_host)
    return policies


def assert_heic_upload(app, data):
    with TestClient(app) as http:
        response = upload_codec(http, data, "image/heic")
        assert response.status_code == 200, response.text
        scope = Scope(organization_id=SYNTHETIC_ORG, collection_id=SYNTHETIC_COLLECTION)
        specimen = app.state.workflow.repository.get(scope, response.json()["specimen_id"])
        assert specimen.asset.pixel_basis == "decoded_heif_primary_pixel_edges"
        assert specimen.asset.processing_derivative["actual_format"] == "HEIC"


def test_profile_approved_heic_upload_without_injected_policy(tmp_path, host_heic_decode):
    assert_heic_upload(published_codec_app(tmp_path, approved=True), heic())
    # Legacy completion holds a fitted original to registration's 40 MP ceiling.
    from specimen_digitization.application.image_quality import ImageLimits

    assert host_heic_decode == [CodecPolicy(enable_heic=True, fit_source_limits=ImageLimits())]


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS cannot enforce RLIMIT_AS")
def test_profile_approved_heic_upload_with_strict_runtime_defaults(tmp_path):
    assert_heic_upload(published_codec_app(tmp_path, approved=True), heic())


@pytest.mark.parametrize("resolved", [True, False])
def test_published_insects_or_unresolved_heic_keeps_exact_refusal(tmp_path, resolved):
    with TestClient(published_codec_app(tmp_path, resolved=resolved)) as http:
        response = upload_codec(http, heic(), "image/heic")
        assert response.status_code == 503, response.text
        assert response.json()["error"]["message"] == "image_codec_codec_disabled"
        with http.app.state.workflow.repository.connect() as db:
            assert db.execute("SELECT count(*) FROM records").fetchone()[0] == 0


@pytest.mark.parametrize("approved,enabled,resolved", [
    (True, False, True), (False, True, True), (True, True, False),
])
def test_upload_and_preflight_require_both_profile_and_injected_approval(
    tmp_path, approved, enabled, resolved
):
    app = published_codec_app(tmp_path, approved=approved, resolved=resolved,
        codec_policy=CodecPolicy(enable_heic=enabled, require_memory_limit=False))
    with TestClient(app) as http:
        response = upload_codec(http, b"not decoded", "image/heic")
        assert response.status_code == 503
        assert response.json()["error"]["message"] == "image_codec_codec_disabled"
        preflight = http.post(
            PREFIX + "/images/preflight?collection_id=" + SYNTHETIC_COLLECTION,
            headers={**HEADERS, "Content-Type": "image/heic"}, content=b"not decoded",
        )
        assert preflight.status_code == 200
        assert preflight.json()["decode"]["reason"] == "codec_disabled"


@pytest.mark.parametrize("family", ["JPEG", "PNG"])
def test_published_insects_raster_upload_unchanged(tmp_path, family):
    output = io.BytesIO()
    Image.new("RGB", (96, 64), "green").save(output, format=family)
    with TestClient(published_codec_app(tmp_path)) as http:
        response = upload_codec(http, output.getvalue(), "image/" + family.lower())
        assert response.status_code == 200, response.text


@pytest.mark.parametrize("approved,resolved", [(True, True), (False, True), (True, False)])
def test_preflight_uses_resolved_profile_formats(tmp_path, host_heic_decode, approved, resolved):
    with TestClient(published_codec_app(tmp_path, approved=approved, resolved=resolved)) as http:
        response = http.post(
            PREFIX + "/images/preflight?collection_id=" + SYNTHETIC_COLLECTION,
            headers={**HEADERS, "Content-Type": "image/heic"}, content=heic(),
        )
        assert response.status_code == 200, response.text
        body = response.json()
        if approved and resolved:
            assert body["decode"]["status"] == "decoded", body
            assert body["actual_format"] == "HEIC"
        else:
            assert body["decode"]["reason"] == "codec_disabled"
            assert body["status"] == "blocked"
        assert body["specimen_created"] is False


INTAKE_ROOT = PREFIX + "/collections/" + SYNTHETIC_COLLECTION + "/intake"


def stage_heic_draft(http, data):
    """The app's bulk intake path: draft, item, bytes, save (bulk_intake.stage)."""
    batch = http.post(INTAKE_ROOT + "/drafts", headers=HEADERS, json={"client_id": "heic-draft"})
    assert batch.status_code == 200, batch.text
    item = http.post(INTAKE_ROOT + f"/drafts/{batch.json()['id']}/items", headers=HEADERS, json={
        "client_id": "heic-photo", "filename": "label.heic", "media_type": "image/heic",
        "size_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
        "photo_sensitive": False, "source": {"provider": "files"},
    })
    assert item.status_code == 200, item.text
    item = item.json()
    content = http.put(INTAKE_ROOT + f"/items/{item['id']}/content", headers=HEADERS, content=data)
    assert content.status_code == 200, content.text
    return http.post(INTAKE_ROOT + f"/items/{item['id']}/save", headers=HEADERS)


@pytest.mark.parametrize("approved,resolved", [(True, True), (False, True), (True, False)])
def test_bulk_intake_stage_uses_resolved_profile_formats(tmp_path, host_heic_decode, approved, resolved):
    from specimen_digitization.application.domain import Principal
    from specimen_digitization.application.workflow import OperationalBlock

    app = published_codec_app(tmp_path, approved=approved, resolved=resolved)
    # A refused HEIC never reaches the decoder, so those cases need no codec in the test environment.
    data = heic() if approved and resolved else b"not decoded"
    with TestClient(app) as http:
        saved = stage_heic_draft(http, data)
        assert saved.status_code == 200, saved.text
        assert saved.json()["state"] == "checking"
    # Outside synthetic mode the intake worker stages the saved bytes (intake_worker.py).
    principal = Principal(user_id="codec-reviewer", role="reviewer",
                          scope=Scope(organization_id=SYNTHETIC_ORG, collection_id=SYNTHETIC_COLLECTION))
    if approved and resolved:
        app.state.intake.stage(principal, saved.json()["id"])
        assert app.state.intake.item(principal, saved.json()["id"])["state"] == "ready"
        assert host_heic_decode[-1].enable_heic is True
    else:
        with pytest.raises(OperationalBlock, match="image_codec_codec_disabled"):
            app.state.intake.stage(principal, saved.json()["id"])
        assert [policy.enable_heic for policy in host_heic_decode] == [False]


@pytest.mark.parametrize("approved,resolved", [(True, True), (False, True), (True, False)])
def test_intake_service_codec_policy_follows_the_collection_profile(tmp_path, approved, resolved):
    from types import SimpleNamespace

    app = published_codec_app(tmp_path, approved=approved, resolved=resolved)
    principal = SimpleNamespace(scope=Scope(organization_id=SYNTHETIC_ORG, collection_id=SYNTHETIC_COLLECTION))
    assert app.state.intake.scope_codec_policy(principal).enable_heic is (approved and resolved)


@pytest.fixture
def decoder_policies(monkeypatch):
    """Record the policy each intake path hands the decoder, without any optional codec installed.

    The real decoder is then asked with HEIC switched off, so every case ends in the same refusal on
    every host: these tests prove routing, and the in-image check proves decoding.
    """
    from specimen_digitization.application import image_codecs, image_preflight

    decode = image_codecs.decode_image
    policies = []

    def recording(data, hint, policy, **kwargs):
        policies.append(policy)
        return decode(data, hint, policy.model_copy(update={"enable_heic": False}), **kwargs)

    monkeypatch.setattr(image_codecs, "decode_image", recording)
    monkeypatch.setattr(image_preflight, "decode_image", recording)
    return policies


ROUTING = [(True, True, None, True), (False, True, None, False), (True, False, None, False),
           # An operator's base policy that disables HEIC wins over an approving profile.
           (True, True, CodecPolicy(enable_heic=False), False)]


@pytest.mark.parametrize("approved,resolved,base,expected", ROUTING)
def test_bulk_staging_hands_the_collection_policy_to_the_decoder(tmp_path, decoder_policies, approved,
                                                                 resolved, base, expected):
    from specimen_digitization.application.domain import Principal
    from specimen_digitization.application.workflow import OperationalBlock

    extra = {} if base is None else {"codec_policy": base}
    app = published_codec_app(tmp_path, approved=approved, resolved=resolved, **extra)
    with TestClient(app) as http:
        saved = stage_heic_draft(http, b"not decoded")
        assert saved.status_code == 200, saved.text
    principal = Principal(user_id="codec-reviewer", role="reviewer",
                          scope=Scope(organization_id=SYNTHETIC_ORG, collection_id=SYNTHETIC_COLLECTION))
    with pytest.raises(OperationalBlock, match="image_codec_codec_disabled"):
        app.state.intake.stage(principal, saved.json()["id"])
    assert [policy.enable_heic for policy in decoder_policies] == [expected]


@pytest.mark.parametrize("approved,resolved,base,expected", ROUTING)
def test_source_preview_hands_the_collection_policy_to_the_decoder(tmp_path, decoder_policies, approved,
                                                                   resolved, base, expected):
    from types import SimpleNamespace

    extra = {} if base is None else {"codec_policy": base}
    app = published_codec_app(tmp_path, approved=approved, resolved=resolved, **extra)
    app.state.intake.sources.url_reader = SimpleNamespace(read=lambda url: (b"not decoded", "image/heic"))
    with TestClient(app, raise_server_exceptions=False) as http:
        result = http.post(INTAKE_ROOT + "/source-preview", headers=HEADERS,
                           json={"provider": "url", "url": "https://public.example/photo.heic"})
    assert result.status_code != 200
    assert [policy.enable_heic for policy in decoder_policies] == [expected]
