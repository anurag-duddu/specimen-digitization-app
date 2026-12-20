"""Field research waits behind its model provider's circuit, as a reading does.

Production, 2026-12-07: the Hugging Face router answered every model call with
HTTP 402 for about 18 hours. A reading, a first pass and the organiser's
extraction ask their provider's circuit first (`Workflow._step`): after three
transient failures it opens, and a step it refuses waits with no attempt
counted and nothing reserved on the run (`reserve_step` comes after; under the
six-specialist harness `reserve_retained_cost` comes before, and field research
is not mounted there). Field research did not ask it, so each record that
reached field research used its three attempts in about half a minute and
stopped as `retry_budget_exhausted:field_research_model_error` (32 records).

Now field research asks the circuit of its harness route's provider
(`circuit_runtime.circuit_for`) and records only that provider's outcomes
(`workflow.field_research_circuit_outcome`).

The production-like rig of test_field_research_e2e.py. Each run's `routes` and
`adapter_version` pins are the ones production's own pin builder gives it
(`ProductionAdapters.pin_dependencies`: the readers' routes and the first
pass's), because the circuit's key hashes the whole `routes` pin.

The outage test steps the records with a small loop of its own, in place of the
drain (`lane_worker.DrainWorker`): the drain's stall and hand-over handling is
not exercised here.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from specimen_digitization.application.circuit_runtime import circuit_for
from specimen_digitization.application.domain import Disposition, ExecutionPolicy
from specimen_digitization.application.production import ProductionAdapters
from specimen_digitization.application.storage import digest
from specimen_digitization.application.workflow import (
    FIELD_RESEARCH,
    FIELD_RESEARCH_MODEL_ERROR,
    field_research_circuit_outcome,
)
from specimen_digitization.field_research.step import RETRYABLE
from specimen_digitization.model_gateway import HUGGINGFACE_ROUTES

from test_field_research_e2e import mount, no_network, rig, scripted, supervised  # noqa: F401
from production_e2e_support import published_profile, specimen_before_adjudication  # noqa: E402
from test_step import failing

EXHAUSTED = "retry_budget_exhausted:" + FIELD_RESEARCH_MODEL_ERROR
STOPPED = {"finalized", "processing_blocked", "retry_scheduled"}


class Clock:
    def __init__(self):
        # A whole second: the circuit keeps its times in milliseconds.
        self.now = datetime.now(timezone.utc).replace(microsecond=0)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def lab(rig):  # noqa: F811
    """The rig with a clock the test moves, no jitter in a retry's wait, and the
    record's routes pinned by production's pin builder (pin_routes)."""
    rig.clock = Clock()
    rig.ordinary.clock = rig.clock
    rig.ordinary.random_value = lambda: 0.0
    pin_routes(rig, rig.specimen_id)
    return rig


def pin_routes(rig, ident):
    """The two pins a circuit key reads, from production's own builder: every
    reader route and the first-pass route, each with its model and provider."""
    specimen = rig.repository.get(rig.principal.scope, ident)
    run = specimen.run
    pins = ProductionAdapters.pin_dependencies(SimpleNamespace(classifier=None), run)
    assert set(pins["routes"]) == {*run.profile.routes, run.profile.first_pass_route}
    run.dependencies["adapter_version"] = pins["adapter_version"]
    run.dependencies["routes"] = pins["routes"]
    rig.repository.save(rig.principal, specimen, specimen.version, "pin-routes", digest({"pinned": ident}))


def another(rig):
    """One more record of the collection, as make_rig makes the rig's own."""
    specimen = specimen_before_adjudication(rig.blobs)
    processing = published_profile().processing
    specimen.run.profile.execution = ExecutionPolicy(approved_cost_limit_micros=processing.run_cost_limit_micros,
        price_list=processing.price_list.model_dump(mode="json"))
    specimen.run.coverage_confirmed = True
    created = rig.repository.create(rig.principal, specimen, "e2e-intake-" + specimen.id, digest(specimen.id))
    pin_routes(rig, created.id)
    return created.id


