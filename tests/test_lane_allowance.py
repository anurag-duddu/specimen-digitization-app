"""The program's model allowance (docs/execution/golive/LANE.md, T2b; G9, G30)."""

import copy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from specimen_digitization.application.api import (
    SYNTHETIC_COLLECTION,
    SYNTHETIC_ORG,
    SYNTHETIC_TEXT,
    create_app,
)
from specimen_digitization.application.collection_profiles import (
    CollectionProfileRegistry,
    published_registry,
)
from specimen_digitization.application.domain import (
    LookupStatus,
    Principal,
    Profile,
    Run,
    Scope,
)
from specimen_digitization.application.lane import LaneConflict, queue
from specimen_digitization.application.lane_allowance import (
    LEDGER_KIND,
    ProgramLedger,
    reserve_step,
)
from specimen_digitization.application.profile_runtime import published_risk_registry
from specimen_digitization.application.reliability import AdapterFailure
from specimen_digitization.application.storage import Conflict, LocalBlobs, digest

from test_lane_drain import NonSensitiveMember
from test_lane_profile import USER, ProductionLikeAdapters
from test_lane_trigger import RecordingDispatcher, action, intake, specimen_with

PUBLISHED = (
    Path(__file__).resolve().parents[1]
    / "src/specimen_digitization/application/profiles/published.json"
)
SCOPE = Scope(organization_id=SYNTHETIC_ORG, collection_id=SYNTHETIC_COLLECTION)
OTHER_COLLECTION = "00000000-0000-4000-8000-0000000000c9"
MOMENT = datetime(2026, 9, 23, 12, 0, tzinfo=timezone.utc)
# The pilot profile's program allowance (G30), as the published profile loads it.
ALLOWANCE = published_registry().resolve("insects").profile.processing.program_allowance.allowance_micros


def lab(tmp_path, adapters=ProductionLikeAdapters, repository=None):
    blobs = LocalBlobs(tmp_path / "blobs")
    repository = repository or NonSensitiveMember(tmp_path / "state.sqlite3")
    app = create_app(
        mode="emulator",
        repository=repository,
        blobs=blobs,
        adapters=adapters(blobs, SYNTHETIC_TEXT),
        identity_verifier=lambda token, check: USER,
        memberships=lambda user: [
            {
                "organization_id": SYNTHETIC_ORG,
                "collection_id": SYNTHETIC_COLLECTION,
                "role": "reviewer",
                "can_view_sensitive": True,
            }
        ],
        profile_registry=published_registry({SYNTHETIC_COLLECTION: "insects"}),
        risk_registry=published_risk_registry(),
        worker_dispatcher=RecordingDispatcher(),
    )
    return app, repository


def principal():
    return Principal(user_id=USER, scope=SCOPE, role="reviewer")


def uploaded(app):
    return intake(TestClient(app, raise_server_exceptions=False))["specimen_id"]


def seed(repository, reserved_total_micros):
    """Initialize only this test's explicitly synthetic, temporary SQLite ledger."""
    ledger = ProgramLedger(repository, SCOPE)
    repository.put_document(
        SCOPE,
        LEDGER_KIND,
        ledger.ident,
        {"sensitive": False, "reserved_total_micros": reserved_total_micros},
        0,
    )


def test_the_pilot_carries_the_program_allowance():
    allowance = published_registry().resolve("insects").profile.processing.program_allowance
    # The G30 allowance, USD 105 since 2026-12-19 (the owner's "Yes to all three" to the
    # coordinator's three proposals, the third "raise the allowance by about USD 25"; the
    # figure, USD 80 + 25, is the coordinator's reading, as the coordinator recorded and
    # relayed the exchange; USD 80 from 2026-12-05, "Yes, USD 80"; USD 50 from 2026-12-04,
    # "Yes, USD 50"; USD 40 from 2026-11-20, "Yes, USD 40").
    assert (allowance.allowance_micros, allowance.ledger_collection) == (
        105_000_000,
        "insects",
    )


def published_with(change):
    data = json.loads(PUBLISHED.read_text())
    change(data)
    return data


