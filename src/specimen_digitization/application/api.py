"""Authenticated version-one API shared by Flutter and local end-to-end tests."""

from __future__ import annotations
import asyncio
import hashlib
import hmac
import io
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from fastapi import BackgroundTasks, Depends, FastAPI, Header, Query, Request
from fastapi.responses import JSONResponse, Response
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import Field
from PIL import Image, UnidentifiedImageError

from .reading_units import UNITS
from .domain import (
    Asset,
    AuditEvent,
    Evidence,
    FieldValue,
    ValueState,
    Principal,
    Profile,
    Record,
    Region,
    Run,
    Scope,
    Specimen,
    uid,
)
from .collection_runtime import application_registry
from .source_import import FromSourceInput
from .image_quality import ImageLimits, orientation_view
from .classification import ManualSelection
from .evidence_runtime import phase_artifact, refresh_review_evidence, apply_phase_gate
from .active_graph import (
    GraphTooLarge,
    WorkspaceTooLarge,
    WORKSPACE_LIMIT,
    GRAPH_LIMIT,
    encoded,
    save_recoverably,
)
from .evidence_runtime import read_authority_result, read_artifact
from .integrity import EvidenceIntegrityError, verify_evidence
from .lane import (
    LaneConflict,
    approve,
    cleared_by,
    processable,
    queue,
    queue_on_intake,
    refuse_sensitive,
    run_status,
)
from .policy import finalize
from .reliability import has_active_lease
from .production import actor_uid, verified_actor_context
from .storage import (
    Conflict,
    LocalBlobs,
    Missing,
    SQLiteRepository,
    SnapshotTooLarge,
    digest,
    work_available_at,
)
from .workflow import (
    FIELD_RESEARCH,
    OperationalBlock,
    SyntheticAdapters,
    Workflow,
    reconcilable_step,
    requeue_completed_field_research,
    can_reassess_locations,
    requeue_location_reassessment,
    current_human_location_fields,
)

SYNTHETIC_ORG = "00000000-0000-4000-8000-000000000001"
SYNTHETIC_COLLECTION = "00000000-0000-4000-8000-000000000002"
SYNTHETIC_VALUES = {
    "fmnh_ins_number": "FMNH-INS 1000001",
    "collection_code": "SYNTHETIC",
    "country": "United States",
    "province_state": "Illinois",
    "county": "Cook",
    "city": "Chicago",
    "precise_location": "Synthetic teaching garden",
    "elevation_from_m": "180",
    "elevation_to_m": "181",
    "elevation_from_ft": "590.55",
    "elevation_to_ft": "593.83",
    "habitat": "Synthetic grassland",
    "collection_method": "Synthetic net",
    "date_visited_from": "2020-06-01",
    "date_visited_to": "2020-06-01",
    "collectors": "Synthetic Collector",
    "verbatim_dts": "Synthetic D/T/S",
    "taxon": "Danaus plexippus",
    "identified_by_irn": "synthetic:eparties:1",
    "date_identified": "2020-06-02",
}
SYNTHETIC_TEXT = "\n".join(f"{k}: {v}" for k, v in SYNTHETIC_VALUES.items())


class BatchInput(Record):
    sensitive: bool = Field(
        default=True, strict=True, exclude_if=lambda value: value is True
    )
    collection_id: str
    display_name: str = Field(min_length=1, max_length=200)
    acquisition_method: str = "files"


class ItemInput(Record):
    sensitive: bool = Field(
        default=True, strict=True, exclude_if=lambda value: value is True
    )
    client_item_id: str = Field(min_length=1, max_length=100)
    filename: str = Field(min_length=1, max_length=255)
    media_type: str
    size_bytes: int = Field(gt=0, le=25000000)
    width: int | None = Field(default=None, gt=0, le=20000)
    height: int | None = Field(default=None, gt=0, le=20000)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class RevisionInput(Record):
    expected_revision: int = Field(ge=1)
    reason: str = ""


class DecisionInput(RevisionInput):
    base_record_version_id: str
    kind: str
    target_id: str = ""
    before: dict = Field(default_factory=dict)
    after: dict = Field(default_factory=dict)
    evidence_ids: list[str] = Field(default_factory=list)


class RestoreVersionInput(Record):
    expected_revision: int = Field(strict=True, ge=1)
    base_record_version_id: str = Field(min_length=1, max_length=200)
    source_revision: int = Field(strict=True, ge=1)
    reset_to_initial: bool = Field(strict=True)
    reason: str = Field(min_length=1, max_length=4000)


class BatchDecisionInput(Record):
    """One decision inside a batch, addressed at its own record."""

    specimen_id: str = Field(min_length=1, max_length=100)
    expected_revision: int = Field(ge=1)
    base_record_version_id: str
    kind: str
    target_id: str = ""
    before: dict = Field(default_factory=dict)
    after: dict = Field(default_factory=dict)
    evidence_ids: list[str] = Field(default_factory=list)
    idempotency_key: str = Field(default="", max_length=200)


class DecisionBatchInput(Record):
    """Several decisions, one reviewer action, one round trip.

    The reason is the batch's, not the decision's: one reviewer action carries
    one reason, which is what the review surfaces already ask for. Decisions
    addressed at the same record are applied in the order they are listed,
    against the single revision named by the first of them.
    """

    reason: str = ""
    decisions: list[BatchDecisionInput] = Field(min_length=1, max_length=100)


class RegionsInput(RevisionInput):
    base_run_id: str
    regions: list[Region]


class ClassificationInput(RevisionInput):
    collection_id: str
    profile_collection_id: str = "insects"


class ActionInput(RevisionInput):
    action: str


# One monthly budget cap (cost meter, docs/execution/golive/TENANT_BUDGETS.md):
# the organization's (collection_id null) or one collection's, in micros; a null
# cap clears it. Both keys are required.
class TenantCapInput(Record):
    collection_id: str | None
    monthly_cap_micros: int | None = Field(..., strict=True, ge=0, le=2**53 - 1)


# The one role that may reconcile an unknown external outcome. It is the role the
# pilot administrator holds; no other membership role is stricter.
RECONCILE_ROLE = "admin"


def unknown_outcome_run_replaceable(run) -> bool:
    """Whether an administrator may start a new run in place of this one.

    The run is blocked by an unknown external outcome and a person cancelled
    it. A new run does not repeat the blocked step's effect: it starts from
    nothing, the cancelled run is kept (``previous_runs``) with its blocker and
    its unknown spend reserved in full, and every external step of a run is a
    model reading, a segmentation or a source lookup, none of which writes
    outside the application. Its own calls reserve and bill again. A run
    whose effect may still be running (an active lease) stays refused, as for
    every reprocess.
    """
    return (
        run.blocker == "external_outcome_unknown"
        and run.stage == "cancelled"
        and not has_active_lease(run)
    )


def pilot_corrections_allowed(run):
    """A malformed pilot marker never falls through to normal processing."""
    import re

    marker = run.dependencies.get("evidence_pilot")
    return (
        isinstance(marker, dict)
        and marker.get("version") == "evidence-pilot-v1"
        and set(marker) == {"version", "launch_sha256", "source_manifest_sha256", "profile_sha256", "runtime_pins_sha256"}
        and all(
            isinstance(marker.get(key), str)
            and re.fullmatch(r"[a-f0-9]{64}", marker[key])
            for key in ("launch_sha256", "source_manifest_sha256", "profile_sha256", "runtime_pins_sha256")
        )
        and digest({k: v for k, v in run.dependencies.items() if k != "evidence_pilot"}) == marker["runtime_pins_sha256"]
        and run.stage == "processing_blocked"
        and not run.profile_rules
        and run.risk_policy_snapshot.get("status") == "blocked"
        and not run.profile.institutional_policy_approved
        and not run.profile.semantics_confirmed
        and not run.human_approved
        and run.disposition is None
        and not has_active_lease(run)
    )


def verify_pilot_observation(specimen, observation, blobs):
    """Validate retained source bindings for a declaration, without clearance policy."""
    from .reading_declarations import effective_declarations
    from .workflow import crop_bytes

    try:
        if specimen.asset.processing_derivative:
            raise ValueError("Pilot requires original source pixels")
        region = next(r for r in specimen.run.regions if r.id == observation.region_id)
        if region.asset_id != specimen.asset.id:
            raise ValueError("Wrong source")
        raw = blobs.get(observation.raw_ref)
        if hashlib.sha256(raw).hexdigest() != observation.raw_sha256:
            raise ValueError("Changed observation")
        original = blobs.get(specimen.asset.blob_ref)
        if hashlib.sha256(original).hexdigest() != specimen.asset.sha256:
            raise ValueError("Changed source")
        expected = specimen.asset.sha256 if specimen.run.profile.synthetic else hashlib.sha256(
            crop_bytes(blobs, specimen, region)
        ).hexdigest()
        if observation.input_sha256 != expected:
            raise ValueError("Wrong observation input")
        if observation.input_asset_id not in {None, specimen.asset.id}:
            raise ValueError("Wrong observation asset")
        if observation.input_crop_ref and hashlib.sha256(blobs.get(observation.input_crop_ref)).hexdigest() != expected:
            raise ValueError("Changed input crop")
        effective_declarations(specimen, observation, blobs)
    except Exception as exc:
        raise EvidenceIntegrityError("evidence_integrity_failure") from exc


def classify_error(exc) -> tuple[int, str, str, str]:
    """Map one exception onto the status, code, category and message it reports.

    Lifted out of the application's exception handler so a batch entry that is
    refused names the same code the same decision would have named on its own
    endpoint. A second copy of this mapping would drift, and a reviewer reading
    "one record refused" would be told a different thing depending on how the
    decision was sent.
    """
    from .intake_sources import ImportProblem
    if isinstance(exc, ImportProblem):
        detail = exc.intake_problem
        return (503 if detail['retryable'] else 422, detail['code'], 'import', detail['message'])
    status, code, category, message = (
        503,
        "runtime_unavailable",
        "operational",
        "Runtime operation failed; inspect server configuration",
    )
    if isinstance(exc, PermissionError):
        status, code, category, message = (
            403,
            "access_denied",
            "authorization",
            "Access denied",
        )
        from .runtime_auth import EmailVerificationRequired

        if isinstance(exc, EmailVerificationRequired):
            code = "email_verification_required"
            message = "Verify your email and sign in again"
    elif isinstance(exc, Missing):
        status, code, category, message = (
            404,
            "not_found",
            "input",
            "Resource not found",
        )
    elif isinstance(exc, Conflict):
        status, code, category, message = (
            409,
            "revision_or_idempotency_conflict",
            "conflict",
            str(exc),
        )
        if isinstance(exc, LaneConflict):
            code = exc.code
    elif isinstance(exc, (ValueError, UnidentifiedImageError)):
        status, code, category, message = (
            422,
            "invalid_input",
            "input",
            str(exc)[:200],
        )
    elif isinstance(exc, (OperationalBlock, EvidenceIntegrityError)):
        message = str(exc)
    # Imported here rather than at module scope, as the handler did: the source
    # reader imports from this package, so a top-level import would be circular.
    from .source_reader import SourceObjectChanged

    if isinstance(exc, SourceObjectChanged):
        status, code, category = 422, "source_object_changed", "conflict"
    if isinstance(exc, SnapshotTooLarge):
        status, code, category = 413, "snapshot_too_large", "policy"
    if isinstance(exc, (GraphTooLarge, WorkspaceTooLarge)):
        status, code, category = (
            413,
            "workspace_artifact_required"
            if isinstance(exc, WorkspaceTooLarge)
            else "active_graph_limit_exceeded",
            "policy",
        )
    return status, code, category, message


def summary(specimen: Specimen, role: str = "viewer") -> dict:
    from .intake_progress import intake_progress
    from .review_summary import project_fields, review_summary

    run = specimen.run
    status = run_status(run)
    result = {
        "specimen_id": specimen.id,
        "asset_id": specimen.asset.id,
        "collection_id": specimen.scope.collection_id,
        "organization_id": specimen.scope.organization_id,
        "revision": specimen.version,
        "batch_id": specimen.batch_id,
        "filename": specimen.asset.filename,
        "created_at": specimen.created_at,
        "domain_created_at": specimen.created_at,
        "active_run_id": run.id,
        "record_version_id": f"{run.id}:{specimen.version}",
        "status": status,
        "stage": run.stage,
        "intake_progress": intake_progress(run),
        "disposition": run.disposition,
        "cleared_by": cleared_by(run.disposition, run.human_approved),
        "reason_codes": run.reasons,
        # The optional fields' doubts (plan WP K1): they hold no record, and they count for the
        # field's attention as reason_codes do.
        "open_reason_codes": run.open_reasons,
        "review_summary": review_summary(
            project_fields({
                key: value.model_dump(mode="json")
                for key, value in run.fields.items()
            }),
            [*run.reasons, *run.open_reasons],
        ),
        "blocker": run.blocker,
        "profile_id": run.profile.id,
        "profile_version": run.profile.version,
        "synthetic": run.profile.synthetic,
        "available_actions": (
            ["retry", "resume", "pause", "cancel", "reprocess"]
            if role in {"operator", "reviewer", "manager", "admin"}
            else []
        )
        + (
            [
                "field",
                "transcription",
                "reading_metadata",
                "coverage",
                "approve",
                "classification",
                "regions",
                "taxonomy_resolution",
                "authority_resolution",
                "capability_defer",
                "restore_version",
            ]
            if role in {"reviewer", "manager", "admin"}
            else []
        ),
    }

    if role in {"operator", "reviewer", "manager", "admin"} and can_reassess_locations(run, specimen=specimen):
        result["available_actions"].append("reassess_locations")
    if run.blocker == "external_outcome_unknown":
        result["available_actions"] = [
            action for action in result["available_actions"]
            if action not in {"retry", "resume", "reprocess", "restore_version"}
        ]
        # Only an administrator, and only where running the blocked step again
        # cannot repeat an effect (workflow.reconcilable_step).
        if role == RECONCILE_ROLE and reconcilable_step(run) is not None:
            result["available_actions"].append("reconcile")
        if role == RECONCILE_ROLE and unknown_outcome_run_replaceable(run):
            result["available_actions"].append("reprocess")
    from .human_field_carry import reprocess_hold

    if run.dependencies.get("human_review_field_locks") or reprocess_hold(specimen):
        result["available_actions"] = [action for action in result["available_actions"] if action != "reprocess"]
    if has_active_lease(run):
        result["available_actions"] = [
            action for action in result["available_actions"]
            if action not in {"retry", "resume", "reprocess", "restore_version"}
        ]
    if "evidence_pilot" in run.dependencies:
        result["available_actions"] = (
            ["field", "transcription", "reading_metadata", "coverage"]
            if role in {"reviewer", "manager", "admin"}
            and pilot_corrections_allowed(run)
            and not specimen.asset.processing_derivative
            else []
        )
    if (
        role in {"operator", "reviewer", "manager", "admin"}
        and run.stage == "pending"
        and not specimen.asset.sensitive
        and "evidence_pilot" not in run.dependencies
        and run.blocker is None
        and run.disposition is None
        and not has_active_lease(run)
    ):
        # A user may retry a worker start without resetting the existing run.
        # This names POST /specimens/{id}/process, not the run's retry action.
        result["available_actions"].append("start_processing")
    return result