def to_field_research(rig, workflow, ident=None):
    """Adjudicate and parse: the record's next step is field research."""
    ident = ident or rig.specimen_id
    with supervised():
        workflow.step(rig.principal, ident)
        parsed = workflow.step(rig.principal, ident)
    assert workflow.next_step(parsed.run) == "plan" and parsed.run.blocker is None
    return parsed


def step(rig, workflow, ident=None):
    with supervised():
        return workflow.step(rig.principal, ident or rig.specimen_id)


def stored(rig, ident=None):
    return rig.repository.get(rig.principal.scope, ident or rig.specimen_id)


def reader_step(run):
    """The record's first reading, on the published profile's first reader route."""
    return f"transcribe:{run.regions[0].id}:{run.profile.routes[0]}"


def reader_circuit(rig, workflow, run):
    return circuit_for(workflow, rig.principal, run, reader_step(run))


def circuit_state(rig, key):
    row = rig.fake.documents.get(("worker_cursor", key.storage_key))
    return None if row is None else row["payload"]["circuit_state"]


def fail_as_a_reader(rig, workflow, run, times=3):
    """`times` provider errors of the record's first reader, recorded on its
    circuit as `Workflow._step` records a reading's: three open it."""
    circuit, key = reader_circuit(rig, workflow, run)
    for _ in range(times):
        admission = circuit.admit(key, run.profile.execution.lease_seconds)
        assert admission.status == "permitted", admission
        assert circuit.record_failure(admission.token, "provider_error").status == "recorded"
    return key


def model_outage():
    """Every model request of field research fails as the provider's error."""
    resolver = scripted()
    for key in ("taxon", "country", "province_state", "county", "city"):
        resolver.scripts[key] = failing("model_error")
    return resolver


def spent(run):
    """What an attempt reserves, counts and pays for."""
    return {
        "attempts": run.attempts.get(FIELD_RESEARCH, 0),
        "steps": run.usage.steps,
        "external_calls": run.usage.external_calls,
        "reserved_tokens": run.usage.reserved_tokens,
        "reserved_cost_micros": run.usage.reserved_cost_micros,
        "reserved_active_seconds": run.usage.reserved_active_seconds,
        "paid_calls": list(run.paid_calls),
    }


# ---- the key ---------------------------------------------------------------


def test_field_research_asks_the_circuit_of_its_harness_routes_provider(lab):
    workflow, _, _ = mount(lab, scripted())
    run = to_field_research(lab, workflow).run

    _, key = circuit_for(workflow, lab.principal, run, FIELD_RESEARCH)
    _, reader_key = reader_circuit(lab, workflow, run)
    _, parse_key = circuit_for(workflow, lab.principal, run, "parse")

    harness = HUGGINGFACE_ROUTES[run.profile_snapshot["harness_route"]]
    assert (harness.route_id, key.provider) == ("harness-deepseek", "deepinfra")
    # The readers and the organiser's extraction are at the same provider: one circuit.
    assert {run.dependencies["routes"][route]["provider"] for route in run.profile.routes} == {"deepinfra"}
    assert key == reader_key == parse_key
    assert key.storage_key == reader_key.storage_key
    # The first pass is at another provider: another circuit.
    _, first_pass_key = circuit_for(workflow, lab.principal, run, f"first_pass:{run.regions[0].id}")
    assert run.dependencies["routes"][run.profile.first_pass_route]["provider"] == "baseten"
    assert first_pass_key.provider == "baseten" and first_pass_key.storage_key != key.storage_key
    # The key is the collection's: another collection's field research has its own.
    other = lab.principal.model_copy(update={"scope": lab.principal.scope.model_copy(
        update={"collection_id": "00000000-0000-4000-8000-00000000c0de"})})
    assert circuit_for(workflow, other, run, FIELD_RESEARCH)[1].storage_key != key.storage_key


def test_the_recorded_model_error_code_is_the_steps_own():
    assert RETRYABLE["model_error"][0] == FIELD_RESEARCH_MODEL_ERROR


# ---- (a) an open circuit refuses field research, and nothing is spent -------