def test_every_profile_carries_the_same_program_allowance():
    def second_profile(data):
        pilot = next(p for p in data["profiles"] if p["id"] == "zoology_insects_slides")
        other = copy.deepcopy(pilot)
        other["id"] = "zoology_mammals_lane_test"
        other["collection_id"] = "mammals"
        other["processing"]["program_allowance"]["allowance_micros"] = 9_000_000
        data["profiles"].append(other)
        data["mappings"].append(
            {
                "collection_id": "mammals",
                "profile_id": other["id"],
                "profile_version": other["version"],
            }
        )

    with pytest.raises(ValueError, match="program allowance"):
        CollectionProfileRegistry.model_validate(published_with(second_profile))


def test_the_ledger_collection_is_a_published_node():
    def unknown_ledger(data):
        pilot = next(p for p in data["profiles"] if p["id"] == "zoology_insects_slides")
        pilot["processing"]["program_allowance"]["ledger_collection"] = "no-such-node"

    with pytest.raises(ValueError, match="ledger"):
        CollectionProfileRegistry.model_validate(published_with(unknown_ledger))


def test_a_request_copies_the_allowance_and_the_ledger_collection():
    specimen = specimen_with(Run(profile=Profile(synthetic=False)))
    queue(specimen, published_registry({SYNTHETIC_COLLECTION: "insects"}), USER)
    execution = specimen.run.profile.execution
    assert execution.program_allowance_micros == ALLOWANCE
    assert execution.program_ledger_collection == SYNTHETIC_COLLECTION


def test_reprocessing_preserves_the_retained_profile_and_unknown_costs(tmp_path):
    app, repository = lab(tmp_path)
    profiles = published_registry({SYNTHETIC_COLLECTION: "insects"})
    specimen = specimen_with(Run(profile=Profile(synthetic=False)))
    queue(specimen, profiles, USER)
    specimen.run.profile.execution.approved_cost_limit_micros = 500_000
    specimen.run.profile.execution.price_list["models"].pop("harness-deepseek")
    specimen.run.stage = "finalized"
    specimen.run.usage.reserved_cost_micros = 20_000
    specimen.run.paid_calls = [
        {
            "step": "first_pass",
            "attempt": 1,
            "outcome": "unknown",
            "reserved_micros": 20_000,
            "cost_micros": None,
        }
    ]
    original = repository.create(principal(), specimen, "legacy-run", "legacy-run")
    before = original.run.model_dump(mode="json")

    response = action(
        TestClient(app, raise_server_exceptions=False),
        original.id,
        "reprocess",
        "reprocess-with-new-policy",
    )
    assert response.status_code == 200, response.text
    saved = repository.get(SCOPE, original.id)
    assert saved.run.id != original.run.id
    assert saved.previous_runs[-1].model_dump(mode="json") == before
    assert repository.version(SCOPE, original.id, original.version).run.model_dump(
        mode="json"
    ) == before
    execution = saved.run.profile.execution
    policy = profiles.resolve(SYNTHETIC_COLLECTION).profile.processing
    assert execution.approved_cost_limit_micros == policy.run_cost_limit_micros == 1_000_000
    assert execution.program_allowance_micros == ALLOWANCE
    assert execution.program_ledger_collection == SYNTHETIC_COLLECTION
    assert execution.stage_cost_reservations == policy.stage_cost_micros
    assert execution.price_list == policy.price_list.model_dump(mode="json")
    assert "harness-deepseek" not in before["profile"]["execution"]["price_list"]["models"]
    assert saved.previous_runs[-1].usage.actual_cost_micros is None
    assert repository.documents(SCOPE, LEDGER_KIND) == []


