"""Application-owned evidence contracts. No provider or database types escape here."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .reading_declarations import LanguageHandling
from .reading_units import ReadingUnits


def uid() -> str:
    return str(uuid4())


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ValueState(StrEnum):
    SUPPORTED = "supported"
    UNKNOWN = "unknown"
    UNRESOLVED = "unresolved"
    UNREADABLE = "unreadable"
    AMBIGUOUS = "ambiguous"
    NOT_PRESENT = "not_present"
    NOT_APPLICABLE = "not_applicable"


class Disposition(StrEnum):
    CLEARED = "cleared"
    REVIEW = "needs_human_review"
    DEFERRED = "deferred"


class LookupStatus(StrEnum):
    SUCCESS = "success"
    NO_MATCH = "no_match"
    AMBIGUOUS = "ambiguous"
    EMPTY = "empty_response"
    RATE_LIMITED = "rate_limited"
    TIMEOUT = "timeout"
    AUTHENTICATION = "authentication_error"
    AUTHORIZATION = "authorization_error"
    PROVIDER = "provider_error"
    MALFORMED = "malformed_response"
    POLICY = "policy_blocked"


OPERATIONAL = frozenset(
    {
        LookupStatus.RATE_LIMITED,
        LookupStatus.TIMEOUT,
        LookupStatus.AUTHENTICATION,
        LookupStatus.AUTHORIZATION,
        LookupStatus.PROVIDER,
        LookupStatus.MALFORMED,
        LookupStatus.POLICY,
    }
)
MANDATORY = (
    "fmnh_ins_number",
    "collection_code",
    "country",
    "province_state",
    "county",
    "city",
    "precise_location",
    "elevation_from_m",
    "elevation_to_m",
    "elevation_from_ft",
    "elevation_to_ft",
    "habitat",
    "collection_method",
    "date_visited_from",
    "date_visited_to",
    "collectors",
    "verbatim_dts",
    "taxon",
    "identified_by_irn",
    "date_identified",
)


class Scope(Record):
    organization_id: str = Field(min_length=1, max_length=100)
    collection_id: str = Field(min_length=1, max_length=100)


class Principal(Record):
    user_id: str
    scope: Scope
    role: str


class Asset(Record):
    # Omitted legacy classifications stay sensitive without changing old digests.
    sensitive: bool = Field(
        default=True, strict=True, exclude_if=lambda value: value is True
    )
    quality_diagnostics: dict = Field(default_factory=dict)
    view_derivative: dict | None = None
    processing_derivative: dict | None = None
    pixel_basis: str = "original_pixel_edges"
    id: str = Field(default_factory=uid)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    blob_ref: str
    media_type: str
    size_bytes: int = Field(gt=0, le=25000000)
    width: int = Field(gt=0, le=20000)
    height: int = Field(gt=0, le=20000)
    filename: str = Field(min_length=1, max_length=255)
    uploader: str
    created_at: str = Field(default_factory=now)


class Region(Record):
    rotation_quarter_turns: int = Field(default=0, ge=0, le=3)
    id: str = Field(default_factory=uid)
    asset_id: str
    x: int = Field(ge=0)
    y: int = Field(ge=0)
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    order: int = Field(ge=0)
    method: str
    version: str
    crop_ref: str | None = None
    mask_ref: str | None = None


class Observation(Record):
    latency_seconds: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    latency_basis: str | None = None
    finish_state: str | None = None
    completion_state: str | None = None
    parameters: dict | None = None
    provider_model_id: str | None = None
    input_asset_id: str | None = None
    input_crop_ref: str | None = None
    declaration_evidence: dict | None = None
    id: str = Field(default_factory=uid)
    region_id: str
    route_id: str
    model_id: str
    provider: str
    prompt_version: str
    input_sha256: str
    # A first-pass call's text request, apart from its crop (HARNESS.md 3).
    request_sha256: str | None = None
    literal_text: str
    unreadable_spans: list[str] = Field(default_factory=list)
    raw_ref: str
    raw_sha256: str
    created_at: str = Field(default_factory=now)
    input_tokens: int = 0
    output_tokens: int = 0


class ReadingSpan(Record):
    """The text between two character offsets of one reading."""

    start: int = Field(ge=0)
    end: int = Field(ge=0)
    text: str


class FirstPassDifference(Record):
    """One numbered difference between the readings, with the first pass's verdict:
    the supported reading's observation ID, `neither` or `uncertain`."""

    number: int = Field(ge=1)
    spans: dict[str, ReadingSpan]
    verdict: str
    material: bool