def workspace(specimen: Specimen, role: str = "viewer") -> dict:
    run = specimen.run
    return dict(
        summary(specimen, role),
        history_through_revision=specimen.history_through_revision,
        audit_offset=specimen.audit_offset,
        history_url=f"/v1/organizations/{specimen.scope.organization_id}/specimens/{specimen.id}/history",
        asset=dict(specimen.asset.model_dump(), view_derivative=None)
        if "evidence_pilot" in run.dependencies else specimen.asset.model_dump(),
        run=run.model_dump(mode="json"),
        regions=[
            dict(
                r.model_dump(),
                region_id=r.id,
                bbox=[r.x, r.y, r.x + r.width, r.y + r.height],
            )
            for r in run.regions
        ],
        observations=[
            dict(o.model_dump(), observation_id=o.id, verbatim_text=o.literal_text)
            for o in run.observations
        ],
        transcriptions=[
            dict(
                t.model_dump(mode="json"),
                verbatim_text=t.text,
                state=t.value_state.value
                if t.value_state
                else "supported"
                if t.resolved
                else "unresolved",
            )
            for t in run.transcripts
        ],
        fields={
            k: dict(v.model_dump(mode="json"), value_state=v.state.value)
            for k, v in run.fields.items()
        },
        evidence=[dict(e.model_dump(), evidence_id=e.id) for e in run.evidence],
        validations=[
            {"rule_id": r, "severity": "hard", "outcome": "fail", "reason_code": r}
            for r in run.reasons
        ],
        decisions=[
            e.model_dump() for e in specimen.audit if e.action.startswith("review")
        ],
        events=[
            dict(e.model_dump(), sequence=specimen.audit_offset + i + 1)
            for i, e in enumerate(specimen.audit)
        ],
    )