def test_a_new_run_of_an_existing_specimen_binds_the_published_profile(tmp_path):
    """Plan WP K1 (Codex round 1 on #455): Retry and Resume keep the run's clearance profile and
    snapshot (lane.queue renews only the execution limits), so a record bound before 2026-11-18
    keeps its nineteen mandatory fields through them. Reprocess (the app's "Start new run") starts a
    run with no profile snapshot, whose classify step binds the published profile: only the
    catalogue number mandatory."""
    from specimen_digitization.application.collection_runtime import classify_and_select

    app, repository = lab(tmp_path)
    profiles = published_registry({SYNTHETIC_COLLECTION: "insects"})
    specimen = specimen_with(Run(profile=Profile(synthetic=False)))
    queue(specimen, profiles, USER)
    old = profiles.resolve(SYNTHETIC_COLLECTION).profile
    every = tuple(key for key in (*old.mandatory_fields, *old.optional_fields) if key != "identified_by_irn")
    # The run as one bound before 2026-11-18 holds it: every field a label writes mandatory.
    specimen.run.profile.mandatory_fields = every
    specimen.run.profile_snapshot = old.model_copy(update={"mandatory_fields": every,
        "optional_fields": ("identified_by_irn",)}).model_dump(mode="json")
    specimen.run.stage = "finalized"
    original = repository.create(principal(), specimen, "bound-before", "bound-before")

    response = action(TestClient(app, raise_server_exceptions=False), original.id, "reprocess", "start-new-run")
    assert response.status_code == 200, response.text
    saved = repository.get(SCOPE, original.id)
    assert saved.run.id != original.run.id and "classify" not in saved.run.completed_steps
    assert saved.previous_runs[-1].profile_snapshot["mandatory_fields"] == list(every)
    # The new run's classify step (collection_runtime.classify_and_select) binds the published profile.
    assert classify_and_select(saved, profiles, None, LocalBlobs(tmp_path / "classify"),
        published_risk_registry()) is None
    assert saved.run.profile.mandatory_fields == ("fmnh_ins_number",)
    assert saved.run.profile_snapshot["mandatory_fields"] == ["fmnh_ins_number"]
    assert saved.run.field_groups["fmnh_ins_number"] == "mandatory"
    assert {group for key, group in saved.run.field_groups.items() if key != "fmnh_ins_number"} == {"optional"}


def test_a_ledger_collection_bound_twice_refuses_the_request():
    specimen = specimen_with(Run(profile=Profile(synthetic=False)))
    bindings = {SYNTHETIC_COLLECTION: "insects", OTHER_COLLECTION: "insects"}
    with pytest.raises(LaneConflict) as caught:
        queue(specimen, published_registry(bindings), USER)
    assert caught.value.code == "program_allowance_unavailable"


def test_each_paid_step_reserves_on_the_program_ledger(tmp_path):
    app, repository = lab(tmp_path)
    seed(repository, 0)
    specimen = app.state.workflow.drain(principal(), uploaded(app))
    run = specimen.run
    assert "parse" in run.completed_steps, run.blocker
    # Every paid step reserved on the ledger, then settled to what its calls
    # cost once it completed (T2c).
    assert run.usage.reserved_cost_micros > 0
    stored = ProgramLedger(repository, SCOPE).read()
    assert stored["reserved_total_micros"] == run.usage.reserved_cost_micros
    assert run.usage.actual_cost_micros is None
    assert stored["sensitive"] is False
    position = run.program_allowance
    assert position["allowance_micros"] == ALLOWANCE
    assert position["reserved_total_micros"] == run.usage.reserved_cost_micros
    assert position["remaining_micros"] == ALLOWANCE - run.usage.reserved_cost_micros
    assert position["ledger_revision"] == stored["revision"]


class CountingAdapters(ProductionLikeAdapters):
    def __init__(self, *args):
        super().__init__(*args)
        self.segments = 0

    def segment(self, specimen):
        self.segments += 1
        return super().segment(specimen)