class FirstPassDecision(Record):
    """The first pass for one region: a reading chosen verbatim, or none."""

    region_id: str
    selected_observation_id: str | None
    rationale: str
    notes: dict[str, str]
    differences: list[FirstPassDifference]
    call: Observation


class ReaderHandoff(Record):
    """What one reading handed to the harness (HARNESS.md section 4)."""

    observation_id: str
    role: Literal["decided_transcript", "raw_reading"]
    handed_text: str
    note: str | None = None


class ReadingPairComparison(Record):
    """One pair of a label's readings, compared as a two-reading label's
    transcript records its one pair (status, reasons, disagreement ratio)."""

    left_observation_id: str
    right_observation_id: str
    status: str
    reasons: list[str] = Field(default_factory=list)
    disagreement_ratio: float | None = Field(
        default=None, ge=0, le=1, allow_inf_nan=False
    )


class Transcript(Record):
    value_state: ValueState | None = None
    region_id: str
    text: str | None = None
    observation_ids: list[str]
    alternatives: list[str]
    resolved: bool
    actor: str | None = None
    reason: str | None = None
    disagreement_ratio: float | None = Field(
        default=None, ge=0, le=1, allow_inf_nan=False
    )
    alignment_status: str | None = None
    alignment_algorithm: str | None = None
    alignment_reasons: list[str] = Field(default_factory=list)
    decision_kind: Literal["identical_readings", "first_pass", "human"] | None = None
    selected_observation_id: str | None = None
    first_pass_call: Observation | None = None
    differences: list[FirstPassDifference] = Field(default_factory=list)
    handoffs: list[ReaderHandoff] = Field(default_factory=list)
    # A label with more than two readings: every pair, in reading order (the
    # fields above report the least-agreeing pair). Omitted when empty, so a
    # two-reading label's transcript keeps its bytes.
    comparisons: list[ReadingPairComparison] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )


class Evidence(Record):
    id: str = Field(default_factory=uid)
    kind: str
    asset_id: str | None = None
    region_id: str | None = None
    observation_ids: list[str] = Field(default_factory=list)
    source: str
    # A lookup that found no single match has nothing to locate (#88, 4.4).
    locator: str | None
    excerpt: str
    raw_ref: str | None = None
    digest: str | None = None
    created_at: str = Field(default_factory=now)


class FieldValue(Record):
    state: ValueState = ValueState.UNKNOWN
    literal: str | None = None
    parsed: str | None = None
    normalized: str | None = None
    authority_id: str | None = None
    authority_identity: dict | None = None
    evidence_ids: list[str] = Field(default_factory=list)
    reason: str = "No supported source value"
    # Where the verbatim came from and what settled the value (G20, G27, G28;
    # data contract section 4.3). A field the first pass picked no reading for
    # keeps each reader's literal in `verbatim_by_observation` and none in
    # `literal`.
    input_source: Literal["decided_transcript", "raw_reading"] | None = None
    source_region_id: str | None = None
    source_observation_id: str | None = None
    verbatim_by_observation: dict[str, str] = Field(default_factory=dict)
    # Each verbatim's own input source: a field on two labels (G32) can mix a
    # decided transcript with raw readings.
    input_source_by_observation: dict[
        str, Literal["decided_transcript", "raw_reading"]
    ] = Field(default_factory=dict)
    # The readings whose verbatim settled the value; set exactly when
    # verbatim_by_observation is (agreed with S5 for G32).
    settled_observation_ids: list[str] = Field(default_factory=list)
    # G38's layer of this value: as written, settled by the harness, or
    # derived from other fields (G37), naming the fields it came from.
    layer: Literal["verbatim", "settled", "derived"] | None = None
    derived_from: list[str] = Field(default_factory=list)
    evidence_relations: dict[str, Literal["decides", "supports", "contradicts"]] = (
        Field(default_factory=dict)
    )
    precision: Literal["day", "month", "year"] | None = None
    century_rule: str | None = None


class ToolCallRecord(Record):
    """One attempt of one harness tool request, as the data contract reads it
    (#88, section 4.3; HAR-010): the call key agreed with S5, what was asked,
    of which reading, and the outcome."""

    call_key: str
    phase: Literal["lookup", "validate"]
    tool: str
    tool_version: str
    source: str | None
    field_keys: list[str]
    input_source: Literal["decided_transcript", "raw_reading"]
    region_id: str | None = None
    observation_id: str | None = None
    attempt: int = Field(ge=1)
    arguments: dict
    outcome: LookupStatus
    result: dict | None = None
    evidence_id: str | None = None
    started_at: str
    completed_at: str