def test_field_research_behind_an_open_circuit_waits_with_no_attempt_and_nothing_reserved(lab):
    resolver = scripted()
    workflow, _, state = mount(lab, resolver)
    parsed = to_field_research(lab, workflow)
    key = fail_as_a_reader(lab, workflow, parsed.run)
    opened = circuit_state(lab, key)
    assert opened["state"] == "OPEN"
    cost_rows = dict(lab.fake.cost_entries)

    held = step(lab, workflow)

    run = held.run
    assert (run.stage, run.blocker, run.disposition) == ("retry_scheduled", "provider_circuit:circuit_cooldown", None)
    # It waits until the circuit's own time: the end of its cooldown, 30 s after it opened.
    assert datetime.fromisoformat(run.next_retry_at) == datetime.fromtimestamp(
        opened["open_until_ms"] / 1000, timezone.utc)
    assert datetime.fromisoformat(run.next_retry_at) - lab.clock.now == timedelta(seconds=30)
    assert run.circuit["storage_key"] == key.storage_key and run.circuit["provider"] == "deepinfra"
    # No attempt, no reservation, no paid call, no expert and no meter: the step never started.
    assert spent(run) == spent(parsed.run)
    assert FIELD_RESEARCH not in run.attempts and run.lease_until is None
    assert resolver.calls == [] and state.meters == []
    assert lab.fake.cost_entries == cost_rows
    assert held.version == parsed.version + 1  # The refusal's one save.
    # The refusal changed nothing in the circuit.
    assert circuit_state(lab, key) == opened

    # Asked again before the circuit's time, the run is returned as it is.
    lab.clock.advance(29)
    assert step(lab, workflow).version == held.version
    assert resolver.calls == []


# ---- (b) three model failures of field research open the circuit ------------


def test_three_model_errors_of_field_research_open_the_circuit_for_the_readers_too(lab):
    workflow, _, _ = mount(lab, model_outage())
    records = [lab.specimen_id, another(lab), another(lab), another(lab)]
    for ident in records:
        to_field_research(lab, workflow, ident)
    key = None
    for count, ident in enumerate(records[:3], start=1):
        failed = step(lab, workflow, ident).run
        assert (failed.stage, failed.blocker) == ("retry_scheduled", FIELD_RESEARCH_MODEL_ERROR)
        assert failed.attempts[FIELD_RESEARCH] == 1
        _, key = circuit_for(workflow, lab.principal, failed, FIELD_RESEARCH)
        state = circuit_state(lab, key)
        assert state["transient_failures"] == count and state["last_failure_class"] == "provider_error"
        assert state["pending"] == []  # Each attempt's permit was returned.

    state = circuit_state(lab, key)
    assert (state["state"], state["last_reason"]) == ("OPEN", "transient_threshold")
    # The fourth record's field research is refused unsent.
    fourth = step(lab, workflow, records[3]).run
    assert (fourth.stage, fourth.blocker) == ("retry_scheduled", "provider_circuit:circuit_cooldown")
    assert FIELD_RESEARCH not in fourth.attempts
    # And so is a reading of the same collection at that provider: the circuit is shared.
    circuit, reader_key = reader_circuit(lab, workflow, fourth)
    assert reader_key.storage_key == key.storage_key
    refused = circuit.admit(reader_key, 180)
    assert (refused.status, refused.reason) == ("open", "circuit_cooldown")


def test_one_records_last_model_error_counts_too(lab):
    """A record alone in an outage still uses its three attempts: its third
    failure is the one that opens the circuit."""
    workflow, _, _ = mount(lab, model_outage())
    to_field_research(lab, workflow)
    for attempt in (1, 2, 3):
        failed = step(lab, workflow).run
        assert failed.attempts[FIELD_RESEARCH] == attempt
        if attempt < 3:
            lab.clock.now = datetime.fromisoformat(failed.next_retry_at)
    assert (failed.stage, failed.blocker) == ("processing_blocked", EXHAUSTED)
    _, key = circuit_for(workflow, lab.principal, failed, FIELD_RESEARCH)
    state = circuit_state(lab, key)
    assert (state["state"], state["transient_failures"]) == ("OPEN", 3)


# ---- (c) what is not the model provider's failure does not count ------------