def create_app(
    *,
    mode: str,
    repository,
    blobs,
    adapters,
    token: str | None = None,
    identity_verifier=None,
    memberships=None,
    origins: list[str] | None = None,
    profile_registry=None,
    risk_registry=None,
    classifier=None,
    authority_tools=None,
    authority_cost_reservations=None,
    codec_policy=None,
    source_registry=None,
    source_reader=None,
    worker_dispatcher=None,
    research_binding_repository=None,
    research_store_factory=None,
    research_version="v1",
    research_derivation_ready=None,
    schedule_derivation=None,
    research_capture_blobs=None,
    intake_dispatcher=None,
    intake_sources=None,
    intake_oauth_config=None,
    intake_secret_store=None,
) -> FastAPI:
    if mode not in {"synthetic", "emulator", "production"}:
        raise ValueError("Explicit application mode required")
    if mode == "production" and (
        isinstance(repository, SQLiteRepository)
        or isinstance(adapters, SyntheticAdapters)
    ):
        raise ValueError("Synthetic adapters forbidden in production")
    if mode == "production":
        from .runtime_config import exact_origins

        exact_origins(origins or [])
        if (
            identity_verifier is None
            or memberships is None
            or isinstance(blobs, LocalBlobs)
        ):
            raise ValueError(
                "Production requires identity, membership and cloud storage adapters"
            )
    if mode == "synthetic" and not token:
        raise ValueError("Synthetic bearer token required")
    app = FastAPI(
        title="Specimen Digitization",
        version="0.1",
        docs_url=None if mode == "production" else "/docs",
        redoc_url=None if mode == "production" else "/redoc",
        openapi_url=None if mode == "production" else "/openapi.json",
    )
    if mode == "production":

        @app.middleware("http")
        async def require_allowed_origin(request, call_next):
            origin = request.headers.get("origin")
            from urllib.parse import urlsplit
            picker_origins = {f'{u.scheme}://{u.netloc}' for value in (intake_oauth_config or {}).values()
                if (u := urlsplit(value['redirect_uri'])).scheme == 'https'}
            picker_callback = (request.url.path in {'/v1/intake/picker/selection', '/v1/intake/picker/bootstrap'}
                and request.method == 'POST' and origin in picker_origins)
            if origin is not None and origin not in origins and not picker_callback:
                return JSONResponse(
                    status_code=403,
                    headers={"Cache-Control": "no-store"},
                    content={"error": {
                        "code": "access_denied",
                        "category": "authorization",
                        "message": "Origin rejected",
                        "retryable": False,
                        "request_id": uid(),
                        "details": {},
                    }},
                )
            response = await call_next(request)
            response.headers["Cache-Control"] = "no-store"
            return response
    if origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            expose_headers=["X-Content-SHA256", "X-Specimen-Revision"],
            allow_methods=["GET", "POST", "PUT"],
            allow_headers=[
                "Authorization",
                "Content-Type",
                "Idempotency-Key",
                "Upload-Offset",
                "X-Firebase-AppCheck",
            ],
        )
    registry = profile_registry or application_registry(mode == "synthetic")
    workflow = Workflow(
        repository,
        blobs,
        adapters,
        profile_registry=registry,
        risk_registry=risk_registry,
        classifier=classifier,
        authority_tools=authority_tools,
        authority_cost_reservations=authority_cost_reservations,
    )

    def process_background(p, ident):
        actor_uid.set(p.user_id)
        try:
            workflow.drain(p, ident)
        except Conflict:
            pass  # Another fenced worker won; retained state is authoritative.

    def schedule_local(p, s, background_tasks):
        if mode == "synthetic" and s.run.stage not in {
            "finalized",
            "processing_blocked",
            "paused",
            "cancelled",
        }:
            background_tasks.add_task(process_background, p, s.id)
        elif mode != "synthetic" and work_available_at(s) is not None:
            start_worker(p.scope)

    # Outside synthetic mode the worker job does the processing (LANE.md T1).
    def start_worker(scope):
        from .lane_dispatch import dispatch_for_scope

        return dispatch_for_scope(worker_dispatcher, scope)

    def request_processing(s, actor):
        """Leave a new or resumed run pending; synthetic runs drain in-process."""
        if mode != "synthetic":
            queue(s, registry, actor)

    @app.exception_handler(Exception)
    async def errors(request, exc):
        status, code, category, message = classify_error(exc)
        return JSONResponse(
            status_code=status,
            content={
                "error": {
                    "code": code,
                    "category": category,
                    "message": message,
                    "retryable": status == 503,
                    "request_id": uid(),
                    "details": exc.details
                    if isinstance(exc, WorkspaceTooLarge)
                    else getattr(exc, 'intake_problem', {}),
                }
            },
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "invalid_input",
                    "category": "input",
                    "message": "Request does not match API schema",
                    "retryable": False,
                    "request_id": uid(),
                    "details": {},
                }
            },
        )

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": "http_error",
                    "category": "authorization"
                    if exc.status_code in {401, 403}
                    else "input",
                    "message": str(exc.detail),
                    "retryable": False,
                    "request_id": uid(),
                    "details": {},
                }
            },
        )

    # Known import failures must be handled inside CORS middleware so browser
    # clients can read their actionable recovery details.
    from .intake_sources import ImportProblem

    for handled in (
        ImportProblem,
        Conflict,
        Missing,
        PermissionError,
        ValueError,
        OperationalBlock,
        EvidenceIntegrityError,
        SnapshotTooLarge,
    ):
        app.add_exception_handler(handled, errors)

    def identity(
        authorization: str = Header(default=""),
        x_firebase_appcheck: str = Header(default=""),
    ):
        if not authorization.startswith("Bearer "):
            from fastapi import HTTPException

            raise HTTPException(401, "Bearer identity required")
        bearer = authorization[7:]
        if mode == "synthetic":
            if not hmac.compare_digest(bearer, token or ""):
                from fastapi import HTTPException

                raise HTTPException(401, "Invalid synthetic bearer")
            user = "synthetic-reviewer"
        else:
            if identity_verifier is None:
                raise OperationalBlock("firebase_identity_verifier_not_configured")
            user = identity_verifier(bearer, x_firebase_appcheck)
        actor_uid.set(user)
        return user

    def member_rows(user):
        if mode == "synthetic":
            return [
                {
                    "organization_id": SYNTHETIC_ORG,
                    "collection_id": SYNTHETIC_COLLECTION,
                    "role": "reviewer",
                    "can_view_sensitive": True,
                }
            ]
        return memberships(user)

    def principal(user, org, collection, write=False, review=False):
        actor_uid.set(user)
        row = next(
            (
                m
                for m in member_rows(user)
                if m["organization_id"] == org and m["collection_id"] == collection
            ),
            None,
        )
        if (
            row is None
            or (
                write
                and row["role"] not in {"operator", "reviewer", "manager", "admin"}
            )
            or (review and row["role"] not in {"reviewer", "manager", "admin"})
        ):
            raise PermissionError()
        return Principal(
            user_id=user,
            scope=Scope(organization_id=org, collection_id=collection),
            role=row["role"],
        )

    def sensitivity_access(user, p, sensitive):
        matching = [
            m
            for m in member_rows(user)
            if m["organization_id"] == p.scope.organization_id
            and m["collection_id"] == p.scope.collection_id
        ]
        if not matching or (
            sensitive is not False
            and not any(m.get("can_view_sensitive") is True for m in matching)
        ):
            raise PermissionError("Current membership does not permit this classification")

    def find(user, org, ident):
        for member in member_rows(user):
            if member["organization_id"] != org:
                continue
            p = principal(user, org, member["collection_id"])
            try:
                specimen = repository.get(p.scope, ident)
                sensitivity_access(user, p, specimen.asset.sensitive)
                return p, specimen
            except Missing:
                pass
        raise Missing(ident)

    def find_document(user, org, kind, ident):
        for member in member_rows(user):
            if member["organization_id"] == org:
                p = principal(user, org, member["collection_id"])
                try:
                    document = repository.document(p.scope, kind, ident)
                    sensitivity_access(user, p, document.get("sensitive", True))
                    return p, document
                except Missing:
                    pass
        raise Missing(ident)

    def key(value):
        if not value or len(value) > 200:
            raise ValueError("Idempotency-Key is required and at most 200 characters")
        return value

    prefix = "/v1/organizations/{organization_id}"

    @app.get("/v1/session")
    def session(user=Depends(identity)):
        members = member_rows(user)
        blockers = []
        if mode != "synthetic":
            # These are configuration blockers, not a live worker health check.
            # Reading a session must never start a job to establish readiness.
            if worker_dispatcher is None:
                blockers.append("worker_readiness_not_verified")
            for collection_id in {m["collection_id"] for m in members}:
                resolution = registry.resolve(collection_id)
                profile = resolution.profile
                if profile is None or profile.processing is None:
                    blockers.append("collection_processing_unconfigured")
                # PLAN 4.1 / G1 applies to the selected harness profile. It does
                # not grant institutional approval or change the stored flags.
                if profile is not None and not (
                    profile.harness_route or profile.institutional_policy_approved
                ):
                    blockers.append("institutional_policy_unapproved")
        return {
            "user_id": user,
            "mode": mode,
            "memberships": members,
            "persistence": "sqlite"
            if isinstance(repository, SQLiteRepository)
            else "sql_connect",
            "runtime_blockers": sorted(set(blockers)),
            "synthetic_token_required": mode == "synthetic",
        }

    @app.get(prefix + "/collections")
    def collections(organization_id: str, user=Depends(identity)):
        members = [m for m in member_rows(user) if m['organization_id'] == organization_id]
        if not members:
            # Catalog names are still organization information. Check the caller
            # before even asking the repository for another organization's tree.
            raise PermissionError()
        load_hierarchy = getattr(repository, 'collection_hierarchy', None)
        hierarchy = load_hierarchy(organization_id, user) if callable(load_hierarchy) else []
        authorized = {m['collection_id'] for m in members}
        hierarchy = [node for node in hierarchy if node['kind'] != 'testing' or node['collection_id'] in authorized]
        nodes = {node['collection_id']: node for node in hierarchy}
        if callable(load_hierarchy) and not authorized.issubset(nodes):
            raise OperationalBlock('collection_hierarchy_incomplete')
        preferred = next((node['collection_id'] for node in hierarchy
                          if node['collection_id'] in authorized and node['kind'] != 'testing'), None)
        return {
            "items": [
                {
                    "collection_id": m["collection_id"],
                    "display_name": m.get("collection_name") or m["collection_id"],
                    "parent_collection_id": nodes.get(m['collection_id'], {}).get('parent_collection_id'),
                    "kind": nodes.get(m['collection_id'], {}).get('kind', 'museum'),
                    "is_default": m['collection_id'] == preferred,
                    "role": m["role"],
                    "profiles": [p.model_dump(mode="json") for p in registry.profiles],
                    "profile_registry_version": registry.version,
                    "classification_nodes": [
                        node.model_dump(mode="json") for node in registry.nodes
                    ],
                }
                for m in members
            ],
            "hierarchy": hierarchy,
            "next_cursor": None,
        }

    def cost_administrator(user, organization_id):
        """An active administrator of any collection of the organization (RECONCILE_ROLE)."""
        actor_uid.set(user)
        if not any(
            m["organization_id"] == organization_id and m["role"] == RECONCILE_ROLE
            for m in member_rows(user)
        ):
            raise PermissionError("Costs need an administrator of a collection in this organization")

    def cap_administrator_collections(user, organization_id):
        """The collections of the organization the caller holds an active admin
        row in, in order. The monthly caps are read (GET .../costs) and set
        (PUT .../costs/caps) as the first one (TENANT_BUDGETS.md)."""
        return sorted(
            m["collection_id"]
            for m in member_rows(user)
            if m["organization_id"] == organization_id and m["role"] == RECONCILE_ROLE
            and m.get("active", True) is not False
        )

    @app.get(prefix + "/costs")
    def costs(
        organization_id: str,
        from_month: str | None = Query(default=None, alias="from"),
        to_month: str | None = Query(default=None, alias="to"),
        user=Depends(identity),
    ):
        """The organization's cost meter (docs/execution/golive/COST_METER.md)."""
        from datetime import datetime, timezone

        from .cost_ledger import cost_report, months_between

        cost_administrator(user, organization_id)
        last = to_month or datetime.now(timezone.utc).strftime("%Y-%m")
        first = from_month or last
        months_between(first, last)  # At most 24 whole months, in order (422).
        totals = getattr(repository, "cost_totals", None)
        if not callable(totals):
            raise OperationalBlock("cost_meter_unavailable")
        read = totals(organization_id, first, last)
        # How far the shared Google costs are allocated (cost_allocation); null
        # for a repository without the allocation read.
        status, meter = getattr(repository, "cost_allocation_status", None), None
        try:
            if callable(status):
                from .cost_allocation import meter as allocation_meter

                meter = allocation_meter(status(organization_id)["latest_occurred_at"], datetime.now(timezone.utc))
            report = cost_report(organization_id, first, last, read["collections"], read["groups"], meter)
        except (ValueError, KeyError, TypeError) as exc:
            code = "cost_collection_tree_invalid" if str(exc) == "collection_tree_cycle" else "cost_meter_unavailable"
            raise OperationalBlock(code) from exc
        return dict(report, **cost_caps(user, organization_id, first, last, read, report))

    def cost_caps(user, organization_id, first, last, read, report):
        """The monthly caps' positions for the current UTC month, whatever the
        range (TENANT_BUDGETS.md, COST_METER.md): spent is that month's cost
        entries, settled and held, rolled up the collection tree. Caps that
        cannot be read leave the report whole, with every cap null and
        caps_status "unavailable"."""
        from .tenant_budget import month_of, report_caps, utc_now

        try:
            reader = getattr(repository, "tenant_caps", None)
            if not callable(reader):
                raise OperationalBlock("cost_meter_unavailable")
            administered = cap_administrator_collections(user, organization_id)
            if not administered:
                raise PermissionError("No active administrator membership reads the caps")
            answer = reader(Scope(organization_id=organization_id, collection_id=administered[0]))
            if all(row["monthly_cap_micros"] is None for row in answer["caps"]):
                return {"caps_status": "ok"}  # No cap set: nothing more is read.
            month = month_of(utc_now())
            groups = read["groups"]
            if not first <= month <= last:
                groups = repository.cost_totals(organization_id, month, month)["groups"]
            positions = report_caps(answer, report["collections"], month, groups)
        except Exception as exc:  # noqa: BLE001 - the costs stand without their caps
            import logging

            logging.getLogger(__name__).warning("Cost caps not read: %s", type(exc).__name__)
            return {"caps_status": "unavailable"}
        if positions is None:
            return {"caps_status": "ok"}
        return {
            "organization_cap": positions["organization"],
            "collections": [dict(item, cap=positions["collections"].get(item["collection_id"]))
                for item in report["collections"]],
            "caps_status": "ok",
        }

    @app.post(prefix + "/costs/refresh")
    def refresh_costs(organization_id: str, user=Depends(identity)):
        """Start the worker job of each of the caller's collections in the organization,
        once per job; each drain sweeps the cost meter (cost_sweep)."""
        from .lane_dispatch import dispatcher_for_scope

        cost_administrator(user, organization_id)
        started, seen = False, set()
        for m in member_rows(user):
            if m["organization_id"] != organization_id:
                continue
            scope = Scope(organization_id=organization_id, collection_id=m["collection_id"])
            selected = dispatcher_for_scope(worker_dispatcher, scope)
            if selected is None or id(selected) in seen:
                continue
            seen.add(id(selected))
            started = selected.start().status == "requested" or started
        return {"started": started}

    def collection_codec_policy(collection_id):
        """Optional codecs follow the collection's published profile; an unresolved collection gets none."""
        from .image_codecs import codec_policy_for
        profile = registry.resolve(collection_id).profile
        return codec_policy_for(profile.allowed_input_formats if profile else (), codec_policy)

    @app.post(prefix + "/images/preflight")
    async def image_preflight(
        organization_id: str,
        collection_id: str,
        request: Request,
        user=Depends(identity),
    ):
        from .image_preflight import preflight_image
        from starlette.concurrency import run_in_threadpool

        principal(user, organization_id, collection_id, write=True)
        policy = collection_codec_policy(collection_id)
        content = bytearray()
        async for part in request.stream():
            if len(content) + len(part) > policy.limits.max_bytes:
                raise ValueError("Preflight image exceeds configured byte limit")
            content.extend(part)
        if not content:
            raise ValueError("Preflight image is empty")
        result = await run_in_threadpool(
            preflight_image,
            bytes(content),
            request.headers.get("Content-Type", "application/octet-stream").split(";")[
                0
            ],
            policy,
        )
        return result.model_dump(mode="json")

    @app.post(prefix + "/batches")
    def create_batch(
        organization_id: str,
        body: BatchInput,
        user=Depends(identity),
        idempotency_key: str = Header(default=""),
    ):
        p = principal(user, organization_id, body.collection_id, write=True)
        sensitivity_access(user, p, body.sensitive)
        ident = str(
            uuid5(
                NAMESPACE_URL, organization_id + user + "batch" + key(idempotency_key)
            )
        )
        payload = dict(
            body.model_dump(),
            batch_id=ident,
            items=[],
            request_digest=digest(body.model_dump()),
        )
        try:
            old = repository.document(p.scope, "batch", ident)
            if old["request_digest"] != payload["request_digest"]:
                raise Conflict("Idempotency payload mismatch")
            return old
        except Missing:
            return repository.put_document(p.scope, "batch", ident, payload, 0)

    @app.get(prefix + "/batches/{batch_id}")
    def batch(organization_id: str, batch_id: str, user=Depends(identity)):
        p, document = find_document(user, organization_id, "batch", batch_id)
        can_view_sensitive = any(
            m["organization_id"] == p.scope.organization_id
            and m["collection_id"] == p.scope.collection_id
            and m.get("can_view_sensitive") is True
            for m in member_rows(user)
        )
        document["items"] = repository.uploads_for_batch(
            p.scope, batch_id, include_sensitive=can_view_sensitive
        )
        return document

    def duplicate_source(p, user, checksum):
        sensitive = any(
            m["organization_id"] == p.scope.organization_id
            and m["collection_id"] == p.scope.collection_id
            and m.get("can_view_sensitive")
            for m in member_rows(user)
        )
        matches = repository.find_checksum(p.scope, checksum, sensitive)
        if len(matches) > 1:
            raise Conflict("Source checksum migration requires administrator review")
        return matches[0]["id"] if matches else None

    @app.post(prefix + "/batches/{batch_id}/items")
    def item(
        organization_id: str,
        batch_id: str,
        body: ItemInput,
        user=Depends(identity),
        idempotency_key: str = Header(default=""),
    ):
        p, batch = find_document(user, organization_id, "batch", batch_id)
        principal(user, organization_id, p.scope.collection_id, write=True)
        if body.sensitive != batch.get("sensitive", True):
            raise ValueError("Item sensitivity must match its retained batch")
        key(idempotency_key)
        if (body.width is None) != (body.height is None):
            raise ValueError("Declare both pixel dimensions or omit both")
        # The largest photo an upload admits is the largest the fit decodes: a photo over
        # 16 MP is never decoded in this process, only once in the bounded decode child,
        # which shrinks it (CodecPolicy.fit_source_limits, 50 MP; intake_image.verify_photo).
        pixel_limit = collection_codec_policy(
            p.scope.collection_id
        ).fit_source_limits.max_pixels
        if body.width is not None and body.width * body.height > pixel_limit:
            raise ValueError(
                f"Image exceeds {pixel_limit // 1_000_000} megapixel decoding limit"
            )
        prior = repository.upload_by_idempotency(p.scope, batch_id, idempotency_key)
        if prior is not None:
            if prior["request_digest"] != digest(body.model_dump()):
                raise Conflict("Idempotency payload mismatch")
            return prior
        ident = str(uuid5(NAMESPACE_URL, batch_id + body.client_item_id))
        payload = dict(
            body.model_dump(),
            upload_id=ident,
            asset_id=str(uuid5(NAMESPACE_URL, ident + "asset")),
            specimen_id=str(uuid5(NAMESPACE_URL, ident + "specimen")),
            batch_id=batch_id,
            collection_id=p.scope.collection_id,
            state="uploading",
            offset=0,
            chunks=[],
            request_digest=digest(body.model_dump()),
            idempotency_key=idempotency_key,
            upload_url=f"/v1/organizations/{organization_id}/uploads/{ident}/content",
            upload_method="PUT",
        )
        try:
            old = repository.document(p.scope, "upload", ident)
            if old["request_digest"] != payload["request_digest"]:
                raise Conflict("client_item_id reused with different content")
            return old
        except Missing:
            duplicate = duplicate_source(p, user, body.sha256)
            if duplicate:
                payload.update(state="duplicate", duplicate_specimen_id=duplicate)
            return repository.put_document(p.scope, "upload", ident, payload, 0)

    def configured_sources():
        """A runtime given no source configuration simply has no sources."""
        if not source_registry or source_reader is None:
            raise Missing("source")
        return source_registry

    def caller_collections(user, organization_id):
        return {
            m["collection_id"]
            for m in member_rows(user)
            if m["organization_id"] == organization_id
        }

    def resolve_source(user, organization_id, source_id, write=False, review=False):
        source = configured_sources().get(
            source_id, caller_collections(user, organization_id)
        )
        p = principal(
            user, organization_id, source.collection_id, write=write, review=review
        )
        return p, source

    def scope_sensitive(user, p):
        return any(
            m["organization_id"] == p.scope.organization_id
            and m["collection_id"] == p.scope.collection_id
            and m.get("can_view_sensitive") is True
            for m in member_rows(user)
        )

    def inventory_header(p, source, user):
        from .source_inventory import header

        try:
            inventory = header(repository, p.scope, source)
        except Missing:
            return None
        if inventory.sensitive and not scope_sensitive(user, p):
            # The rows are object names under this collection's prefix, which is
            # collection information. A listing omits them rather than refusing.
            return None
        return inventory.wire()

    @app.get(prefix + "/sources")
    def sources(organization_id: str, user=Depends(identity)):
        # A collection route, shaped like /collections: an unconfigured runtime
        # has no sources, which is an empty list and not a missing resource.
        try:
            registry = configured_sources()
        except Missing:
            return {"items": [], "next_cursor": None}
        items = []
        for source in registry.for_collections(
            caller_collections(user, organization_id)
        ):
            p = principal(user, organization_id, source.collection_id)
            items.append(
                dict(
                    source.model_dump(mode="json"),
                    inventory=inventory_header(p, source, user),
                )
            )
        return {"items": items, "next_cursor": None}

    @app.get(prefix + "/sources/{source_id}")
    def source_detail(organization_id: str, source_id: str, user=Depends(identity)):
        p, source = resolve_source(user, organization_id, source_id)
        return dict(
            source.model_dump(mode="json"),
            inventory=inventory_header(p, source, user),
        )

    @app.post(prefix + "/sources/{source_id}/inventory")
    def capture_inventory(
        organization_id: str,
        source_id: str,
        user=Depends(identity),
        idempotency_key: str = Header(default=""),
    ):
        from . import source_inventory

        p, source = resolve_source(user, organization_id, source_id, review=True)
        # A snapshot is retained sensitive, so writing one needs that permission,
        # exactly as the connector's own check requires of the stored document.
        sensitivity_access(user, p, True)
        key(idempotency_key)
        ident = source_inventory.inventory_document_id(source_id)
        try:
            current = repository.document(p.scope, "source_inventory", ident)
            retained = source_inventory.read_entries(
                blobs, source_inventory.SourceInventory.model_validate(current)
            )
        except Missing:
            current, retained = None, ()
        # Unmoved objects keep the digest already taken at that same generation,
        # so a refresh reads only what changed.
        captured, _ = source_inventory.capture(
            source_reader, source, user, blobs, retained
        )
        if current and current.get("entries_sha256") == captured.entries_sha256:
            # The prefix is unchanged. Keep the snapshot the reviewer is using.
            return source_inventory.SourceInventory.model_validate(current).wire()
        stored = repository.put_document(
            p.scope,
            "source_inventory",
            ident,
            captured.model_dump(mode="json"),
            current["revision"] if current else 0,
        )
        return source_inventory.SourceInventory.model_validate(stored).wire()

    @app.get(prefix + "/sources/{source_id}/objects")
    def source_objects(
        organization_id: str,
        source_id: str,
        request: Request,
        cursor: str | None = None,
        limit: int = 50,
        user=Depends(identity),
    ):
        from .source_inventory import (
            InventoryFilters,
            binding,
            decode_cursor,
            encode_cursor,
            load,
            matching_count,
            page,
        )

        p, source = resolve_source(user, organization_id, source_id)
        allowed = set(InventoryFilters.model_fields) | {"cursor", "limit"}
        if set(request.query_params) - allowed or any(
            len(request.query_params.getlist(k)) != 1 for k in request.query_params
        ):
            raise ValueError("Unknown or duplicated source filter")
        filters = InventoryFilters.model_validate(
            {
                k: v
                for k, v in request.query_params.items()
                if k in InventoryFilters.model_fields
            }
        )
        if not 1 <= limit <= 100:
            raise ValueError("Source listing limit must be 1 to 100")
        inventory, entries = load(repository, p.scope, source, blobs)
        sensitivity_access(user, p, inventory.sensitive)
        bound = binding(
            p.scope, inventory.inventory_id, filters, user, scope_sensitive(user, p)
        )
        rows = page(
            entries,
            source,
            filters,
            decode_cursor(cursor, bound),
            limit,
            lambda checksum: duplicate_source(p, user, checksum),
        )
        return {
            "items": rows,
            "next_cursor": encode_cursor(bound, rows[-1]["object_name"])
            if len(rows) == limit
            else None,
            "inventory_id": inventory.inventory_id,
            "captured_at": inventory.captured_at,
            "object_count": inventory.object_count,
            "matching_count": matching_count(entries, filters),
        }

    @app.post(prefix + "/batches/{batch_id}/items:from-source")
    def items_from_source(
        organization_id: str,
        batch_id: str,
        body: FromSourceInput,
        user=Depends(identity),
        idempotency_key: str = Header(default=""),
    ):
        from .source_import import import_objects
        from .source_inventory import load

        sources = configured_sources()
        p, batch = find_document(user, organization_id, "batch", batch_id)
        principal(user, organization_id, p.scope.collection_id, write=True)
        key(idempotency_key)
        if body.sensitive != batch.get("sensitive", True):
            raise ValueError("Item sensitivity must match its retained batch")
        source = sources.get(body.source_id, {p.scope.collection_id})
        inventory, entries = load(repository, p.scope, source, blobs)
        sensitivity_access(user, p, inventory.sensitive)
        # Only retained pending intake needs a worker, even on a partial import.
        pending_intake = False

        def retained_intake(specimen):
            nonlocal pending_intake
            pending_intake = pending_intake or specimen.run.stage == "pending"

        try:
            return import_objects(
                principal=p,
                user=user,
                source=source,
                entries=entries,
                selections=body.objects,
                reader=source_reader,
                repository=repository,
                blobs=blobs,
                batch_id=batch_id,
                sensitive=body.sensitive,
                synthetic=mode == "synthetic",
                duplicate_of=lambda checksum: duplicate_source(p, user, checksum),
                on_intake=None
                if mode == "synthetic"
                else lambda specimen: queue_on_intake(specimen, registry, user),
                on_created=None if mode == "synthetic" else retained_intake,
            )
        finally:
            if pending_intake:
                start_worker(p.scope)

    @app.get(prefix + "/uploads/{upload_id}")
    def upload(organization_id: str, upload_id: str, user=Depends(identity)):
        return find_document(user, organization_id, "upload", upload_id)[1]

    @app.post(prefix + "/uploads/{upload_id}/resume")
    def resume_upload(
        organization_id: str,
        upload_id: str,
        body: RevisionInput,
        user=Depends(identity),
    ):
        p, doc = find_document(user, organization_id, "upload", upload_id)
        principal(user, organization_id, p.scope.collection_id, write=True)
        if doc["revision"] != body.expected_revision:
            raise Conflict("Stale upload revision")
        return doc

    @app.put(prefix + "/uploads/{upload_id}/content")
    async def chunk(
        organization_id: str,
        upload_id: str,
        request: Request,
        user=Depends(identity),
        upload_offset: int = Header(default=0),
    ):
        p, doc = find_document(user, organization_id, "upload", upload_id)
        principal(user, organization_id, p.scope.collection_id, write=True)
        if doc["state"] != "uploading":
            raise Conflict("Upload no longer accepts content")
        data = bytearray()
        async for part in request.stream():
            data.extend(part)
            if len(data) > 4 * 1024 * 1024:
                raise ValueError("Chunk exceeds 4 MiB")
        content = bytes(data)
        if upload_offset != doc["offset"]:
            # Lost ACK replay is accepted only when the exact chunk was retained.
            prior = next(
                (c for c in doc["chunks"] if c["offset"] == upload_offset), None
            )
            if prior and hashlib.sha256(content).hexdigest() == prior["sha256"]:
                return doc
            raise Conflict("Upload offset mismatch")
        if not content or doc["offset"] + len(content) > doc["size_bytes"]:
            raise ValueError("Invalid chunk size")
        doc["chunks"].append(
            {
                "offset": upload_offset,
                "size": len(content),
                "ref": blobs.put(content),
                "sha256": hashlib.sha256(content).hexdigest(),
            }
        )
        doc["offset"] += len(content)
        return repository.put_document(
            p.scope, "upload", upload_id, doc, doc["revision"]
        )

    @app.post(prefix + "/uploads/{upload_id}/complete")
    def complete(
        organization_id: str,
        upload_id: str,
        body: RevisionInput,
        background_tasks: BackgroundTasks,
        user=Depends(identity),
        idempotency_key: str = Header(default=""),
    ):
        p, doc = find_document(user, organization_id, "upload", upload_id)
        principal(user, organization_id, p.scope.collection_id, write=True)
        key(idempotency_key)
        completion_digest = digest(
            {
                "upload": upload_id,
                "actor": user,
                "key": idempotency_key,
                "body": body.model_dump(mode="json"),
            }
        )
        if doc["state"] == "accepted":
            if doc.get("completion_digest") != completion_digest:
                raise Conflict(
                    "Upload completion request differs from accepted request"
                )
            return completed_upload(p, doc["completion_response"])
        if doc["revision"] != body.expected_revision:
            raise Conflict("Stale upload revision")
        if doc["offset"] != doc["size_bytes"]:
            raise Conflict("Upload incomplete")
        content = b"".join(blobs.get(c["ref"]) for c in doc["chunks"])
        if hashlib.sha256(content).hexdigest() != doc["sha256"]:
            raise ValueError("Original checksum mismatch")
        from .intake_image import verify_photo
        # The same ceiling as registration (the fit's source limit), checked here on the
        # decoded header, so it holds when the client declared no dimensions.
        verified = verify_photo(
            content, doc, blobs, collection_codec_policy(p.scope.collection_id)
        )
        dimensions = (verified["width"], verified["height"])
        doc.update(width=dimensions[0], height=dimensions[1])
        actual_type = verified["media_type"]
        view = verified["view_derivative"]
        processing = verified["processing_derivative"]
        pixel_basis = verified["pixel_basis"]
        profile = Profile(
            synthetic=mode == "synthetic",
            institutional_policy_approved=mode == "synthetic",
            semantics_confirmed=mode == "synthetic",
        )
        specimen = Specimen(
            id=doc["specimen_id"],
            scope=p.scope,
            batch_id=doc["batch_id"],
            run=Run(profile=profile, first_pass_path=UNITS),
            asset=Asset(
                sensitive=doc.get("sensitive", True),
                id=doc["asset_id"],
                view_derivative=view,
                processing_derivative=processing,
                pixel_basis=pixel_basis,
                sha256=doc["sha256"],
                blob_ref=blobs.put(content),
                media_type=actual_type,
                size_bytes=len(content),
                width=doc["width"],
                height=doc["height"],
                filename=doc["filename"],
                uploader=user,
            ),
        )
        specimen.audit.append(
            AuditEvent(
                actor=user, action="ingest", reason="Verified immutable original"
            )
        )
        if mode != "synthetic":
            queue_on_intake(specimen, registry, user)
        duplicate = None
        try:
            specimen = repository.create(
                p, specimen, "ingest:" + upload_id, completion_digest
            )
        except Conflict:
            duplicate = duplicate_source(p, user, doc["sha256"])
            if not duplicate or duplicate == specimen.id:
                raise
            specimen = repository.get(p.scope, duplicate)
        response = summary(specimen, p.role)
        if duplicate:
            response.update(upload_state="duplicate", duplicate_specimen_id=duplicate)
        doc.update(
            state="accepted",
            completion_digest=completion_digest,
            completion_response=response,
        )
        repository.put_document(p.scope, "upload", upload_id, doc, doc["revision"])
        if mode == "synthetic" and not duplicate:
            background_tasks.add_task(process_background, p, specimen.id)
        elif not duplicate and specimen.run.stage == "pending":
            start_worker(p.scope)
        return completed_upload(p, response)

    def history_access(user, organization_id, specimen_id):
        p, current = find(user, organization_id, specimen_id)
        return p, current

    @app.get(prefix + "/specimens/{specimen_id}/history")
    def history(
        organization_id: str,
        specimen_id: str,
        after_revision: int = 0,
        through_revision: int | None = None,
        limit: int = 10,
        user=Depends(identity),
    ):
        p, _ = history_access(user, organization_id, specimen_id)
        if not 1 <= limit <= 50:
            raise ValueError("Invalid history page bounds")
        return repository.history_page(
            p.scope, specimen_id, after_revision, through_revision, limit
        )

    @app.get(prefix + "/specimens/{specimen_id}/history/{revision}")
    def historical_version(
        organization_id: str,
        specimen_id: str,
        revision: int,
        run_sha256: str | None = None,
        run_id: str | None = None,
        user=Depends(identity),
    ):
        p, _ = history_access(user, organization_id, specimen_id)
        retained = repository.version(p.scope, specimen_id, revision)
        sensitivity_access(user, p, retained.asset.sensitive)
        retained_info = repository.version_info(p.scope, specimen_id, revision)
        if run_id is not None and retained_info["run_id"] != run_id:
            raise Conflict("Historical run reference mismatch")
        if run_sha256 is not None and retained_info["run_sha256"] != run_sha256:
            raise Conflict("Historical run digest mismatch")
        return render_workspace(retained, p)

    @app.post(prefix + "/specimens/{specimen_id}/history:restore")
    def restore_version(
        organization_id: str,
        specimen_id: str,
        body: RestoreVersionInput,
        user=Depends(identity),
        idempotency_key: str = Header(default=""),
    ):
        from .history_restore import restored_specimen

        p, current = history_access(user, organization_id, specimen_id)
        principal(user, organization_id, p.scope.collection_id, review=True)
        key(idempotency_key)
        if (not body.reason.strip() or body.source_revision > body.expected_revision
            or body.reset_to_initial and body.source_revision != 1):
            raise ValueError("Choose a retained version and enter a reason")
        # Read the immutable requested base, not the possibly advanced current
        # run. The canonical repository checks the same-key receipt before CAS,
        # so a lost acknowledgement replays even when a later revision exists.
        base = repository.version(p.scope,specimen_id,body.expected_revision)
        sensitivity_access(user,p,base.asset.sensitive)
        if body.base_record_version_id != f"{base.run.id}:{base.version}":
            raise Conflict("Wrong base record version")
        if ("evidence_pilot" in base.run.dependencies
            or "evidence_pilot" in current.run.dependencies):
            raise Conflict("Evidence pilot permits retained-evidence corrections only")
        if has_active_lease(base.run) or base.run.blocker == "external_outcome_unknown":
            raise Conflict("External outcome must be reconciled before restore")
        source = repository.version(p.scope,specimen_id,body.source_revision)
        sensitivity_access(user,p,source.asset.sensitive)
        source_info = repository.version_info(p.scope,specimen_id,body.source_revision)
        base_info = repository.version_info(p.scope,specimen_id,body.expected_revision)
        accounting = base if source.run.id == base.run.id else repository.latest_run_version(
            p.scope,specimen_id,source.run.id,body.expected_revision
        )
        sensitivity_access(user,p,accounting.asset.sensitive)
        restored = restored_specimen(base,source,accounting=accounting)
        restored.audit.append(AuditEvent(actor=user,action="review_restore_version",reason=body.reason.strip(),
            before={"revision":base.version,"run_id":base.run.id,"run_sha256":base_info["run_sha256"]},
            after={"source_revision":source.version,"source_record_version_id":f"{source.run.id}:{source.version}",
                "source_run_sha256":source_info["run_sha256"],"reset_to_initial":body.reset_to_initial,
                "run_id":restored.run.id,"human_approved":False}))
        saved = save_recoverably(repository,p,restored,body.expected_revision,
            "history-restore:"+idempotency_key,digest(body.model_dump()))
        # No scheduler/dispatcher here. Only the ordinary canonical writer owns
        # the new revision; old leases/clearance and native research locks are
        # not activated or cleared by selecting a historical snapshot.
        return render_workspace(saved,p,mutation_committed=True)

    @app.get(prefix + "/specimens/{specimen_id}/active-graph")
    def active_graph_output(
        organization_id: str,
        specimen_id: str,
        revision: int | None = None,
        user=Depends(identity),
    ):
        p, current = history_access(user, organization_id, specimen_id)
        selected = revision if revision is not None else current.version
        retained = (
            current
            if revision is None
            else repository.version(p.scope, specimen_id, selected)
        )
        sensitivity_access(user, p, retained.asset.sensitive)
        raw = repository.graph_bytes(p.scope, specimen_id, selected)
        if len(raw) > GRAPH_LIMIT:
            raise GraphTooLarge("Active graph exceeds supported retrieval limit")
        return Response(
            raw,
            media_type="application/json",
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "X-Specimen-Revision": str(selected),
                "X-Content-SHA256": hashlib.sha256(raw).hexdigest(),
            },
        )

    @app.get(prefix + "/specimens/{specimen_id}/phases/{phase}")
    def phase_output(
        organization_id: str,
        specimen_id: str,
        phase: str,
        revision: int | None = None,
        user=Depends(identity),
    ):
        p, current = history_access(user, organization_id, specimen_id)
        selected = (
            repository.version(p.scope, specimen_id, revision)
            if revision is not None
            else current
        )
        sensitivity_access(user, p, selected.asset.sensitive)
        if phase not in selected.run.phase_results:
            raise Missing(phase)
        return phase_artifact(selected, phase, blobs).model_dump(mode="json")

    def artifact_specimen(user, organization_id, specimen_id, revision):
        p, current = history_access(user, organization_id, specimen_id)
        selected = (
            repository.version(p.scope, specimen_id, revision)
            if revision is not None
            else current
        )
        sensitivity_access(user, p, selected.asset.sensitive)
        return selected

    def authority_metadata(selected, tool_id, field_key):
        matches = [
            m
            for m in selected.run.authority_results.values()
            if m["tool_id"] == tool_id
            and (field_key is None or m["field_key"] == field_key)
        ]
        if not matches:
            raise Missing(tool_id)
        if len(matches) != 1:
            raise ValueError(
                "field_key is required to identify one retained authority result"
            )
        return matches[0]

    @app.get(prefix + "/specimens/{specimen_id}/authority-results/{tool_id}")
    def authority_output(
        organization_id: str,
        specimen_id: str,
        tool_id: str,
        revision: int | None = None,
        field_key: str | None = None,
        user=Depends(identity),
    ):
        selected = artifact_specimen(user, organization_id, specimen_id, revision)
        metadata = authority_metadata(selected, tool_id, field_key)
        return read_authority_result(metadata, blobs).model_dump(mode="json")

    @app.get(prefix + "/specimens/{specimen_id}/authority-results/{tool_id}/raw")
    def authority_raw(
        organization_id: str,
        specimen_id: str,
        tool_id: str,
        revision: int | None = None,
        field_key: str | None = None,
        user=Depends(identity),
    ):
        selected = artifact_specimen(user, organization_id, specimen_id, revision)
        metadata = authority_metadata(selected, tool_id, field_key)
        result = read_authority_result(metadata, blobs)
        if not result.raw_ref or not result.response_sha256:
            raise Missing("Authority response body unavailable")
        content = read_artifact(
            {"blob_ref": result.raw_ref, "sha256": result.response_sha256},
            blobs,
            max_bytes=1048576,
        )
        if len(content) > 1048576:
            raise ValueError("Raw evidence exceeds the 1 MiB response limit")
        return Response(
            content,
            media_type="text/plain",
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.get(prefix + "/specimens/{specimen_id}/observations/{observation_id}/raw")
    def observation_raw(
        organization_id: str,
        specimen_id: str,
        observation_id: str,
        revision: int | None = None,
        user=Depends(identity),
    ):
        selected = artifact_specimen(user, organization_id, specimen_id, revision)
        observation = next(
            (o for o in selected.run.observations if o.id == observation_id), None
        )
        if observation is None:
            raise Missing(observation_id)
        content = read_artifact(
            {"blob_ref": observation.raw_ref, "sha256": observation.raw_sha256},
            blobs,
            max_bytes=1048576,
        )
        if len(content) > 1048576:
            raise ValueError("Raw evidence exceeds the 1 MiB response limit")
        return Response(
            content,
            media_type="text/plain",
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.get(
        prefix + "/specimens/{specimen_id}/observations/{observation_id}/declarations"
    )
    def declaration_output(
        organization_id: str,
        specimen_id: str,
        observation_id: str,
        revision: int | None = None,
        user=Depends(identity),
    ):
        from .reading_declarations import checked_value, effective_declarations

        selected = artifact_specimen(user, organization_id, specimen_id, revision)
        observation = next(
            (o for o in selected.run.observations if o.id == observation_id), None
        )
        if observation is None:
            raise Missing(observation_id)
        effective_declarations(selected, observation, blobs)
        return {
            "run_id": selected.run.id,
            "region_id": observation.region_id,
            "observation_id": observation.id,
            "revision": selected.version,
            "model": checked_value(observation.declaration_evidence, blobs)
            if observation.declaration_evidence
            else None,
            "human_history": [
                checked_value(entry, blobs)
                for entry in selected.run.reading_declarations
                if entry["observation_id"] == observation.id
            ],
        }

    @app.get(prefix + "/specimens/{specimen_id}/observations/{observation_id}/metadata")
    def reading_metadata_output(
        organization_id: str,
        specimen_id: str,
        observation_id: str,
        revision: int | None = None,
        user=Depends(identity),
    ):
        import json

        selected = artifact_specimen(user, organization_id, specimen_id, revision)
        metadata = selected.run.reading_metadata.get(observation_id)
        if metadata is None:
            raise Missing(observation_id)
        return json.loads(read_artifact(metadata, blobs))

    @app.get(prefix + "/specimens/{specimen_id}/disagreements/{region_id}")
    def disagreement_output(
        organization_id: str,
        specimen_id: str,
        region_id: str,
        revision: int | None = None,
        user=Depends(identity),
    ):
        import json

        selected = artifact_specimen(user, organization_id, specimen_id, revision)
        metadata = next(
            (m for m in selected.run.disagreements if m["region_id"] == region_id), None
        )
        if metadata is None:
            raise Missing(region_id)
        return json.loads(read_artifact(metadata, blobs))

    def search_metadata(
        p, user, filters, cutoff=None, after_created=None, after_id="", limit=50
    ):
        from .domain import now

        sensitive = any(
            m["organization_id"] == p.scope.organization_id
            and m["collection_id"] == p.scope.collection_id
            and m.get("can_view_sensitive")
            for m in member_rows(user)
        )
        return repository.search(
            p.scope, filters, cutoff or now(), after_created, after_id, limit, sensitive
        )

    def in_line(p, specimen, result):
        """Mark a pending run waiting behind its collection's live drain (G13).

        One execution steps a collection's runs one at a time behind the
        collection fence; a pending run then waits for its turn, and another
        worker start cannot move it forward (that execution skips the held
        fence). Such a run is reported as waiting in line and is not offered
        `start_processing`. When no other run is being processed, or the
        listing cannot be read, the summary stays as it was.
        """
        from datetime import datetime, timezone

        from .domain import now
        from .intake_progress import lane_busy
        from .search import SearchFilters

        run = specimen.run
        if (
            mode == "synthetic"
            or run.stage != "pending"
            or specimen.asset.sensitive
            or run.blocker is not None
            or run.disposition is not None
            or "evidence_pilot" in run.dependencies
        ):
            return result
        try:
            # The drain never takes a sensitive record, so the non-sensitive
            # listing holds every run it can be stepping.
            rows = repository.search(
                p.scope, SearchFilters(state="running"), now(), None, "", 100, False
            )
            busy = lane_busy(rows, specimen.id, datetime.now(timezone.utc))
        except Exception:  # noqa: BLE001 - a projection never fails the read
            return result
        result.setdefault("intake_progress", {})["waiting_in_line"] = busy
        if busy:
            result["available_actions"] = [
                action for action in result["available_actions"]
                if action != "start_processing"
            ]
        return result

    def completed_upload(p, response):
        """An upload completion's reply, its in-line state derived now.

        The accepted upload stores the summary as it was saved. Waiting in
        line is transient, so it is never stored: each reply, a replay too,
        reads it again from the record's current run. The upload is already
        accepted, stored and dispatched here, so this optional re-read fails
        open as `in_line` does: any error returns the stored summary.
        """
        import copy

        try:
            specimen = repository.get(p.scope, response["specimen_id"])
            return in_line(p, specimen, copy.deepcopy(response))
        except Exception:  # noqa: BLE001 - a projection never fails the reply
            return copy.deepcopy(response)

    def render_workspace(specimen, p, mutation_committed=False):
        from .search import SearchFilters

        result = workspace(specimen, p.role)
        metadata = search_metadata(
            p, p.user_id, SearchFilters(specimen_id=specimen.id), limit=1
        )
        if not metadata:
            raise Missing(specimen.id)
        result["created_at"] = metadata[0]["created_at"]
        result["domain_created_at"] = specimen.created_at
        result["active_graph"] = specimen.active_graph
        result["active_graph_url"] = (
            f"/v1/organizations/{p.scope.organization_id}/specimens/{specimen.id}/active-graph?revision={specimen.version}"
        )
        if len(encoded(result)) > WORKSPACE_LIMIT:
            raise WorkspaceTooLarge(
                {
                    "revision": specimen.version,
                    "record_version_id": result["record_version_id"],
                    "summary_url": f"/v1/organizations/{p.scope.organization_id}/specimens/{specimen.id}",
                    "artifact_url": result["active_graph_url"],
                    "mutation_committed": mutation_committed,
                    "workspace_max_bytes": WORKSPACE_LIMIT,
                    "graph_max_bytes": GRAPH_LIMIT,
                    "artifact_sha256": specimen.active_graph["sha256"],
                    "artifact_size_bytes": specimen.active_graph["size_bytes"],
                }
            )
        return result

    def exact_records(p, user, **filters):
        from .search import SearchFilters

        rows = search_metadata(p, user, SearchFilters(**filters), limit=2)
        selected = [repository.get(p.scope, row["specimen_id"]) for row in rows]
        for specimen in selected:
            sensitivity_access(user, p, specimen.asset.sensitive)
        return selected

    @app.get(prefix + "/specimens")
    def specimens(
        organization_id: str,
        collection_id: str,
        request: Request,
        cursor: str | None = None,
        limit: int = 50,
        user=Depends(identity),
    ):
        from .search import SearchFilters, binding, decode_cursor, encode_cursor

        p = principal(user, organization_id, collection_id)
        allowed = set(SearchFilters.model_fields) | {"collection_id", "cursor", "limit"}
        if set(request.query_params) - allowed or any(
            len(request.query_params.getlist(k)) != 1 for k in request.query_params
        ):
            raise ValueError("Unknown or duplicated search filter")
        filters = SearchFilters.model_validate(
            {
                k: v
                for k, v in request.query_params.items()
                if k in SearchFilters.model_fields
            }
        )
        if not 1 <= limit <= 100:
            raise ValueError("Search limit must be 1 to 100")
        sensitive = any(
            m["organization_id"] == organization_id
            and m["collection_id"] == collection_id
            and m.get("can_view_sensitive")
            for m in member_rows(user)
        )
        bound = binding(p.scope, filters, user, sensitive)
        cutoff, after_created, after_id = decode_cursor(cursor, bound)
        items = repository.search(
            p.scope, filters, cutoff, after_created, after_id, limit, sensitive,
            hydrate_review=True,
        )
        # A full page may have an empty terminal page. This keeps each DB query <=100.
        following = (
            encode_cursor(bound, cutoff, items[-1]) if len(items) == limit else None
        )
        for item in items:
            # Metadata rows lack pilot pins and lease state. Fetch scoped detail/
            # workspace before offering mutations. Legacy queue count reads do not
            # reconstruct models or grant any actions from graph metadata.
            item["available_actions"] = []
        return {"items": items, "next_cursor": following, "cutoff": cutoff}

    @app.get(prefix + "/specimens/{specimen_id}")
    def detail(organization_id: str, specimen_id: str, user=Depends(identity)):
        p, s = find(user, organization_id, specimen_id)
        from .search import SearchFilters

        result = in_line(p, s, summary(s, p.role))
        metadata = search_metadata(p, user, SearchFilters(specimen_id=s.id), limit=1)
        if not metadata:
            raise Missing(specimen_id)
        result.update(
            {
                k: metadata[0][k]
                for k in (
                    "created_at",
                    "domain_created_at",
                    "risk",
                    "risk_calibrated",
                    "uploader_id",
                )
            }
        )
        return result

    @app.get(prefix + "/specimens/{specimen_id}/workspace")
    def workbench(organization_id: str, specimen_id: str, user=Depends(identity)):
        p, s = find(user, organization_id, specimen_id)
        return render_workspace(s, p)

    @app.get(prefix + "/assets/{asset_id}/access")
    def asset_access(organization_id: str, asset_id: str, user=Depends(identity)):
        for m in member_rows(user):
            if m["organization_id"] != organization_id:
                continue
            p = principal(user, organization_id, m["collection_id"])
            for s in exact_records(p, user, asset_id=asset_id):
                if s.asset.id == asset_id:
                    sensitivity_access(user, p, s.asset.sensitive)
                    return {
                        "url": f"/v1/organizations/{organization_id}/assets/{asset_id}/content",
                        "requires_authorization": True,
                        "view_url": f"/v1/organizations/{organization_id}/assets/{asset_id}/content?view=true"
                        if s.asset.view_derivative and "evidence_pilot" not in s.run.dependencies
                        else None,
                        "asset": dict(s.asset.model_dump(), view_derivative=None)
                        if "evidence_pilot" in s.run.dependencies else s.asset.model_dump(),
                    }
        raise Missing(asset_id)

    @app.get(prefix + "/assets/{asset_id}/content")
    def asset_content(
        organization_id: str, asset_id: str, view: bool = False, user=Depends(identity)
    ):
        for m in member_rows(user):
            if m["organization_id"] != organization_id:
                continue
            p = principal(user, organization_id, m["collection_id"])
            for s in exact_records(p, user, asset_id=asset_id):
                if s.asset.id == asset_id:
                    sensitivity_access(user, p, s.asset.sensitive)
                    if view:
                        if "evidence_pilot" in s.run.dependencies:
                            raise Missing("Pilot review uses the frozen original image")
                        if not s.asset.view_derivative:
                            raise Missing("Oriented view unavailable")
                        derived = s.asset.view_derivative
                        content = blobs.get(derived["blob_ref"])
                        if (
                            hashlib.sha256(content).hexdigest()
                            != derived["derivative_sha256"]
                            or derived["original_sha256"] != s.asset.sha256
                        ):
                            raise OperationalBlock("view_integrity_failure")
                    else:
                        content = blobs.get(s.asset.blob_ref)
                        if hashlib.sha256(content).hexdigest() != s.asset.sha256:
                            raise OperationalBlock("source_integrity_failure")
                    return Response(
                        content,
                        media_type="image/png" if view else s.asset.media_type,
                        headers={"Cache-Control": "no-store"},
                    )
        raise Missing(asset_id)

    def invalidate_authorities(run, field_key=None):
        affected = {
            key
            for key, metadata in run.authority_results.items()
            if field_key is None or metadata["field_key"] == field_key
        }
        affected.update(
            key
            for key, metadata in run.authority_unresolved.items()
            if field_key is None or metadata["field_key"] == field_key
        )
        for key in affected:
            run.authority_results.pop(key, None)
            run.authority_unresolved.pop(key, None)
        run.completed_steps = [
            step
            for step in run.completed_steps
            if step not in affected
            and not (field_key is None and step.startswith("authority:"))
        ]
        # Old attempt receipts remain immutable and attempts are monotone. A new query
        # gets a new attempt ID, so a correction cannot replay an old result.
        run.phase_results = {}
        run.review_risk = {}

    def apply_decision(
        organization_id: str,
        specimen_id: str,
        body: DecisionInput,
        background_tasks: BackgroundTasks,
        user=Depends(identity),
        idempotency_key: str = Header(default=""),
        review_context=None,
        pending_specimen=None,
    ):
        p, s = find(user, organization_id, specimen_id)
        principal(user, organization_id, p.scope.collection_id, review=True)
        if pending_specimen is not None:
            s = pending_specimen
        else:
            # Arbitrary nested dependency JSON must never alias an immutable
            # repository/read-cache snapshot when a human edit supersedes it.
            s = s.model_copy(deep=True)
        from ..field_research import second_opinion as field_second_opinion

        if s.run.stage == field_second_opinion.STEP:
            # A person's decision while the record waits for the fields' second opinion: an open intent is
            # abandoned here (not obtained, its reservation held), and the decision is handled as main
            # handles it on a record whose research is complete, a finalized one: below, the same whole
            # refinalize (field_research/second_opinion.py, abandon).
            field_second_opinion.abandon(s.run)
            s.run.stage = "finalized"
        pilot = "evidence_pilot" in s.run.dependencies
        pilot_blocker = s.run.blocker
        pilot_risk = dict(s.run.review_risk)
        if pilot and (
            body.kind not in {"field", "transcription", "reading_metadata", "coverage"}
            or not pilot_corrections_allowed(s.run)
            or s.asset.processing_derivative
        ):
            raise Conflict("Evidence pilot permits retained-evidence corrections only")
        key(idempotency_key)
        if not body.reason.strip():
            raise ValueError("Review reason required")
        if body.base_record_version_id != f"{s.run.id}:{body.expected_revision}":
            raise Conflict("Wrong base record version")
        from .standing_holds import person_acted

        # The one place a person's decision enters (the decisions route, decisions:batch and candidate
        # choices all pass here): recorded first, whatever the kind, stage or blocker, so every later
        # finalize holds the record for their approval (application/standing_holds.py).
        person_acted(s.run)
        before_digest = repository.version_info(p.scope, s.id, s.version)["run_sha256"]
        before = {
            "specimen_id": s.id,
            "revision": s.version,
            "run_id": s.run.id,
            "run_sha256": before_digest,
            "history_url": f"/v1/organizations/{organization_id}/specimens/{s.id}/history/{s.version}?run_sha256={before_digest}&run_id={s.run.id}",
        }
        audit_after = body.after
        if body.kind == "research_candidate":
            if review_context is None or body.target_id not in s.run.fields:
                raise ValueError("A current research review context is required")
            audit_after = review_context.apply(s, body.target_id, blobs, body.reason)
            # Human selection terminates automatic work for this revision. The
            # old binding is superseded by the ordinary canonical CAS below.
            s.run.stage = "finalized"
            s.run.lease_until = None
        elif body.kind == "field":
            if body.target_id not in s.run.fields:
                raise ValueError("Unknown field")
            if any(e not in {x.id for x in s.run.evidence} for e in body.evidence_ids):
                raise ValueError("Unknown evidence reference")
            field = FieldValue.model_validate(
                dict(body.after, evidence_ids=body.evidence_ids)
            )
            s.run.fields[body.target_id] = field
            from .human_field_carry import KEY as CARRY_KEY
            removed_carry = s.run.dependencies.get(CARRY_KEY, {}).pop(body.target_id, None)
            audit_after = {**field.model_dump(mode="json"), "field_key": body.target_id,
                           "evidence_ids": list(field.evidence_ids)}
            if removed_carry is not None:
                audit_after["superseded_human_carry_digest"] = digest(removed_carry)
            superseded = s.run.dependencies.get("human_review_field_locks", {}).pop(body.target_id, None)
            if superseded is not None:
                audit_after["superseded_research_selection_id"] = superseded["selection_id"]
            invalidate_authorities(s.run, body.target_id)
            s.run.human_approved = False
            # Field research never runs again on its run: the decision is decided
            # below by its rules, not by a new lookup.
            if FIELD_RESEARCH not in s.run.completed_steps and (body.target_id == "taxon" or any(
                t["field_key"] == body.target_id for t in s.run.authority_plan
            )):
                if body.target_id == "taxon":
                    s.run.lookups = []
                s.run.completed_steps = [
                    x
                    for x in s.run.completed_steps
                    if x
                    not in {"lookup", "resolve", "normalize", "validate", "finalize"}
                ]
                s.run.stage = "lookup"
                s.run.disposition = None
        elif body.kind == "transcription":
            transcript = next(
                (t for t in s.run.transcripts if t.region_id == body.target_id), None
            )
            from .domain import Transcript
            from .workflow import MOVED_ATTEMPTS

            if (transcript is None and MOVED_ATTEMPTS in s.run.dependencies
                    and "adjudicate" not in s.run.completed_steps
                    and any(r.id == body.target_id for r in s.run.regions)):
                # A run moved to the units path (workflow.move_to_units) holds no machine
                # transcript until adjudicate makes it again; a blocked one would otherwise
                # leave the person no edit to make. The person's decision is the label's
                # transcript, which adjudicate applies again.
                transcript = Transcript(region_id=body.target_id, alternatives=[], resolved=False,
                    observation_ids=[o.id for o in s.run.observations if o.region_id == body.target_id])
                s.run.transcripts.append(transcript)
            if transcript is None:
                raise ValueError("Unknown region")
            text = body.after.get("text")
            state = body.after.get("state", "supported")
            if state not in {
                "supported",
                "unknown",
                "unreadable",
                "unresolved",
                "ambiguous",
                "not_present",
            }:
                raise ValueError("Unsupported transcription state")
            if state == "supported" and (not isinstance(text, str) or not text.strip()):
                raise ValueError("Supported literal text required")
            if state == "supported" and not transcript.observation_ids:
                # No reader read this region (every attempt failed): text with no
                # reading to trace to is refused by evidence verification and
                # would block the next run, so it is refused here with the
                # record unchanged. An abstention stays possible.
                raise ValueError("No reader read this region; record an abstention")
            if state != "supported" and text is not None:
                raise ValueError("An abstention carries null text, not a placeholder")
            # Reparsing explicitly supersedes the prior source-dependent field
            # selections. Their audit, evidence and historical report remain.
            superseded = s.run.dependencies.pop("human_review_field_locks", {})
            audit_after = {**body.after, "region_id": body.target_id,
                "superseded_research_fields": sorted(superseded)}
            # So does it supersede the field decisions a move to the units path carried
            # (workflow.end_move_carries), as on a run with no carry.
            from .workflow import end_move_carries

            ended = end_move_carries(s)
            if ended:
                audit_after["superseded_carried_fields"] = ended
            invalidate_authorities(s.run)
            transcript.text = text
            transcript.resolved = state == "supported"
            transcript.value_state = ValueState(state)
            transcript.actor = user
            transcript.reason = body.reason
            if s.run.first_pass_path == UNITS:
                # The label's units follow its text source (FIRST_PASS_UNITS_AND_SPECIMEN_ONTOLOGY.md
                # section 3): the person's text after an edit; the readings again after an
                # abstention that follows an edit. An abstention on the readings' units keeps them.
                # A run the old first pass processed holds no units: the edit resumes it, and the
                # workflow moves it to the units path (workflow.move_to_units), whose adjudicate
                # gives the label its units from this decision.
                from .first_pass import source_units
                from .reading_units import PERSON
                from .workflow import store_reading_units

                held = next((u for u in s.run.reading_units if u.label == body.target_id), None)
                if transcript.resolved or held is None or PERSON in held.units[0].readers:
                    # None: the text source holds no text, and the label keeps no units.
                    units = source_units(s.run, body.target_id)
                    store_reading_units(s.run, [units] if units is not None else [],
                                        dropped=() if units is not None else (body.target_id,))
            s.run.completed_steps = [
                x
                for x in s.run.completed_steps
                if x
                not in {
                    "parse",
                    "plan",
                    FIELD_RESEARCH,  # The new transcript's fields are researched.
                    "lookup",
                    "resolve",
                    "normalize",
                    "validate",
                    "finalize",
                }
            ]
            s.run.lookups = []
            s.run.human_approved = False
            s.run.stage = "parse"
            s.run.disposition = None
        elif body.kind == "authority_resolution":
            tool_id = body.after.get("tool_id")
            if body.after.get("field_key", body.target_id) != body.target_id:
                raise ValueError("Authority field_key must match target_id")
            identifier = body.after.get("identifier")
            metadata = next(
                (
                    m
                    for m in s.run.authority_results.values()
                    if m["tool_id"] == tool_id and m["field_key"] == body.target_id
                ),
                None,
            )
            if metadata is None or not identifier:
                raise ValueError("Retained authority candidates are required")
            result = read_authority_result(metadata, blobs)
            if result.status.value not in {"success", "ambiguous"}:
                raise ValueError(
                    "Operational or unmatched authority result cannot be selected"
                )
            candidates = [
                candidate
                for candidate in result.candidates
                if candidate.identifier == identifier
            ]
            if len(candidates) != 1 or body.target_id not in s.run.fields:
                raise ValueError("Select one retained authority candidate")
            candidate = candidates[0]
            if tool_id == "parties" and candidate.identity is None:
                raise ValueError(
                    "Parties selection requires a fully qualified eparties identity"
                )
            evidence = Evidence(
                kind="authority_selection",
                source=result.source_id,
                locator="candidate:" + candidate.identifier,
                excerpt=candidate.name + " | " + candidate.identifier,
                raw_ref=result.raw_ref,
                digest=result.response_sha256,
            )
            s.run.evidence.append(evidence)
            field = s.run.fields[body.target_id]
            field.authority_id = candidate.identifier
            field.authority_identity = (
                candidate.identity.model_dump(mode="json")
                if candidate.identity
                else None
            )
            field.normalized = candidate.name
            field.evidence_ids.append(evidence.id)
            superseded = s.run.dependencies.get("human_review_field_locks", {}).pop(body.target_id, None)
            audit_after = {**body.after, "field_key": body.target_id,
                "value": field.normalized, "authority_id": field.authority_id,
                "evidence_ids": list(field.evidence_ids)}
            if superseded is not None:
                audit_after["superseded_research_selection_id"] = superseded["selection_id"]
            s.run.human_approved = False
        elif body.kind == "taxonomy_resolution":
            if not s.run.lookups or s.run.lookups[-1].status.value not in {
                "success",
                "ambiguous",
            }:
                raise ValueError("A completed candidate-bearing lookup is required")
            lookup = s.run.lookups[-1]
            selected = str(body.after.get("authority_id", ""))
            choices = [
                candidate.get("usage", candidate) for candidate in lookup.candidates
            ]
            choice = next(
                (
                    candidate
                    for candidate in choices
                    if str(candidate.get("key", "")) == selected and selected
                ),
                None,
            )
            if choice is None or not choice.get("scientificName"):
                raise ValueError("Select a retained authoritative candidate")
            evidence = Evidence(
                kind="authority_selection",
                source=lookup.id,
                locator="candidate:" + selected,
                excerpt=str(choice),
                raw_ref=lookup.raw_ref,
                digest=lookup.digest,
            )
            s.run.evidence.append(evidence)
            s.run.fields["taxon"].normalized = choice["scientificName"]
            s.run.fields["taxon"].authority_id = selected
            s.run.fields["taxon"].evidence_ids.append(evidence.id)
            superseded = s.run.dependencies.get("human_review_field_locks", {}).pop("taxon", None)
            audit_after = {"field_key": "taxon", "value": choice["scientificName"],
                "authority_id": selected, "evidence_ids": list(s.run.fields["taxon"].evidence_ids)}
            if superseded is not None:
                audit_after["superseded_research_selection_id"] = superseded["selection_id"]
            s.run.human_approved = False
        elif body.kind == "capability_defer":
            reason_code = body.after.get("capability_reason")
            retry = body.after.get("retry_eligibility")
            if (
                reason_code not in {"unsupported_script", "severe_source_damage"}
                or not isinstance(retry, str)
                or not retry.strip()
            ):
                raise ValueError(
                    "Documented capability reason and retry eligibility required"
                )
            if not s.run.regions or any(
                len([o for o in s.run.observations if o.region_id == r.id]) < 2
                for r in s.run.regions
            ):
                raise ValueError(
                    "All independent attempts must finish before capability deferral"
                )
            if not all(
                o.unreadable_spans or o.literal_text.strip() == "[unreadable]"
                for o in s.run.observations
            ):
                raise ValueError(
                    "Capability deferral requires retained unreadable-source observations"
                )
            s.run.capability_reason = reason_code
            s.run.retry_eligibility = retry
            s.run.completed_steps.append("capability_attempts_exhausted")
        elif body.kind == "reading_metadata":
            from .reading_declarations import DeclarationCandidates, record_human

            observation = next(
                (o for o in s.run.observations if o.id == body.target_id), None
            )
            if observation is None:
                raise ValueError(
                    "Reading metadata requires a current observation target"
                )
            candidates = DeclarationCandidates.model_validate(body.after)
            if pilot:
                verify_pilot_observation(s, observation, blobs)
            else:
                verify_evidence(s, blobs)
            record_human(s, observation, candidates, user, body.reason, blobs)
            s.run.human_approved = False
            if not pilot:
                refresh_review_evidence(s, blobs, metadata_only=True)
        elif body.kind == "approve":
            approve(s.run)
        elif body.kind == "coverage":
            s.run.coverage_confirmed = body.after.get("confirmed") is True
        else:
            raise ValueError("Unsupported review decision")
        if body.kind in {"field", "research_candidate", "authority_resolution", "taxonomy_resolution"}:
            # A person decided or selected the field, whatever the payload holds: recorded on the run
            # (run.person_decided_fields), so no second-opinion mark is derived on it, and named in the
            # audit as recorded so it is never adopted again at load (field_research/second_opinion.py).
            from ..field_research import second_opinion

            decided = "taxon" if body.kind == "taxonomy_resolution" else body.target_id
            second_opinion.decided(s.run, decided)
            audit_after = {**audit_after, second_opinion.DECIDED_MARK: decided}
        if pilot:
            s.run.stage = "processing_blocked"
            s.run.blocker = pilot_blocker
            s.run.disposition = None
            s.run.human_approved = False
            s.run.review_risk = pilot_risk
        if not pilot and (s.run.stage == "finalized" or body.kind in {"approve", "capability_defer"}):
            try:
                verify_evidence(s, blobs)
                if s.run.blocker == "evidence_integrity_failure":
                    s.run.blocker = None
            except EvidenceIntegrityError:
                s.run.blocker = "evidence_integrity_failure"
            phase_result = None
            if FIELD_RESEARCH in s.run.completed_steps and body.kind != "capability_defer":
                # Field research's own clearance rules decide its run; a person's
                # decision waits for their approval (person_acted, above).
                from ..field_research.step import refinalize
                refinalize(s.run)
            else:
                if (
                    s.run.blocker != "evidence_integrity_failure"
                    and body.kind != "reading_metadata"
                ):
                    phase_result = refresh_review_evidence(s, blobs)
                finalize(s.run)
            if phase_result is not None:
                apply_phase_gate(s.run, phase_result)
        reassessment = s.run.dependencies.get("location_reassessment")
        if (body.kind in {"field", "authority_resolution"} and isinstance(reassessment, dict)
                and body.target_id in reassessment.get("fields", [])):
            reassessment["fields"] = [name for name in reassessment["fields"] if name != body.target_id]
            reassessment["protected"] = sorted(set(reassessment.get("protected", [])) | {body.target_id})
        s.audit.append(
            AuditEvent(
                actor=user,
                action="review_" + body.kind,
                reason=body.reason,
                before=before,
                after=audit_after,
            )
        )
        if pending_specimen is not None:
            return s
        s = save_recoverably(
            repository,
            p,
            s,
            body.expected_revision,
            "decision:" + idempotency_key,
            digest(body.model_dump()),
        )
        schedule_local(p, s, background_tasks)
        return render_workspace(s, p, mutation_committed=True)

    def candidate_decisions(organization_id, specimen_id, decisions, background_tasks, user, request_key):
        from ..research_harness.human_review import CandidateReviewContext, REPORT_KEY
        p, specimen = find(user, organization_id, specimen_id)
        principal(user, organization_id, p.scope.collection_id, review=True)
        request_digest = digest([item.model_dump(mode="json") for item in decisions])
        base_revision = decisions[0].expected_revision
        # Read the immutable result revision too: a later edit may have replaced
        # its report pointer, but cannot erase the original retry receipt.
        replay = specimen
        if specimen.version > base_revision + 1:
            replay = repository.version(p.scope, specimen_id, base_revision + 1)
            sensitivity_access(user, p, replay.asset.sensitive)
        retained = replay.run.dependencies.get(REPORT_KEY, {})
        if retained.get("request_key") == request_key and retained.get("actor") == user:
            if retained.get("request_digest") != request_digest:
                raise Conflict("Idempotency key reused with different request")
            saved = repository.save(p, replay, base_revision,
                "research-review:" + request_key, request_digest)
            return render_workspace(saved, p, mutation_committed=True)
        if specimen.version != base_revision:
            raise Conflict("Record changed; reopen before selecting a candidate")
        # Every candidate-bearing record is one transaction, even when ordinary
        # edits accompany the choices. Resolve all selections before any edit.
        context = asyncio.run(CandidateReviewContext.load(app.state.research_discovery,
            p, specimen, decisions, repository=repository, blobs=blobs,
            capture_blobs=research_capture_blobs))
        for item in decisions:
            specimen = apply_decision(organization_id, specimen_id, item, background_tasks,
                user=user, idempotency_key=request_key,
                review_context=context, pending_specimen=specimen)
        if specimen.run.stage not in {"finalized", "processing_blocked"}:
            finalize(specimen.run)
        context.retain_report(specimen, blobs, request_key=request_key,
            request_digest=request_digest, actor=user)
        asyncio.run(context.recheck(app.state.research_discovery, p, specimen_id))
        # Do not schedule a worker from a human choice. A later explicit process
        # action needs a fresh validated binding and imported human locks.
        saved = repository.save(p, specimen, base_revision,
            "research-review:" + request_key, request_digest)
        return render_workspace(saved, p, mutation_committed=True)

    @app.post(prefix + "/specimens/{specimen_id}/decisions")
    def decision(organization_id: str, specimen_id: str, body: DecisionInput,
                 background_tasks: BackgroundTasks, user=Depends(identity),
                 idempotency_key: str = Header(default="")):
        key(idempotency_key)
        if body.kind == "research_candidate":
            return candidate_decisions(organization_id, specimen_id, [body],
                background_tasks, user, idempotency_key)
        return apply_decision(organization_id, specimen_id, body, background_tasks,
            user=user, idempotency_key=idempotency_key)

    @app.post(prefix + "/decisions:batch")
    def decisions_batch(
        organization_id: str,
        body: DecisionBatchInput,
        background_tasks: BackgroundTasks,
        user=Depends(identity),
        idempotency_key: str = Header(default=""),
    ):
        """Several review decisions in one call, with one outcome per decision.

        Candidate-bearing decisions on one specimen use one canonical CAS;
        ordinary-only groups retain sequential saves. This exists because a reviewer acting on a selection
        is one action, and sending it as one call per record makes the count on
        the confirmation a promise the wire cannot keep: some calls land, some
        do not, and nothing reports which.

        It never answers a single opaque error. Every decision gets its own
        row in `results`, with the same error code the same decision would have
        received on its own endpoint. A decision refused for one record does
        not stop the others; it stops only the later decisions addressed at
        that same record, which are reported as `skipped` rather than
        `refused`, because they were never attempted.

        Nothing here is atomic across records, and the answer says so by
        counting. What landed, landed: this product supersedes rather than
        deletes, so a partly applied batch is a set of recorded decisions, not
        a half-written one.
        """
        key(idempotency_key)
        if not body.reason.strip():
            raise ValueError("Review reason required")
        # A key per decision, because the server reconciles a retry on the key.
        # Two decisions sharing one would reconcile as a single decision and
        # the second would be silently dropped.
        entry_keys = [
            item.idempotency_key or f"{idempotency_key}-{index}"
            for index, item in enumerate(body.decisions)
        ]
        if len(set(entry_keys)) != len(entry_keys):
            raise ValueError("Each decision in a batch needs its own key")
        # The first decision for a record names the version the reviewer was
        # looking at, and every later decision for that record must name the
        # same one. The server threads the rest, so it decides whether a later
        # correction still applies, rather than a client guessing between its
        # own calls.
        base: dict[str, tuple[int, str]] = {}
        for item in body.decisions:
            seen = base.setdefault(
                item.specimen_id,
                (item.expected_revision, item.base_record_version_id),
            )
            if seen != (item.expected_revision, item.base_record_version_id):
                raise ValueError("Decisions on one record share one base version")

        candidate_records = {item.specimen_id for item in body.decisions if item.kind == "research_candidate"}
        candidate_saved = {}
        current = dict(base)
        stopped: set[str] = set()
        results: list[dict] = []
        for index, item in enumerate(body.decisions):
            entry = {
                "index": index,
                "specimen_id": item.specimen_id,
                "kind": item.kind,
                "idempotency_key": entry_keys[index],
            }
            if item.specimen_id in stopped:
                results.append(dict(entry, outcome="skipped"))
                continue
            revision, version_id = current[item.specimen_id]
            try:
                if item.specimen_id in candidate_records:
                    if item.specimen_id not in candidate_saved:
                        group = [DecisionInput(
                            expected_revision=member.expected_revision, reason=body.reason,
                            base_record_version_id=member.base_record_version_id, kind=member.kind,
                            target_id=member.target_id, before=member.before, after=member.after,
                            evidence_ids=member.evidence_ids)
                            for member in body.decisions if member.specimen_id == item.specimen_id]
                        candidate_saved[item.specimen_id] = candidate_decisions(organization_id,
                            item.specimen_id, group, background_tasks, user,
                            digest({"batch_key": idempotency_key, "specimen_id": item.specimen_id,
                                "entry_keys": [entry_keys[i] for i, member in enumerate(body.decisions)
                                    if member.specimen_id == item.specimen_id]}))
                    saved = candidate_saved[item.specimen_id]
                else:
                    saved = decision(
                        organization_id,
                        item.specimen_id,
                        DecisionInput(
                            expected_revision=revision,
                            reason=body.reason,
                            base_record_version_id=version_id,
                            kind=item.kind,
                            target_id=item.target_id,
                            before=item.before,
                            after=item.after,
                            evidence_ids=item.evidence_ids,
                        ),
                        background_tasks,
                        user=user,
                        idempotency_key=entry_keys[index],
                    )
            except WorkspaceTooLarge as oversized:
                # The decision was committed and only the rendered record was
                # too large to return. Reporting it as refused would tell the
                # reviewer the opposite of what happened to the record.
                current[item.specimen_id] = (
                    oversized.details["revision"],
                    oversized.details["record_version_id"],
                )
                results.append(
                    dict(
                        entry,
                        outcome="applied",
                        revision=oversized.details["revision"],
                        record_version_id=oversized.details["record_version_id"],
                        artifact_required=True,
                    )
                )
                continue
            except Exception as refusal:
                status, code, category, message = classify_error(refusal)
                stopped.add(item.specimen_id)
                results.append(
                    dict(
                        entry,
                        outcome="refused",
                        error={
                            "status": status,
                            "code": code,
                            "category": category,
                            "message": message,
                        },
                    )
                )
                continue
            current[item.specimen_id] = (
                saved["revision"],
                saved["record_version_id"],
            )
            results.append(
                dict(
                    entry,
                    outcome="applied",
                    revision=saved["revision"],
                    record_version_id=saved["record_version_id"],
                    disposition=saved["disposition"],
                )
            )

        def counted(outcome: str) -> int:
            return sum(1 for row in results if row["outcome"] == outcome)

        return {
            "requested": len(results),
            "applied": counted("applied"),
            "refused": counted("refused"),
            "skipped": counted("skipped"),
            "results": results,
        }

    @app.post(prefix + "/specimens/{specimen_id}/regions")
    def regions(
        organization_id: str,
        specimen_id: str,
        body: RegionsInput,
        background_tasks: BackgroundTasks,
        user=Depends(identity),
        idempotency_key: str = Header(default=""),
    ):
        p, s = find(user, organization_id, specimen_id)
        if "evidence_pilot" in s.run.dependencies:
            raise Conflict("Evidence pilot permits retained-evidence corrections only")
        if has_active_lease(s.run):
            raise Conflict(
                "An external effect is still leased; wait for its result or lease expiry"
            )
        principal(user, organization_id, p.scope.collection_id, review=True)
        if not body.reason.strip() or body.base_run_id != s.run.id:
            raise ValueError("Current run and reason required")
        if len({r.id for r in body.regions}) != len(body.regions):
            raise ValueError("Duplicate region IDs")
        for r in body.regions:
            if (
                r.asset_id != s.asset.id
                or r.x + r.width > s.asset.width
                or r.y + r.height > s.asset.height
            ):
                raise ValueError("Region outside original")
        old = s.run.model_copy(deep=True)
        s.previous_runs.append(old)
        s.run = Run(
            first_pass_path=UNITS,
            profile=old.profile,
            profile_snapshot=old.profile_snapshot,
            profile_rules=old.profile_rules,
            risk_policy_snapshot=old.risk_policy_snapshot,
            profile_registry_version=old.profile_registry_version,
            classification=old.classification,
            classification_raw_sha256=old.classification_raw_sha256,
            classification_selection=old.classification_selection,
            fields={name: FieldValue() for name in (old.field_groups or old.fields)},
            field_groups=old.field_groups,
            regions=body.regions,
            coverage_confirmed=True,
            completed_steps=["classify", "segment"],
            stage="transcribe",
        )
        s.audit.append(
            AuditEvent(
                actor=user,
                action="review_regions",
                reason=body.reason,
                before={"run_id": old.id},
                after={"run_id": s.run.id},
            )
        )
        request_processing(s, user)
        saved = repository.save(
            p,
            s,
            body.expected_revision,
            "regions:" + key(idempotency_key),
            digest(body.model_dump()),
        )
        schedule_local(p, saved, background_tasks)
        return render_workspace(saved, p, mutation_committed=True)

    @app.post(prefix + "/specimens/{specimen_id}/classification")
    def classification(
        organization_id: str,
        specimen_id: str,
        body: ClassificationInput,
        background_tasks: BackgroundTasks,
        user=Depends(identity),
        idempotency_key: str = Header(default=""),
    ):
        p, s = find(user, organization_id, specimen_id)
        if "evidence_pilot" in s.run.dependencies:
            raise Conflict("Evidence pilot permits retained-evidence corrections only")
        if has_active_lease(s.run):
            raise Conflict(
                "An external effect is still leased; wait for its result or lease expiry"
            )
        principal(user, organization_id, p.scope.collection_id, review=True)
        if body.collection_id != p.scope.collection_id:
            raise ValueError(
                "No published profile mapping for requested collection; transfer requires separate authorization"
            )
        if not body.reason.strip():
            raise ValueError("Reason required")
        resolution = registry.resolve(body.profile_collection_id)
        if resolution.status != "selected":
            raise ValueError("Published profile unavailable: " + resolution.reason)
        s.previous_runs.append(s.run)
        s.run = Run(
            first_pass_path=UNITS,
            profile=s.run.profile,
            classification_selection=ManualSelection(
                collection_id=body.profile_collection_id,
                actor_id=user,
                reason=body.reason,
            ).model_dump(mode="json"),
        )
        s.audit.append(
            AuditEvent(
                actor=user,
                action="review_classification",
                reason=body.reason,
                after={
                    "profile_collection_id": body.profile_collection_id,
                    "profile_version": resolution.profile.version,
                },
            )
        )
        request_processing(s, user)
        saved = repository.save(
            p,
            s,
            body.expected_revision,
            "classification:" + key(idempotency_key),
            digest(body.model_dump()),
        )
        schedule_local(p, saved, background_tasks)
        return render_workspace(saved, p, mutation_committed=True)

    @app.post(prefix + "/runs/{run_id}/actions")
    def action(
        organization_id: str,
        run_id: str,
        body: ActionInput,
        background_tasks: BackgroundTasks,
        user=Depends(identity),
        idempotency_key: str = Header(default=""),
    ):
        for m in member_rows(user):
            if m["organization_id"] != organization_id:
                continue
            p = principal(user, organization_id, m["collection_id"], write=True)
            if body.action == "reprocess" and callable(getattr(repository, "execute", None)):
                from .human_field_carry import replay_reprocess
                request_key = key(idempotency_key)
                # Receipt-first reconciliation also works after active_run_id
                # changed. Scope/sensitivity remain the normal record reader's.
                replayed = replay_reprocess(repository, p.scope, run_id, request_key,
                    body.expected_revision, digest(body.model_dump()), blobs)
                if replayed is not None:
                    current = repository.get(p.scope, replayed.id)
                    sensitivity_access(user, p, current.asset.sensitive)
                    sensitivity_access(user, p, replayed.asset.sensitive)
                    return summary(replayed, p.role)
            for s in exact_records(p, user, active_run_id=run_id):
                if s.run.id != run_id:
                    continue
                s = s.model_copy(deep=True)
                if body.action == "reconcile" and p.role != RECONCILE_ROLE:
                    raise PermissionError("Reconciling an unknown outcome needs an administrator")
                if "evidence_pilot" in s.run.dependencies:
                    raise Conflict("Evidence pilot permits retained-evidence corrections only")
                if s.run.blocker == "external_outcome_unknown" and body.action in {"retry", "resume", "reprocess", "reassess_locations"}:
                    if not (
                        body.action == "reprocess"
                        and p.role == RECONCILE_ROLE
                        and unknown_outcome_run_replaceable(s.run)
                    ):
                        raise Conflict("Unknown external outcome requires operator reconciliation")
                if not body.reason.strip():
                    raise ValueError("Action reason required")
                if body.action in {"retry", "resume", "reprocess", "reconcile", "reassess_locations"} and has_active_lease(
                    s.run
                ):
                    raise Conflict(
                        "An external effect is still leased; concurrent retry is prohibited"
                    )
                if body.action == "reassess_locations":
                    protected = current_human_location_fields(repository, s)
                    fields = requeue_location_reassessment(s.run, protected, specimen=s)
                    if not fields:
                        raise Conflict("Location reassessment requires completed research, unsettled automatic locations and a remaining attempt")
                    action_event = AuditEvent(actor=user, action=body.action, reason=body.reason,
                        before={"run_id": s.run.id, "attempt": s.run.attempts.get("field_research", 0),
                            "fields": {field: s.run.fields[field].model_dump(mode="json") for field in fields if field in s.run.fields}},
                        after={"run_id": s.run.id, "attempt": s.run.dependencies["location_reassessment"]["attempt"],
                            "fields": fields})
                    if authorization := s.run.dependencies["location_reassessment"].get("authorization_id"):
                        action_event.after["authorization_id"] = authorization
                    s.run.disposition = None
                    s.run.stage = "plan"
                elif body.action in {"retry", "resume"}:
                    rerun_field_research = (
                        body.action == "retry" and requeue_completed_field_research(s.run)
                    )
                    s.run.blocker = None
                    s.run.disposition = None
                    s.run.stage = (
                        "plan" if rerun_field_research else Workflow.next_step(s.run).split(":")[0]
                    )
                    if s.run.lookups and s.run.lookups[-1].status.value not in {
                        "success",
                        "no_match",
                        "ambiguous",
                    }:
                        # Retain failed attempts as history, but rerun the failed lookup.
                        pass
                elif body.action in {"pause", "cancel"}:
                    s.run.stage = "paused" if body.action == "pause" else "cancelled"
                    s.run.disposition = None
                elif body.action == "reconcile":
                    # An unknown outcome of a model reading is settled by reading
                    # again. The earlier reservation, the attempt count and the
                    # circuit are untouched: the unknown spend stays counted in
                    # full, and the next run of the step reserves its own.
                    if s.run.blocker != "external_outcome_unknown":
                        raise Conflict("Only a run blocked by an unknown external outcome can be reconciled")
                    if s.run.stage == "cancelled":
                        raise Conflict("A cancelled run stays stopped; reconciling would queue paid work")
                    step = reconcilable_step(s.run)
                    if step is None:
                        raise Conflict(
                            "Reconcile is refused: the blocked step is not a model reading "
                            "that is safe to run again, so a repeat could write a record twice"
                        )
                    action_event = AuditEvent(
                        actor=user,
                        action=body.action,
                        reason=body.reason,
                        before={
                            "blocker": s.run.blocker,
                            "stage": s.run.stage,
                            "step": step,
                            "attempt": s.run.attempts.get(step, 0),
                            "lease_until": s.run.lease_until,
                        },
                        after={"blocker": None, "lease_until": None, "step": step},
                    )
                    # A paused run stays paused: the blocker and the lease are
                    # cleared and nothing is queued, so a person resumes it later.
                    keep_paused = s.run.stage == "paused"
                    from .workflow import resolve_step_unknown_outcomes

                    # The person settled the unknown outcome: its kind is no
                    # longer recorded, so the run keeps its pins (#146).
                    resolve_step_unknown_outcomes(s.run, step)
                    s.run.blocker = None
                    s.run.lease_until = None
                    s.run.disposition = None
                    s.run.stage = "paused" if keep_paused else step.split(":")[0]
                elif body.action == "reprocess":
                    if s.run.dependencies.get("human_review_field_locks"):
                        raise Conflict("Reprocessing cannot discard retained human field selections")
                    from .human_field_carry import prepare, install, keep_regions
                    next_run = Run(profile=s.run.profile,
                        classification_selection=s.run.classification_selection,
                        first_pass_path=UNITS)
                    action_event = AuditEvent(actor=user, action=body.action, reason=body.reason)
                    carries = prepare(repository, s, next_run.id, action_event, blobs)
                    keep_regions(action_event, s.run, next_run)
                    s.previous_runs.append(s.run)
                    s.run = next_run
                    install(s, carries, blobs)
                else:
                    raise ValueError("Unsupported action")
                if body.action == "reassess_locations":
                    # Queue through the existing lane without renewing the run's
                    # pinned limits, prices or shared ledger identity.
                    policy = s.run.profile.execution.model_copy(deep=True)
                    request_processing(s, user)
                    s.run.profile.execution = policy
                elif body.action in {"retry", "resume", "reprocess"} or (
                    body.action == "reconcile" and s.run.stage != "paused"
                ):
                    request_processing(s, user)
                s.audit.append(action_event if body.action in {"reprocess", "reconcile", "reassess_locations"} else
                    AuditEvent(actor=user, action=body.action, reason=body.reason))
                saved = repository.save(
                    p,
                    s,
                    body.expected_revision,
                    "action:" + key(idempotency_key),
                    digest(body.model_dump()),
                )
                if body.action == "reprocess" and saved.run.dependencies.get("preserved_human_fields"):
                    from .human_field_carry import verify
                    # Prove the ACTUAL immutable save/audit before dispatch. Never
                    # amend that snapshot to insert a claimed server audit ID.
                    verify(repository, saved, blobs)
                schedule_local(p, saved, background_tasks)
                return summary(saved, p.role)
        raise Missing(run_id)

    @app.get(prefix + "/runs/{run_id}/events")
    def events(
        organization_id: str,
        run_id: str,
        user=Depends(identity),
        after_sequence: int = 0,
    ):
        for m in member_rows(user):
            if m["organization_id"] != organization_id:
                continue
            p = principal(user, organization_id, m["collection_id"])
            for s in exact_records(p, user, active_run_id=run_id):
                if s.run.id == run_id:
                    return {
                        "items": [
                            dict(e.model_dump(), sequence=s.audit_offset + i + 1)
                            for i, e in enumerate(s.audit)
                            if s.audit_offset + i + 1 > after_sequence
                        ],
                        "next_cursor": None,
                        "blocker": s.run.blocker,
                    }
        raise Missing(run_id)

    # Synthetic mode drains inside the request for the deterministic UI demo. Every
    # other mode queues the run and starts the worker job, which does the processing
    # (LANE.md T1); the API never runs inference.
    @app.post(prefix + "/specimens/{specimen_id}/process")
    def process(
        organization_id: str,
        specimen_id: str,
        response: Response,
        user=Depends(identity),
        idempotency_key: str = Header(default=""),
    ):
        p, s = find(user, organization_id, specimen_id)
        # Starting processing is paid work: the operator membership that uploads
        # and run actions require (CONTRACTS.md 48-49, 63), never a viewer's
        # (the coordinator's ruling of 03:57Z on 2026-09-29).
        principal(user, organization_id, p.scope.collection_id, write=True)
        if "evidence_pilot" in s.run.dependencies:
            raise Conflict("Evidence pilot permits retained-evidence corrections only")
        if mode == "synthetic":
            return render_workspace(workflow.drain(p, s.id), p, mutation_committed=True)
        request_key = key(idempotency_key)
        refuse_sensitive(s)
        if s.run.stage == "ingested":
            request_processing(s, user)
            s.audit.append(
                AuditEvent(actor=user, action="process", reason="Processing requested")
            )
            s = repository.save(
                p, s, s.version, "process:" + request_key, digest({"process": s.run.id})
            )
        elif not processable(s.run):
            raise LaneConflict(
                "run_action_required",
                f"The run is {run_status(s.run)}; a run action continues it",
            )
        response.status_code = 202
        dispatch = start_worker(p.scope).model_dump()
        return dict(in_line(p, s, summary(s, p.role)), dispatch=dispatch)

    # Optional monthly budget caps (cost meter, docs/execution/golive/
    # TENANT_BUDGETS.md). An active admin of any collection of the organization
    # sets or clears the organization's cap or one collection's. The worker
    # enforces them before each paid step; none is set by default.
    @app.put(prefix + "/costs/caps")
    def set_cost_cap(organization_id: str, body: TenantCapInput, user=Depends(identity)):
        from uuid import UUID

        from .tenant_budget import TenantBudgetUnavailable

        actor_uid.set(user)
        administered = cap_administrator_collections(user, organization_id)
        if not administered:
            raise PermissionError("An organization administrator sets budget caps")
        if not all(callable(getattr(repository, name, None)) for name in ("tenant_caps", "set_tenant_cap")):
            return JSONResponse(status_code=503, content={"error": {
                "code": "cost_meter_unavailable", "category": "operational",
                "message": "This deployment keeps no budget caps", "retryable": False,
                "request_id": uid(), "details": {},
            }})
        scope = Scope(organization_id=organization_id, collection_id=administered[0])

        def refused():
            # The connector refused a read or the write as this membership. It
            # is an authorization answer (403) when the caller's memberships,
            # read again, no longer hold an active admin row of that
            # collection; otherwise the store's own (503), as caps that cannot
            # be read are.
            if scope.collection_id not in cap_administrator_collections(user, organization_id):
                return PermissionError("The connector refused this administrator's cap")
            return OperationalBlock("tenant_budget_unavailable")

        def caps():
            try:
                return repository.tenant_caps(scope)
            except (TenantBudgetUnavailable, ValueError, KeyError, TypeError):
                raise OperationalBlock("tenant_budget_unavailable") from None  # 503
            except Conflict:
                raise refused() from None

        key = "organization"
        if body.collection_id is not None:
            try:
                key = str(UUID(body.collection_id))
            except ValueError:
                raise ValueError("collection_id must be a collection id") from None
            if key not in {row["id"] for row in caps()["collections"]}:
                raise ValueError("collection_id names no collection of this organization")
        try:
            repository.set_tenant_cap(scope, key, body.monthly_cap_micros)
        except Conflict:
            # The body was checked above: a refusal the membership explains (an
            # admin row no longer active) is 403, any other 503.
            raise refused() from None
        rows = caps()["caps"]
        return {
            "organization_id": organization_id,
            "caps": [
                {
                    "collection_id": None if row["collection_key"] == "organization" else row["collection_key"],
                    "monthly_cap_micros": row["monthly_cap_micros"],
                }
                for row in sorted(rows, key=lambda row: (row["collection_key"] != "organization", row["collection_key"]))
                if row["monthly_cap_micros"] is not None
            ],
        }

    # Research uses the same verifier and current membership source as the
    # host, with an async lifetime so ContextVar state reaches every await and
    # asyncio.to_thread read, and is reset on cancellation/error as well.
    async def research_principal(
        organization_id: str, collection_id: str,
        authorization: str = Header(default=""),
        x_firebase_appcheck: str = Header(default=""),
    ):
        if not authorization.startswith("Bearer "):
            raise HTTPException(401, "research_access_required")
        bearer = authorization[7:]
        if mode == "synthetic":
            if not hmac.compare_digest(bearer, token or ""):
                raise HTTPException(401, "research_access_required")
            user = "synthetic-reviewer"
        else:
            if identity_verifier is None:
                raise OperationalBlock("firebase_identity_verifier_not_configured")
            user = await asyncio.to_thread(identity_verifier, bearer, x_firebase_appcheck)
        with verified_actor_context(user):
            rows = await asyncio.to_thread(member_rows, user)
            matching = [row for row in rows if
                        row.get("organization_id") == organization_id and
                        row.get("collection_id") == collection_id]
            if len(matching) != 1 or matching[0].get("role") not in {
                "viewer", "operator", "reviewer", "manager", "admin",
            }:
                raise PermissionError("research_access_denied")
            yield Principal(
                user_id=user,
                scope=Scope(organization_id=organization_id, collection_id=collection_id),
                role=matching[0]["role"],
            )

    from ..research_harness.api import (
        create_research_discovery_router, create_research_router,
    )
    from ..research_harness.discovery import DiscoveredResearchService, ResearchDiscovery

    binding_repository = research_binding_repository
    if binding_repository is None and callable(getattr(repository, "current_research_binding", None)):
        binding_repository = repository
    store_factory = research_store_factory
    if store_factory is None and binding_repository is repository:
        store_factory = getattr(repository, "research_store", None)
    async def research_access(principal, sensitive):
        # Re-read membership after discovery, including classification and role
        # changes. A previously verified Principal is not a permanent grant.
        rows = await asyncio.to_thread(member_rows, principal.user_id)
        matching = [row for row in rows if
                    row.get("organization_id") == principal.scope.organization_id and
                    row.get("collection_id") == principal.scope.collection_id]
        if (len(matching) != 1 or matching[0].get("role") != principal.role
            or (sensitive is not False and matching[0].get("can_view_sensitive") is not True)):
            raise PermissionError("research_access_denied")

    if research_version == "v2":
        from ..research_harness.discovery_v2 import ResearchDiscoveryV2, ResearchDiscoveryResultV2
        discovery = ResearchDiscoveryV2(repository, verify_access=research_access,
            worker_dispatcher=worker_dispatcher, worker_readiness=research_derivation_ready)
        discovery_result_model = ResearchDiscoveryResultV2
    elif research_version == "v1":
        from ..research_harness.discovery import ResearchDiscoveryResult
        discovery = ResearchDiscovery(binding_repository, store_factory=store_factory,
                                      verify_access=research_access)
        discovery_result_model = ResearchDiscoveryResult
    else:
        raise ValueError("explicit_research_publication_version_required")
    from ..research_harness.human_review import (
        HistoricalResearchDiscovery, HistoricalReviewDiscovery, QualifiedProposalService,
    )
    def load_research_specimen(p, specimen_id):
        current_principal, specimen = find(p.user_id, p.scope.organization_id, specimen_id)
        if current_principal.scope != p.scope or current_principal.role != p.role:
            raise PermissionError("research_access_denied")
        return specimen
    discovery = HistoricalReviewDiscovery(discovery, load_specimen=load_research_specimen,
        blobs=blobs, contract_version="canonical-binding/" + research_version)
    discovery_result_model = discovery_result_model | HistoricalResearchDiscovery
    app.include_router(create_research_discovery_router(
        discovery, verified_principal_dependency=research_principal,
        result_model=discovery_result_model,
    ))
    app.include_router(create_research_router(
        QualifiedProposalService(DiscoveredResearchService(discovery),
            discovery=discovery, repository=repository, blobs=blobs,
            capture_blobs=research_capture_blobs, load_specimen=load_research_specimen),
        verified_principal_dependency=research_principal,
    ))
    from ..research_harness.derivation_api import create_derivation_router
    from ..research_harness.derivation_service import ResearchDerivationService
    derivation = ResearchDerivationService(repository=repository, blobs=blobs,
        discovery=discovery, load_specimen=load_research_specimen,
        ready=research_derivation_ready, schedule_derivation=schedule_derivation,
        capture_blobs=research_capture_blobs,
        wake_worker=(lambda p: start_worker(p.scope)) if worker_dispatcher is not None else None)
    app.include_router(create_derivation_router(derivation,
        verified_principal_dependency=research_principal))
    app.state.research_derivation = derivation
    app.state.research_discovery = discovery
    app.state.workflow = workflow
    from .bulk_intake import IntakeService
    from .intake_routes import install_intake_routes
    from .intake_worker import IntakeWorker
    from .intake_sources import IntakeSources
    from .intake_source_routes import install_source_routes
    from .lane_dispatch import dispatch_for_scope
    intake = IntakeService(repository, blobs,
        authorize=lambda p: principal(p.user_id, p.scope.organization_id, p.scope.collection_id, write=True),
        classify=lambda p, sensitive: sensitivity_access(p.user_id, p, sensitive),
        queue_specimen=lambda s, user: queue_on_intake(s, registry, user) if mode != 'synthetic' else None,
        dispatch_pipeline=lambda p, s: process_background(p, s.id) if mode == 'synthetic' else start_worker(p.scope),
        dispatch_intake=(lambda p: dispatch_for_scope(intake_dispatcher, p.scope)) if intake_dispatcher else None,
        sources=intake_sources or IntakeSources(source_registry=source_registry, source_reader=source_reader),
        codec_policy=codec_policy, synthetic=mode == 'synthetic',
        codec_policy_for_scope=lambda scope: collection_codec_policy(scope.collection_id))
    app.state.intake = intake
    connections = None
    if intake_oauth_config:
        from .intake_connections import ConnectionManager
        from .intake_cloud_sources import CloudSource
        if intake_secret_store is None:
            raise ValueError('OAuth configuration requires protected credential storage')
        connections = ConnectionManager(intake, intake_oauth_config, intake_secret_store)
        intake.sources.providers.update({name: CloudSource(connections, name) for name in intake_oauth_config})
    app.state.intake_connections = connections
    install_source_routes(app, prefix, intake, connections, identity=identity, principal=principal, origins=origins)
    install_intake_routes(app, prefix, intake, identity=identity, principal=principal,
        local_drain=IntakeWorker(intake).drain if mode == 'synthetic' else None)
    return app


def local_app(
    root: Path,
    token: str,
    persistence: str = "sqlite",
    *,
    source_registry=None,
    source_reader=None,
):
    if persistence not in {"sqlite", "sql-emulator"}:
        raise ValueError("Invalid local persistence")
    if persistence == "sql-emulator":
        from .production import SqlConnectRepository, sql_emulator_host

        repository = SqlConnectRepository(
            project="demo-specimen-data", emulator_host=sql_emulator_host()
        )
    else:
        repository = SQLiteRepository(root / "state.sqlite3")
    blobs = LocalBlobs(root / "blobs")
    return create_app(
        mode="synthetic",
        repository=repository,
        blobs=blobs,
        adapters=SyntheticAdapters(blobs, SYNTHETIC_TEXT),
        token=token,
        origins=["http://localhost:3000", "http://127.0.0.1:3000"],
        source_registry=source_registry,
        source_reader=source_reader,
    )