class RunFinding(Record):
    """A warning or note that never routes the record by itself (G23, G27):
    unlike a reason, it does not send the record to review."""

    rule_id: str
    rule_version: str
    severity: Literal["warning", "info"]
    field_key: str | None = None
    reason_code: str
    evidence_ids: list[str] = Field(default_factory=list)


class Lookup(Record):
    id: str = Field(default_factory=uid)
    provider: str
    adapter_version: str
    query: dict[str, str]
    status: LookupStatus
    candidates: list[dict] = Field(default_factory=list)
    metadata: dict = Field(default_factory=dict)
    raw_ref: str | None = None
    digest: str | None = None
    retrieved_at: str = Field(default_factory=now)
    retry_after_seconds: int | None = None


class StageCostReservations(Record):
    """Externally reviewed microdollars per model-stage attempt, including retries.

    Reader entries cover the bounded agent invocation (including its schema
    retry). A workflow retry reserves the complete entry again. These are
    allocations supplied by the launch owner, not embedded provider prices.
    """

    version: Literal["stage-cost-reservations-v1"]
    cost_micros: dict[str, Annotated[int, Field(strict=True, gt=0, le=2**53 - 1)]] = (
        Field(min_length=1, max_length=64)
    )

    @field_validator("cost_micros", mode="before")
    @classmethod
    def restore_persisted_integers(cls, value, info):
        # SQL Connect's protobuf Struct stores JSON numbers as doubles. Only an
        # integrity-checked snapshot reader may normalize exact safe integers;
        # launch/config input remains strict and never accepts float or text.
        if (info.context or {}).get("persisted_snapshot") is True and isinstance(
            value, dict
        ):
            return {
                key: int(amount)
                if type(amount) is float and amount.is_integer() and 0 < amount < 2**53
                else amount
                for key, amount in value.items()
            }
        return value

    @model_validator(mode="after")
    def valid_stages(self):
        import re

        if any(
            stage not in {"segment", "classify", "parse", "first_pass"}
            and not re.fullmatch(r"transcribe:[a-z0-9][a-z0-9-]{0,99}", stage)
            for stage in self.cost_micros
        ):
            raise ValueError("Unrecognized model cost stage")
        return self

    def for_step(self, step):
        if step.startswith("transcribe:"):
            parts = step.split(":")
            if len(parts) != 3:
                return None
            step = "transcribe:" + parts[2]
        elif step.startswith("first_pass:"):
            step = "first_pass"  # One reservation for every region's first pass.
        return self.cost_micros.get(step)


class ExecutionPolicy(Record):
    version: str = "execution-safety-v1"
    max_steps: int = Field(default=200, ge=1, le=10000)
    max_external_calls: int = Field(default=32, ge=1, le=1000)
    max_tokens: int = Field(default=160000, ge=1)
    max_active_seconds: float = Field(default=3600, gt=0)
    external_timeout_seconds: float = Field(default=120, gt=0, le=600)
    reader_timeout_seconds: float | None = Field(
        default=None,
        gt=0,
        allow_inf_nan=False,
        strict=True,
        exclude_if=lambda value: value is None,
    )
    lease_seconds: float = Field(default=180, gt=0, le=900)
    max_attempts: int = Field(default=3, ge=1, le=10)
    approved_cost_limit_micros: int | None = Field(default=None, ge=0)
    request_cost_reservation_micros: int | None = Field(default=None, ge=0)
    # Omit absent additions so existing uniform-policy and launch ledger hashes
    # remain stable across this backward-compatible schema extension.
    stage_cost_reservations: StageCostReservations | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    # The program's allowance and the collection holding its ledger (LANE.md T2b).
    program_allowance_micros: int | None = Field(
        default=None, gt=0, exclude_if=lambda value: value is None
    )
    program_ledger_collection: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The pinned prices the run's paid calls are costed at (LANE.md T2c).
    price_list: dict | None = Field(default=None, exclude_if=lambda value: value is None)
    # The upright turn of each label (application/upright.py; the profile's
    # ProcessingPolicy.upright, copied by lane.queue). Omitted while None, so a
    # profile without it, the insect profile's every run, keeps its bytes.
    upright: dict | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def timeout_fits_lease(self):
        if (
            self.reader_timeout_seconds is not None
            and self.reader_timeout_seconds > self.external_timeout_seconds
        ):
            raise ValueError("Reader timeout cannot exceed the external timeout")
        if self.lease_seconds < self.external_timeout_seconds + 30:
            raise ValueError(
                "Lease must exceed total external timeout by at least30 seconds"
            )
        return self

    def effect_timeout_for_step(self, step):
        if step.startswith("transcribe:") and self.reader_timeout_seconds is not None:
            return self.reader_timeout_seconds
        return self.external_timeout_seconds