@pytest.mark.parametrize("failure, blocker", [
    ("source_unavailable", "lookup_operational_failure"),
    ("timeout", "field_research_timeout"),
])
def test_a_lookup_outage_or_a_timeout_of_field_research_never_opens_the_circuit(lab, failure, blocker):
    resolver = scripted()
    resolver.scripts["taxon"] = failing(failure)
    workflow, _, _ = mount(lab, resolver)
    records = [lab.specimen_id, another(lab), another(lab)]
    for ident in records:
        to_field_research(lab, workflow, ident)
    # Two reader failures are already counted: one more transient failure would open it.
    key = fail_as_a_reader(lab, workflow, stored(lab).run, times=2)
    assert circuit_state(lab, key)["transient_failures"] == 2

    # Six such failures of field research: every record's first and second attempt.
    for attempt in (1, 2):
        for ident in records:
            failed = step(lab, workflow, ident).run
            assert (failed.stage, failed.blocker) == ("retry_scheduled", blocker)
            assert failed.attempts[FIELD_RESEARCH] == attempt
            state = circuit_state(lab, key)
            # Not counted, and the readers' count is neither raised nor cleared.
            assert (state["state"], state["transient_failures"]) == ("CLOSED", 2)
            assert state["last_reason"] == "nontransient_not_counted"
            assert state["pending"] == [] and state["open_count"] == 0
        lab.clock.advance(60)

    # A reading of the collection is still admitted.
    circuit, reader_key = reader_circuit(lab, workflow, stored(lab).run)
    admitted = circuit.admit(reader_key, 180)
    assert (admitted.status, admitted.reason) == ("permitted", "closed_admitted")


def test_a_last_attempt_that_completes_around_a_lookup_outage_is_a_success_on_the_circuit(lab):
    """The disclosed other side of "completed research is a success": on its
    last attempt a field whose source stayed unreachable is left for a person
    (the taxon is optional, so it is that field's doubt and the record clears)
    and research completes, which clears the readers' count."""
    resolver = scripted()
    resolver.scripts["taxon"] = failing("source_unavailable")
    workflow, _, _ = mount(lab, resolver)
    parsed = to_field_research(lab, workflow)
    key = fail_as_a_reader(lab, workflow, parsed.run, times=2)
    for attempt in (1, 2):
        failed = step(lab, workflow).run
        assert (failed.stage, failed.blocker) == ("retry_scheduled", "lookup_operational_failure")
        assert circuit_state(lab, key)["transient_failures"] == 2
        lab.clock.now = datetime.fromisoformat(failed.next_retry_at)

    done = step(lab, workflow).run

    assert (done.stage, done.blocker) == ("finalized", None)
    assert done.attempts[FIELD_RESEARCH] == 3 and FIELD_RESEARCH in done.completed_steps
    assert done.fields["taxon"].state == "unresolved" and "research_incomplete:taxon" in done.open_reasons
    state = circuit_state(lab, key)
    assert (state["state"], state["transient_failures"], state["last_reason"]) == ("CLOSED", 0, "success")


def test_a_field_research_step_past_its_deadline_is_not_the_providers_timeout(lab):
    """A step that overran its effect timeout has an unknown outcome. Before, it
    would have been one more timeout on the circuit."""
    workflow, _, _ = mount(lab, scripted())
    parsed = to_field_research(lab, workflow)
    key = fail_as_a_reader(lab, workflow, parsed.run, times=2)
    seconds = iter(range(0, 10_000_000, 1_000))  # Every reading of the clock is 1,000 s later.
    lab.ordinary.monotonic = lambda: next(seconds)

    overran = step(lab, workflow).run

    assert (overran.stage, overran.blocker) == ("processing_blocked", "external_outcome_unknown")
    assert overran.reasons == ["external_stage_deadline_exceeded"]
    state = circuit_state(lab, key)
    assert (state["state"], state["transient_failures"], state["pending"]) == ("CLOSED", 2, [])
    assert state["last_reason"] == "nontransient_not_counted"