def test_retry_after_allowance_increase_keeps_completed_paid_work(tmp_path):
    from specimen_digitization.application.first_pass import synthetic_units

    class ThreeLabels(CountingAdapters):
        def __init__(self, *args):
            super().__init__(*args)
            self.alternate = SYNTHETIC_TEXT + "\ncounty: different"
            self.readings = self.comparisons = 0

        def segment(self, specimen):
            region = super().segment(specimen)[0]
            return [
                region.model_copy(update={"id": f"label-{n}", "order": n})
                for n in range(3)
            ]

        def transcribe(self, specimen, region, route):
            self.readings += 1
            return super().transcribe(specimen, region, route)

        def first_pass_units(self, specimen, region, readings):
            self.comparisons += 1
            decision, units = synthetic_units(self.blobs, region, readings)
            return decision.model_copy(update={"call": decision.call.model_copy(update={
                "route_id": specimen.run.profile.first_pass_route,
                "input_tokens": 1_000, "output_tokens": 40,
            })}), units

    app, repository = lab(tmp_path, adapters=ThreeLabels)
    seed(repository, 0)
    specimen_id = uploaded(app)
    workflow = app.state.workflow
    specimen = repository.get(SCOPE, specimen_id)
    specimen.run.profile.execution.program_allowance_micros = 28_000_000
    repository.save(
        principal(), specimen, specimen.version, "old-policy", digest("old-policy")
    )
    for _ in range(12):
        specimen = workflow.step(principal(), specimen_id)
        if workflow.next_step(specimen.run).startswith("first_pass:"):
            break
    assert len(specimen.run.observations) == 6
    assert workflow.adapters.segments == 1 and workflow.adapters.readings == 6
    next_step = workflow.next_step(specimen.run)
    assert next_step.startswith("first_pass:")

    # Other runs have consumed the rest of the old ceiling. This offline ledger
    # retains their cumulative usage and this run's settled segment/readers.
    ledger = ProgramLedger(repository, SCOPE)
    current = ledger.read()
    repository.put_document(
        SCOPE, LEDGER_KIND, ledger.ident,
        {**current, "reserved_total_micros": 28_000_000 - 1}, current["revision"],
    )
    blocked = workflow.step(principal(), specimen_id)
    assert (blocked.run.stage, blocked.run.blocker) == (
        "processing_blocked", "program_allowance_exhausted",
    )
    assert workflow.adapters.comparisons == 0
    before = blocked.run.model_dump(mode="json")
    cumulative = ledger.read()

    response = action(
        TestClient(app, raise_server_exceptions=False), specimen_id,
        "retry", "owner-approved-allowance-increase",
    )
    assert response.status_code == 200, response.text
    resumed = repository.get(SCOPE, specimen_id).run
    assert resumed.profile.execution.program_allowance_micros == ALLOWANCE
    assert (resumed.id, resumed.stage, resumed.blocker) == (blocked.run.id, "pending", None)
    assert workflow.next_step(resumed) == next_step
    for key in ("completed_steps", "attempts", "paid_calls", "usage", "regions", "observations"):
        assert resumed.model_dump(mode="json")[key] == before[key]
    assert ledger.read() == cumulative

    progressed = workflow.step(principal(), specimen_id).run
    assert progressed.blocker is None and next_step in progressed.completed_steps
    assert progressed.id == resumed.id
    assert (
        workflow.adapters.segments, workflow.adapters.readings, workflow.adapters.comparisons
    ) == (1, 6, 1)
    assert progressed.paid_calls[:len(blocked.run.paid_calls)] == blocked.run.paid_calls
    assert ledger.read()["reserved_total_micros"] == (
        cumulative["reserved_total_micros"] + progressed.paid_calls[-1]["cost_micros"]
    )


def test_a_step_that_would_cross_the_allowance_is_not_called(tmp_path):
    app, repository = lab(tmp_path, adapters=CountingAdapters)
    seed(repository, ALLOWANCE - 10_000)
    specimen = app.state.workflow.drain(principal(), uploaded(app))
    run = specimen.run
    assert (run.stage, run.blocker) == ("processing_blocked", "program_allowance_exhausted")
    assert app.state.workflow.adapters.segments == 0
    position = run.program_allowance
    assert position["remaining_micros"] == 10_000
    assert position["requested_micros"] == 182_321
    assert ProgramLedger(repository, SCOPE).read()["reserved_total_micros"] == ALLOWANCE - 10_000


class BusyOnceAdapters(ProductionLikeAdapters):
    def __init__(self, *args):
        super().__init__(*args)
        self.busy = 1

    def segment(self, specimen):
        if self.busy:
            self.busy -= 1
            raise AdapterFailure("sam3_busy", LookupStatus.RATE_LIMITED)
        return super().segment(specimen)


def test_a_retry_reserves_again(tmp_path):
    app, repository = lab(tmp_path, adapters=BusyOnceAdapters)
    seed(repository, 0)
    workflow = app.state.workflow
    specimen = workflow.drain(principal(), uploaded(app))
    assert specimen.run.stage == "retry_scheduled"
    first = ProgramLedger(repository, SCOPE).read()["reserved_total_micros"]
    workflow.clock = lambda: datetime.now(timezone.utc) + timedelta(hours=1)
    specimen = workflow.drain(principal(), specimen.id)
    assert specimen.run.attempts["segment"] == 2
    total = ProgramLedger(repository, SCOPE).read()["reserved_total_micros"]
    # The failed attempt stays reserved; the retry reserved again and, like the
    # rest of the run, settled to its cost once it completed (T2c).
    assert first == 182_321
    completed = sum(
        c["cost_micros"] for c in specimen.run.paid_calls if c["outcome"] == "completed"
    )
    assert total == first + completed