class BudgetUsage(Record):
    steps: int = 0
    external_calls: int = 0
    tokens: int = 0
    reserved_tokens: int = 0
    reserved_active_seconds: float = 0
    active_seconds: float = 0
    reserved_cost_micros: int = 0
    actual_cost_micros: int | None = None


class Profile(Record):
    language_handling: LanguageHandling = Field(default_factory=LanguageHandling)
    execution: ExecutionPolicy = Field(default_factory=ExecutionPolicy)
    id: str = "zoology_insects"
    version: str = "0.1.0-draft"
    schema_version: str = "insects-v1"
    policy_version: str = "insects-clearance-v1"
    mandatory_fields: tuple[str, ...] = MANDATORY
    # The readers, in order: reader A first (parse runs on its route). Two or
    # more; the published profile's validation requires two distinct ones.
    routes: tuple[str, ...] = Field(
        default=("handwriting-qwen", "handwriting-muse"), min_length=2
    )
    first_pass_route: str | None = None
    synthetic: bool = False
    institutional_policy_approved: bool = False
    semantics_confirmed: bool = False


class Run(Record):
    profile_rules: dict = Field(default_factory=dict)
    risk_policy_snapshot: dict = Field(default_factory=dict)
    reading_declarations: list[dict] = Field(default_factory=list)
    label_language_handling: dict = Field(default_factory=dict)
    authority_unresolved: dict = Field(default_factory=dict)
    authority_plan: list[dict] = Field(default_factory=list)
    authority_receipts: dict = Field(default_factory=dict)
    authority_results: dict = Field(default_factory=dict)
    authority_usage: dict = Field(default_factory=dict)
    harness_spec: dict = Field(default_factory=dict)
    phase_results: dict = Field(default_factory=dict)
    circuit: dict = Field(default_factory=dict)
    segmentation: dict = Field(default_factory=dict)
    reading_metadata: dict = Field(default_factory=dict)
    disagreements: list[dict] = Field(default_factory=list)
    review_risk: dict = Field(default_factory=dict)
    classification: dict = Field(default_factory=dict)
    classification_raw_sha256: str | None = None
    classification_selection: dict | None = None
    profile_snapshot: dict = Field(default_factory=dict)
    profile_registry_version: str | None = None
    usage: BudgetUsage = Field(default_factory=BudgetUsage)
    dependencies: dict = Field(default_factory=dict)
    id: str = Field(default_factory=uid)
    profile: Profile = Field(default_factory=Profile)
    stage: str = "ingested"
    completed_steps: list[str] = Field(default_factory=list)
    regions: list[Region] = Field(default_factory=list)
    observations: list[Observation] = Field(default_factory=list)
    first_pass_decisions: list[FirstPassDecision] = Field(default_factory=list)
    transcripts: list[Transcript] = Field(default_factory=list)
    evidence: list[Evidence] = Field(default_factory=list)
    fields: dict[str, FieldValue] = Field(
        default_factory=lambda: {k: FieldValue() for k in MANDATORY}
    )
    lookups: list[Lookup] = Field(default_factory=list)
    coverage_confirmed: bool = False
    human_approved: bool = False
    # The digest of the values a person approved (lane.approved_values_digest), set with the
    # approval. Omitted while None, so a run approved before it existed keeps its stored bytes.
    approved_values_sha256: str | None = Field(default=None, exclude_if=lambda value: value is None)
    # The fields a person decided at the decision endpoint (a field, research-candidate, authority
    # or taxonomy decision), in order: no second-opinion mark is derived on them on this run
    # (field_research/second_opinion.py). Omitted while empty, so stored runs keep their bytes.
    person_decided_fields: list[str] = Field(default_factory=list, exclude_if=lambda value: not value)
    # The fields' second opinion's one stored result (field_research/second_opinion.py, the workflow
    # step field_second_opinion): its status, each judged field's compared value, the second
    # opinion's value and text and the verdict, and the model's answer inline. The clearance rules
    # derive its marks from it at every finalize. Omitted while None, so stored runs keep their bytes.
    second_opinion: dict | None = Field(default=None, exclude_if=lambda value: value is None)
    # The upright-turn step's one stored result (application/upright_step.py): its status, its
    # attempt and what it decided for each label. Set when this run's own segment step accepts
    # its regions under a profile that turns the step on; a run a person's regions decision
    # starts never gets it, so a person's turn is never replaced. Omitted while None, so stored
    # runs keep their bytes.
    upright: dict | None = Field(default=None, exclude_if=lambda value: value is None)
    # A restore withdraws clearance while retaining existing human field locks.
    # Omit the false default so historical immutable snapshot digests stay exact.
    history_restore_human_locks: bool = Field(
        default=False, strict=True, exclude_if=lambda value: value is False
    )
    disposition: Disposition | None = None
    reasons: list[str] = Field(default_factory=list)
    # The doubts about optional fields, which do not hold the record (field_research.step
    # split_reasons; the owner's ruling of 2026-11-18, docs/execution/autonomy/PLAN.md WP K1):
    # codes of the same form as `reasons`, kept so a cleared record still says which of its
    # optional fields are open. Omitted while empty, so older snapshots keep their bytes.
    open_reasons: list[str] = Field(default_factory=list, exclude_if=lambda value: not value)
    # What a person must still review, recorded when its cause happens and cleared by their approval
    # (application/standing_holds.py; plan WP K1): every finalize derives its holds from it. None on a
    # run stored before it existed (omitted, so older snapshots keep their bytes).
    pending_review: list[str] | None = Field(default=None, exclude_if=lambda value: value is None)
    findings: list[RunFinding] = Field(default_factory=list)
    tool_calls: list[ToolCallRecord] = Field(default_factory=list)
    blocker: str | None = None
    attempts: dict[str, int] = Field(default_factory=dict)
    capability_reason: str | None = None
    retry_eligibility: str | None = None
    next_retry_at: str | None = None
    dead_letter: bool = False
    lease_until: str | None = None
    created_at: str = Field(default_factory=now)
    # When processing was requested (LANE.md T1). Omitted until then.
    queued_at: str | None = Field(default=None, exclude_if=lambda value: value is None)

    # G15's label-coverage evidence, in S5's shape (LANE.md T3). Omitted until checked.
    coverage_check: dict | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Each field's group from the bound profile (LANE.md T4). Omitted until bound.
    field_groups: dict[str, Literal["mandatory", "optional"]] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )
    # The program's position after this run's latest reservation (LANE.md T2b).
    program_allowance: dict | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # One entry per paid call, with its usage and cost (LANE.md T2c).
    paid_calls: list[dict] = Field(default_factory=list, exclude_if=lambda value: not value)
    # Omitted from the stored record when "old".
    first_pass_path: Literal["old", "units"] = Field(
        default="old", exclude_if=lambda value: value == "old"
    )
    # Each label's reading units (FIRST_PASS_UNITS_AND_SPECIMEN_ONTOLOGY.md section 3), one entry
    # per label. Omitted while empty, so a run without units keeps its stored bytes.
    reading_units: list[ReadingUnits] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )

    @field_validator("reading_units")
    @classmethod
    def one_entry_per_label(cls, value):
        if len({entry.label for entry in value}) != len(value):
            raise ValueError("A run holds one entry of reading units per label")
        return value


class AuditEvent(Record):
    id: str = Field(default_factory=uid)
    actor: str
    action: str
    reason: str
    before: dict = Field(default_factory=dict)
    after: dict = Field(default_factory=dict)
    created_at: str = Field(default_factory=now)
    # Set only by a verified repository save; legacy immutable events stay unset.
    base_revision: int | None = Field(default=None, ge=1, exclude_if=lambda value: value is None)
    resulting_revision: int | None = Field(default=None, ge=2, exclude_if=lambda value: value is None)


class Specimen(Record):
    active_graph: dict | None = None
    audit_offset: int = Field(default=0, ge=0)
    history_through_revision: int | None = None
    id: str = Field(default_factory=uid)
    scope: Scope
    asset: Asset
    version: int = 1
    batch_id: str | None = None
    run: Run
    previous_runs: list[Run] = Field(default_factory=list)
    audit: list[AuditEvent] = Field(default_factory=list)
    created_at: str = Field(default_factory=now)


class WorkItem(Record):
    specimen_id: str
    revision: int
    state: str
    work_available_at: str
    created_at: str


class WorkPage(Record):
    items: list[WorkItem]
    next_cursor: str | None