def test_what_each_end_of_field_research_tells_the_circuit(lab):
    workflow, _, _ = mount(lab, scripted())
    run = to_field_research(lab, workflow).run

    def left(**state):
        copy = run.model_copy(deep=True)
        for name, value in state.items():
            setattr(copy, name, value)
        return field_research_circuit_outcome(copy)

    assert left(completed_steps=[*run.completed_steps, FIELD_RESEARCH], blocker=None) is None
    assert left(blocker=FIELD_RESEARCH_MODEL_ERROR) == "provider_error"
    assert left(blocker=EXHAUSTED) == "provider_error"
    for other in ("lookup_operational_failure", "field_research_timeout",
            "retry_budget_exhausted:lookup_operational_failure", "retry_budget_exhausted:field_research_timeout",
            "external_outcome_unknown", "field_research_unconfigured", "evidence_integrity_failure",
            "field_research_price_unavailable", "stage_failed_inspect_private_worker_logs", None):
        # The class ProviderCircuit never counts (provider_circuit._record).
        assert left(blocker=other) == "policy_blocked", other


# ---- (d) the one probe of a circuit whose cooldown ended --------------------


def open_then_wait(lab, workflow, run):
    key = fail_as_a_reader(lab, workflow, run)
    lab.clock.advance(31)  # Past the first cooldown (30 s): the next step asked is the probe.
    return key


def test_field_research_that_completes_as_the_probe_closes_the_circuit(lab):
    resolver = scripted()
    workflow, _, _ = mount(lab, resolver)
    parsed = to_field_research(lab, workflow)
    key = open_then_wait(lab, workflow, parsed.run)

    done = step(lab, workflow).run

    assert (done.stage, done.blocker, done.disposition) == ("finalized", None, Disposition.CLEARED)
    assert done.attempts[FIELD_RESEARCH] == 1 and resolver.calls
    assert done.circuit["admission"]["reason"] == "probe_admitted"
    assert done.circuit["admission"]["token"]["probe"] is True
    state = circuit_state(lab, key)
    assert (state["state"], state["last_reason"]) == ("CLOSED", "success")
    assert (state["transient_failures"], state["open_count"], state["pending"]) == (0, 0, [])
    assert state["open_until_ms"] is None
    # A reading is admitted again.
    circuit, reader_key = reader_circuit(lab, workflow, done)
    assert circuit.admit(reader_key, 180).status == "permitted"


def test_field_research_whose_model_fails_as_the_probe_opens_the_circuit_again(lab):
    workflow, _, _ = mount(lab, model_outage())
    parsed = to_field_research(lab, workflow)
    key = open_then_wait(lab, workflow, parsed.run)

    failed = step(lab, workflow).run

    # The probe is an attempt like any other: sent, counted and retried.
    assert (failed.stage, failed.blocker) == ("retry_scheduled", FIELD_RESEARCH_MODEL_ERROR)
    assert failed.attempts[FIELD_RESEARCH] == 1
    state = circuit_state(lab, key)
    assert (state["state"], state["last_reason"], state["last_failure_class"]) == (
        "OPEN", "probe_failed", "provider_error")
    # Its second cooldown: 60 s from now.
    assert state["open_count"] == 2 and state["pending"] == []
    assert state["open_until_ms"] - state["last_clock_ms"] == 60_000
    # The retry, due before the cooldown ends, is refused with no second attempt.
    lab.clock.now = datetime.fromisoformat(failed.next_retry_at)
    waiting = step(lab, workflow).run
    assert (waiting.stage, waiting.blocker) == ("retry_scheduled", "provider_circuit:circuit_cooldown")
    assert waiting.attempts[FIELD_RESEARCH] == 1
    assert datetime.fromisoformat(waiting.next_retry_at) == datetime.fromtimestamp(
        state["open_until_ms"] / 1000, timezone.utc)


def test_a_probe_that_ends_on_a_lookup_outage_does_not_close_the_circuit_or_hold_it(lab):
    """The probe gave no word of the model provider: the circuit opens again at
    once for its next cooldown, as for any probe that did not succeed, and is
    not left half open until the probe's lease runs out."""
    resolver = scripted()
    resolver.scripts["taxon"] = failing("source_unavailable")
    workflow, _, _ = mount(lab, resolver)
    parsed = to_field_research(lab, workflow)
    key = open_then_wait(lab, workflow, parsed.run)

    failed = step(lab, workflow).run

    assert (failed.stage, failed.blocker) == ("retry_scheduled", "lookup_operational_failure")
    state = circuit_state(lab, key)
    assert (state["state"], state["last_reason"], state["last_failure_class"]) == (
        "OPEN", "probe_failed", "policy_blocked")
    # Not counted as a provider failure; the next probe is one cooldown (60 s) away.
    assert state["transient_failures"] == 3 and state["pending"] == []
    assert state["open_until_ms"] - state["last_clock_ms"] == 60_000