def test_without_an_allowance_the_ledger_is_not_consulted(tmp_path):
    repository = NonSensitiveMember(tmp_path / "state.sqlite3")
    specimen = specimen_with(Run(profile=Profile(synthetic=False)))
    assert reserve_step(repository, principal(), specimen, "segment", 15_000) is None
    assert specimen.run.program_allowance is None
    assert repository.documents(SCOPE, LEDGER_KIND) == []


class ContendedLedger(NonSensitiveMember):
    """Another collection's reservation lands between this one's read and write."""

    def __init__(self, *args):
        super().__init__(*args)
        self.contended = 1

    def put_document(self, scope, kind, ident, payload, expected):
        if kind == LEDGER_KIND and self.contended:
            self.contended -= 1
            super().put_document(
                scope,
                kind,
                ident,
                {"sensitive": False, "reserved_total_micros": 1_000},
                expected,
            )
            raise Conflict("Stale document revision")
        return super().put_document(scope, kind, ident, payload, expected)


def test_a_concurrent_reservation_is_retried_on_a_fresh_read(tmp_path):
    # Seed through the ordinary SQLite writer so contention first occurs on
    # the reservation, not on fixture initialization.
    seed(NonSensitiveMember(tmp_path / "state.sqlite3"), 0)
    repository = ContendedLedger(tmp_path / "state.sqlite3")
    ledger = ProgramLedger(repository, SCOPE, clock=lambda: MOMENT)
    reservation = ledger.reserve(
        5_000_000, 15_000, specimen_id="s", run_id="r", step="segment", attempt=1
    )
    assert reservation.issue is None
    assert reservation.position["reserved_total_micros"] == 16_000
    assert ledger.read()["reserved_total_micros"] == 16_000
    assert ledger.read()["last"] == {
        "specimen_id": "s",
        "run_id": "r",
        "step": "segment",
        "attempt": 1,
        "micros": 15_000,
        "allowance_micros": 5_000_000,
        "at": MOMENT.isoformat(),
    }


class ForeignLedger(NonSensitiveMember):
    """A ledger another actor created cannot be read (S5's createdBy check)."""

    def document(self, scope, kind, ident):
        if kind == LEDGER_KIND:
            raise Conflict("SQL Connect transaction rejected")
        return super().document(scope, kind, ident)


def test_an_unreadable_ledger_blocks_rather_than_spends(tmp_path):
    ledger = ProgramLedger(ForeignLedger(tmp_path / "state.sqlite3"), SCOPE)
    reservation = ledger.reserve(
        5_000_000, 15_000, specimen_id="s", run_id="r", step="segment", attempt=1
    )
    assert reservation.issue == "program_allowance_ledger_unavailable"
    assert reservation.position is None


def test_a_ledger_that_stays_busy_blocks_the_run(tmp_path):
    class AlwaysContended(ContendedLedger):
        def put_document(self, scope, kind, ident, payload, expected):
            self.contended = 1
            return super().put_document(scope, kind, ident, payload, expected)

    # Exercise the repeated CAS conflicts rather than a missing-ledger refusal.
    seed(NonSensitiveMember(tmp_path / "state.sqlite3"), 0)
    ledger = ProgramLedger(AlwaysContended(tmp_path / "state.sqlite3"), SCOPE)
    reservation = ledger.reserve(
        5_000_000, 15_000, specimen_id="s", run_id="r", step="segment", attempt=1
    )
    assert reservation.issue == "program_allowance_ledger_unavailable"
    assert ledger.read()["reserved_total_micros"] == 1_000


def test_the_ledger_reads_numbers_sql_connect_returns_as_doubles(tmp_path):
    repository = NonSensitiveMember(tmp_path / "state.sqlite3")
    seed(repository, 15_000)
    document = repository.document

    def transported(scope, kind, ident):
        # SQL Connect's Struct transport may return every JSON number as a double.
        stored = document(scope, kind, ident)
        return {k: float(v) if type(v) is int else v for k, v in stored.items()}

    repository.document = transported
    ledger = ProgramLedger(repository, SCOPE, clock=lambda: MOMENT)
    reservation = ledger.reserve(
        5_000_000, 20_000, specimen_id="s", run_id="r", step="parse", attempt=1
    )
    assert reservation.issue is None
    assert reservation.position["reserved_total_micros"] == 35_000
    assert type(ledger.read()["reserved_total_micros"]) is int