# ---- (e) an outage -----------------------------------------------------------


def drain_due(lab, workflow, records):
    """A stand-in for one pass of the drain: each record, in a fixed order, is
    stepped until it stops, as lane_worker.DrainWorker._step_until_stopped
    steps a due record. Not the drain itself."""
    for ident in records:
        specimen = stored(lab, ident)
        while True:
            version = specimen.version
            specimen = step(lab, workflow, ident)
            if specimen.version == version or specimen.run.stage in STOPPED or specimen.run.disposition:
                break


def test_records_reaching_field_research_in_a_provider_outage_do_not_all_use_up_their_attempts(lab):
    """Eight records reach field research while the model provider is out for
    twenty minutes. Before, all eight used their three attempts in the first
    seconds and stopped as retry_budget_exhausted. Now the first three failures
    open the circuit and each cooldown lets one probe through: one attempt per
    cooldown for the whole collection (30 s, then doubling to 300 s). A record
    the circuit refuses keeps its attempts, and when the provider is back the
    next probe closes the circuit and those records are researched.

    The pause slows the spending of attempts; it does not end it. A record that
    takes three failed probes still stops as retry_budget_exhausted, so an
    outage that outlasts every waiting record's probes stops them all."""
    outage = model_outage()
    workflow, _, started = mount(lab, outage)
    records = [lab.specimen_id, *(another(lab) for _ in range(7))]
    for ident in records:
        to_field_research(lab, workflow, ident)
    began = lab.clock.now

    while lab.clock.now - began < timedelta(minutes=20):
        drain_due(lab, workflow, records)
        lab.clock.advance(10)

    runs = {ident: stored(lab, ident).run for ident in records}
    attempts = {ident: run.attempts.get(FIELD_RESEARCH, 0) for ident, run in runs.items()}
    exhausted = [ident for ident, run in runs.items() if run.blocker == EXHAUSTED]
    waiting = [ident for ident, run in runs.items() if (run.blocker or "").startswith("provider_circuit:")]
    # Three attempts opened the circuit; after that, one attempt per cooldown:
    # 30, 60, 120 and 240 s, then every 300 s, so six probes in twenty minutes.
    assert sum(attempts.values()) == 3 + 6
    assert len(exhausted) == 3 < len(records)
    assert all(attempts[ident] == 3 for ident in exhausted)
    # The other five wait at the circuit with no attempt used, ready for the provider's return.
    assert len(waiting) == 5 and all(attempts[ident] == 0 for ident in waiting)
    assert all(runs[ident].stage == "retry_scheduled" and not runs[ident].paid_calls for ident in waiting)
    # Field research started nine times in the outage, once per counted attempt (each start
    # makes its meter): every other time a record was due, the circuit refused it unsent.
    assert len(started.meters) == 9

    # The provider is back.
    answering = scripted()
    workflow, _, _ = mount(lab, answering)
    while any(stored(lab, ident).run.stage == "retry_scheduled" for ident in records):
        lab.clock.advance(10)
        drain_due(lab, workflow, records)

    runs = {ident: stored(lab, ident).run for ident in records}
    for ident in waiting:
        run = runs[ident]
        assert (run.stage, run.blocker, run.disposition) == ("finalized", None, Disposition.CLEARED)
        assert run.attempts[FIELD_RESEARCH] == 1  # Its first attempt, after the outage.
    # The three that used their attempts stay for a person, as before.
    assert [ident for ident, run in runs.items() if run.blocker == EXHAUSTED] == exhausted
    _, key = circuit_for(workflow, lab.principal, runs[waiting[0]], FIELD_RESEARCH)
    assert circuit_state(lab, key)["state"] == "CLOSED"
