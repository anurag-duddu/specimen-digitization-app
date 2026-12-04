"""The workflow step `upright` (application/upright.py): its lifecycle.

WHERE IT SITS. When a run's own segment step accepts its regions under a profile that turns the
step on (`ExecutionPolicy.upright`, from the profile's `processing.upright`), the workflow marks
the run (`mark_due`, in the same save as the segment step). The next workflow step is this one
(`pending`, `run_step`): it asks one reader, for each of the run's first `max_regions` labels,
which quarter turn stands the label upright (a first call and, when that names a turn, a
confirming call: upright.decide), and stores each confirmed turn as that region's
`rotation_quarter_turns`. The readers come after it, so every crop they, the first
pass, the second opinion and the app cut is already upright.

A PERSON'S TURN WINS. Only `mark_due` makes the step due, and only the segment step calls it.
A run that a person's regions decision starts (api.regions) or that keeps a person's regions
(human_field_carry.keep_regions) begins after segmentation and is never marked, so the turns a
person set in the region editor are read as they are.

A PROFILE WITHOUT THE SETTING IS UNTOUCHED. `mark_due` and `pending` return at once when the
run's policy has no `upright`; the run then holds no `upright` field, no evidence row, no paid
call and no reserved amount of this step, and its bytes are what they were. Only a profile
that declares its fields may carry the setting (collection_profiles), so no insect run has it.

THE STEP IS OPTIONAL, as the fields' second opinion is (second_opinion_step.py): every way it
can go wrong ends it with the turns it has, 0 where it has none, which is how every label was
read before. It never blocks a run, never schedules a retry and is never an unknown external
outcome that blocks.

ITS LIFECYCLE is a paid step's:
- Guards before anything is reserved (`_fit`, `_refusal`): no label has been read yet (a
  turn would change a crop a reading already holds), the adapter can ask at all, the
  route is priced with an image-token rule, the step's attempts, the run's limits on steps
  and active time (the mandatory steps ahead keep theirs: the step takes only the time left
  beyond their timeouts, at most its own, `_seconds_left`), the cost ceiling with the
  retained research liabilities, and the record's room below its size limit. The run's
  limits on tokens and external calls decide how many labels are asked: the mandatory steps
  ahead (every label's readings and first pass, the organiser's step, field research, the
  second opinion) keep the room they reserve when each is done once, and the labels asked
  are as many of the first `max_regions` as fit beside it. Money is settled call by call, so
  its room is the largest single reservation among those steps (`_ahead`): the step is
  admitted only where that and its own reservation fit together under the cost ceiling,
  under every monthly cap that applies and under the program's allowance (`_shared_room`
  reads the two ledgers and reserves nothing). So the step's reservation never takes the
  room the next paid step needs; what its calls cost is spent, as any paid step's is, and
  a run that close to a ceiling ends that much sooner. Then the reservations (the retained
  research cost, any monthly cap, the program's allowance), all inside one handler: a refusal or an error there releases what the
  monthly caps held and ends the step "not decided", so nothing is retried in a loop.
- The intent, saved before the first request: status `asking`, the attempt, a lease, the
  reserved cost (the worst case of both calls a label may take, upright.call_bound_micros,
  times the labels asked), tokens and time. It sets no blocker.
- The calls, one label after another, each in the model child with its own deadline
  (CALL_SECONDS) and all inside the step's (the profile's external timeout or the time left
  beside the mandatory steps, `_seconds_left`, and the worker's deadline less a margin). A
  call's deadline ends CLEANUP_SECONDS before the step's time does, so the child's bounded
  cleanup after a deadline falls inside the time the step reserved. A call the time does not reach is not made; a label whose
  confirming call is not made keeps its turn at 0.
- The result: one paid-call row a call, at what the provider reported; a call that was never
  sent, or was refused before any work, is a known zero; a confirming call that was not
  needed has no row and keeps nothing; a call whose cost is not known (a
  deadline, a provider error, a child that ended without an answer) is held at its worst case,
  and the step's whole reservation then stays held. One evidence row a label asked, naming
  the turn, the method and the confidence. When every call's cost is known the run's budget
  and the ledgers are settled to their sum. A finished call keeps of the run's token limit
  the tokens the provider reported, or all it reserved when they are not known; and of
  its call limit the requests the provider answered when the call returned its answer or
  reported its tokens, or all it reserved.
- A lost outcome (the worker stopped between the intent and the result) is found by the next
  workflow step once the lease ends: "not decided: outcome_unknown", the reservation held, the
  time it reserved counted as spent, no turn stored, and the run goes on. A lost attempt is
  not repeated.
- A save the record's size limit refuses (`_too_large`) stores nothing of the attempt: the
  record as it was last saved ends the step "not decided: record_too_large" with the
  smallest marker that fits, the last of which is smaller than the one it replaces. What
  the ledgers reserved stays held. The step is never left due at an unchanged revision.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from . import upright
from .bounded_effect import KILL_GRACE_SECONDS, TERMINATE_GRACE_SECONDS
from .domain import AuditEvent
from .storage import digest

LOGGER = logging.getLogger(__name__)

STEP = upright.STEP
DUE, ASKING, DECIDED, NOT_DECIDED = "due", "asking", "decided", "not_decided"
# One call's deadline, in seconds: the child's start, the request and its one retry (the
# program measured 3.5 seconds a call at the median, 7.8 at most). The pilot's external
# timeout of 270 seconds holds six labels' twelve calls at up to 22 seconds each; a call the
# time does not reach is not made.
CALL_SECONDS = 45.0
# A call is not started with less than this left of the step's time.
MIN_CALL_SECONDS = 15.0
# What a call may take beyond its own deadline, kept inside the step's time: the model
# child's cleanup once a deadline has passed (bounded_effect._cleanup: a second to end and
# two to kill, at most) and the step's own work around a call.
CLEANUP_SECONDS = TERMINATE_GRACE_SECONDS + KILL_GRACE_SECONDS + 2.0
# What the step leaves of the worker's deadline for its own save and the ledgers.
MARGIN_SECONDS = 30.0
# What one ordinary paid step reserves of the run's tokens, and the external calls it counts
# (workflow._step: 16,000 tokens; two calls a reading, a first pass and the organiser's step).
STEP_TOKENS = 16_000
STEP_CALLS = 2
# What one label reserves of the run's external calls and tokens: both of its calls.
LABEL_REQUESTS = upright.CALLS * upright.REQUESTS
LABEL_TOKENS = upright.CALLS * upright.TOKEN_LIMIT
# The steps every run still takes after its labels are read, each once (Workflow.next_step):
# adjudicate, parse, plan, lookup, resolve, normalize, validate, finalize; and field research
# and the fields' second opinion.
STEPS_AFTER_READINGS = 10
# The room the step needs below the record's size limit before it reserves anything: its
# intent and, for six labels, each one's evidence row, two paid-call rows and decision
# (about 1.4 KiB a label in the tests' records).
ROOM_BYTES = 16 * 1024


def _rule(run) -> dict | None:
    rule = run.profile.execution.upright
    return rule if isinstance(rule, dict) and rule.get("version") == upright.VERSION else None


def mark_due(run) -> None:
    """In the segment step, once its regions are accepted: the step is due on them. A segment
    step done again starts it afresh, on the new regions, without the earlier rows."""
    if _rule(run) is None:
        return
    run.evidence[:] = [row for row in run.evidence if not upright.is_turn_row(row)]
    run.upright = {"version": upright.VERSION, "status": DUE}


def pending(run) -> bool:
    """Whether the next workflow step is this one."""
    state = run.upright
    return (_rule(run) is not None and isinstance(state, dict) and state.get("status") in (DUE, ASKING)
        and "segment" in run.completed_steps)


def waiting_until(run) -> str | None:
    """The lease an open intent of this step waits for, or None (storage.work_available_at)."""
    state = getattr(run, "upright", None)
    if isinstance(state, dict) and state.get("status") == ASKING and run.lease_until:
        return run.lease_until
    return None


def _paid_call(run, *, attempt, route, reserved, cost, basis, outcome, usage=None, code=None, requests=0):
    """One call's paid-call entry, in lane_costs' shape. `basis` is "computed" (the provider's
    reported tokens at the pinned price), "refused" (never sent, or refused before any work: a
    known zero) or "reserved" (unknown: held at the call's worst case)."""
    from .domain import now

    prices = run.profile.execution.price_list
    run.paid_calls.append({
        "step": STEP,
        "attempt": attempt,
        "kind": "model",
        "route_id": route,
        "reserved_micros": reserved,
        # The requests the provider answered, when the call said (cost_ledger reads it).
        "usage": None if usage is None else {**({"model_calls": requests} if requests else {}), **usage},
        "outcome": outcome,
        "cost_micros": cost,
        "cost_basis": basis,
        **({"failure_code": code} if code else {}),
        "price_list": {"version": prices["version"], "as_of": prices["as_of"]},
        "at": now(),
    })
    # A held liability is not a measured actual (lane_costs._record).
    if any(call["cost_basis"] == "reserved" for call in run.paid_calls):
        run.usage.actual_cost_micros = None
    elif cost is not None:
        run.usage.actual_cost_micros = (run.usage.actual_cost_micros or 0) + cost


def _ahead(run) -> tuple[int, int, int, int]:
    """The room the step leaves the run's mandatory steps ahead (every label's readings and
    first pass, the organiser's step, field research, the fields' second opinion): it is
    optional, and a label read as the photo holds it is worth more than a run its own limits
    stop. Tokens and external calls are counted for good by every step, so their room is
    what those steps reserve when each is done once. Cost is settled step by step to what
    each call cost, so its room is the largest single reservation among the readings, the
    first passes and the organiser's step: the next of them can always reserve. The last
    number is the workflow steps still to take, each once, counted for every run: a
    reading for each label and route, a first pass for each label, and the steps after
    the readings (STEPS_AFTER_READINGS)."""
    from .lane_reservations import step_reservation

    labels = len(run.regions) * (len(run.profile.routes) + 1)
    if run.profile.synthetic:
        return 0, 0, 0, labels + STEPS_AFTER_READINGS
    steps = [f"transcribe:{region.id}:{route}" for region in run.regions for route in run.profile.routes]
    steps += [f"first_pass:{region.id}" for region in run.regions] + ["parse"]
    cost = 0
    for step in steps:
        try:
            cost = max(cost, step_reservation(run, step) or 0)
        except Exception:  # noqa: BLE001 - a step that cannot be sized blocks on its own account
            pass
    # Field research and the second opinion besides: one step each.
    count = len(steps) + 2
    return count * STEP_TOKENS, count * STEP_CALLS, cost, labels + STEPS_AFTER_READINGS


def _seconds_ahead(run) -> float:
    """The active time the run's mandatory steps ahead may take, each at its own timeout
    and done once: the same steps `_ahead` counts (every label's readings and first pass,
    the organiser's step, field research and the second opinion). Active time is counted
    for good, as tokens are, so the step may use only what is left beyond it."""
    if run.profile.synthetic:
        return 0
    policy = run.profile.execution
    steps = [f"transcribe:{region.id}:{route}" for region in run.regions for route in run.profile.routes]
    steps += [f"first_pass:{region.id}" for region in run.regions] + ["parse", "field_research", "field_second_opinion"]
    return sum(policy.effect_timeout_for_step(step) for step in steps)


def _seconds_left(run) -> float:
    """The time the step may take: its own timeout, or less when the run's active-time limit
    leaves less beside what the mandatory steps ahead may take (`_seconds_ahead`)."""
    policy = run.profile.execution
    spare = (policy.max_active_seconds - run.usage.active_seconds - run.usage.reserved_active_seconds
        - _seconds_ahead(run))
    return min(policy.effect_timeout_for_step(STEP), spare)


def _fit(run, wanted: int) -> int:
    """How many labels the run's token and call limits let the step ask, once the mandatory
    steps ahead have their room (`_ahead`): at most `wanted`."""
    policy = run.profile.execution
    tokens, calls, _, _ = _ahead(run)
    by_calls = (policy.max_external_calls - run.usage.external_calls - calls) // LABEL_REQUESTS
    if run.profile.synthetic:
        return max(0, min(wanted, by_calls))
    by_tokens = (policy.max_tokens - run.usage.reserved_tokens - tokens) // LABEL_TOKENS
    return max(0, min(wanted, by_calls, by_tokens))


def _refusal(workflow, principal, specimen, cost: int, timeout: float, calls: int) -> str | None:
    """Why the step makes no request, before anything is reserved, or None. `calls` labels
    fit the run's token and call limits (`_fit`); `timeout` is the time the step may take
    (`_seconds_left`)."""
    from .workflow import attempts_used

    run = specimen.run
    policy = run.profile.execution
    if attempts_used(run, STEP) >= policy.max_attempts:
        return "attempts_used"
    # This step is one more, and every mandatory step ahead still needs its own.
    # And no time for one call, and its cleanup, beside the time the mandatory steps ahead
    # may take.
    if (calls < 1 or run.usage.steps + 1 + _ahead(run)[3] > policy.max_steps
            or timeout < MIN_CALL_SECONDS + CLEANUP_SECONDS):
        return "run_limit"
    if run.profile.synthetic:
        return None
    if policy.approved_cost_limit_micros is None:
        return "budget"
    cost += _ahead(run)[2]
    retained = 0
    if workflow.retained_cost is not None:
        try:
            retained = workflow.retained_cost(principal, specimen)
        except Exception:  # noqa: BLE001 - an unreadable state establishes no headroom
            return "budget"
        if type(retained) is not int or retained < 0:
            return "budget"
    if run.usage.reserved_cost_micros + retained + cost > policy.approved_cost_limit_micros:
        return "budget"
    return None if _shared_room(workflow, principal, specimen, cost) else "budget"


def _shared_room(workflow, principal, specimen, cost: int) -> bool:
    """Whether every monthly cap that applies and the program's allowance have `cost` left:
    the step's reservation and the largest single reservation ahead, together. Read only;
    nothing is reserved. An attempt that already holds on a ledger (a worker reserved and
    stopped before it saved the intent) was admitted when it reserved and is not counted
    again. A ledger that cannot be read decides nothing here: `_reserve` meets it."""
    from .lane_allowance import EXHAUSTED
    from .tenant_budget import _program_admits, room

    run = specimen.run
    try:
        left, held = room(workflow.repository, principal, specimen, STEP, workflow.clock)
    except Exception:  # noqa: BLE001 - caps that cannot be read decide nothing here
        left, held = None, None
    if left is not None and held is None and cost > left:
        return False
    try:
        issue = _program_admits(workflow.repository, principal, specimen, STEP, cost,
            run.attempts.get(STEP, 0) + 1, workflow.clock)
    except Exception:  # noqa: BLE001 - an unreadable ledger decides nothing here
        return True
    return issue != EXHAUSTED


def _reserve(workflow, principal, specimen, cost: int):
    """The reservations, all inside one handler: (None, None) when every one holds; else
    ("budget", what the monthly caps held, released on the run for settle_released)."""
    from .lane_allowance import reserve_step
    from .tenant_budget import release_unsent
    from .tenant_budget import reserve_step as reserve_tenant_budget

    try:
        if workflow.reserve_retained_cost is not None:
            workflow.reserve_retained_cost(principal, specimen, STEP, cost)
        if not (reserve_tenant_budget(workflow.repository, principal, specimen, STEP, cost, workflow.clock)
                or reserve_step(workflow.repository, principal, specimen, STEP, cost, workflow.clock)):
            return None, None
    except Exception:  # noqa: BLE001 - a refusal or an unreadable ledger: not decided, never a loop
        pass
    try:
        return "budget", release_unsent(specimen.run, STEP)
    except Exception:  # noqa: BLE001 - the holds then stay, as release_unsent's own rule says
        return "budget", None


def _save(workflow, principal, specimen, revision, label: str, *, release=None, settle=None):
    """The step's save, with its audit event. A save that loses to another writer returns the
    record as that writer left it; one the record's size limit refuses ends the step on the
    record as it was (`_too_large`). Only once the save has succeeded: the monthly-cap holds a
    refusal released are settled at zero, and `settle(saved)` settles the ledgers."""
    from .active_graph import GraphTooLarge
    from .storage import Conflict, SnapshotTooLarge
    from .tenant_budget import settle_released

    run = specimen.run
    specimen.audit.append(AuditEvent(actor=principal.user_id, action="workflow_step", reason=STEP,
        after={"stage": run.stage, "blocker": run.blocker}))
    try:
        saved = workflow.repository.save(principal, specimen, revision, f"{label}:{revision}",
            digest({"step": STEP, "run": run.id, "label": label}))
    except Conflict:
        return workflow.repository.get(principal.scope, specimen.id)
    except (GraphTooLarge, SnapshotTooLarge):
        return _too_large(workflow, principal, specimen.id)
    if release is not None:
        settle_released(workflow.repository, principal, saved, release, workflow.clock)
    if settle is not None:
        settle(saved)
    return saved


def _too_large(workflow, principal, specimen_id):
    """The record's size limit refused the step's save: nothing of this attempt is stored.
    The record as it was last saved ends the step "not decided: record_too_large", with the
    largest of these that the limit takes: the marker with its reason (and, for an intent
    already stored, its reservation as one held paid call, as a lost outcome is recorded);
    the bare marker; no marker at all when the step was only due. The last of each is
    smaller than what it replaces, so it is never refused: the step is not left due."""
    from .active_graph import GraphTooLarge
    from .storage import Conflict, SnapshotTooLarge

    def named(run, state, attempt):
        if state.get("status") == ASKING:
            abandon(run, at=workflow.clock())
            run.upright["reason"] = "record_too_large"
        else:
            _end(run, NOT_DECIDED, at=workflow.clock(), attempt=attempt, reason="record_too_large")

    def bare(run, state, attempt):
        if state.get("status") == ASKING:
            # The reservation stays in the run's reserved cost; a held liability is no
            # measured actual (lane_costs._record).
            run.lease_until = None
            _charge_lost_time(run, state)
            run.usage.actual_cost_micros = None
        run.upright = {"version": upright.VERSION, "status": NOT_DECIDED}

    def none(run, state, attempt):
        run.upright = None

    base = workflow.repository.get(principal.scope, specimen_id)
    for number, shape in enumerate((named, bare, none)):
        run = base.run
        state = run.upright if isinstance(run.upright, dict) else {}
        if state.get("status") not in (DUE, ASKING) or (shape is none and state.get("status") == ASKING):
            return base
        shape(run, state, state.get("attempt") or run.attempts.get(STEP, 0))
        try:
            return workflow.repository.save(principal, base, base.version, f"upright-too-large-{number}:{base.version}",
                digest({"step": STEP, "run": run.id, "label": f"too-large-{number}"}))
        except Conflict:
            return workflow.repository.get(principal.scope, specimen_id)
        except (GraphTooLarge, SnapshotTooLarge):
            base = workflow.repository.get(principal.scope, specimen_id)
    return base


def _end(run, status: str, *, at, attempt: int, reason: str | None = None, route=None, regions=()):
    run.upright = {
        "version": upright.VERSION, "method": upright.METHOD, "status": status, "attempt": attempt,
        "at": at.isoformat(),
        **({"reason": reason} if reason else {}),
        **({"route": route} if route else {}),
        **({"regions": list(regions)} if regions else {}),
    }


def _charge_lost_time(run, state) -> None:
    """An attempt whose result was never saved may have run for all the time it reserved:
    that time is spent, not released (as the workflow charges a lost reading)."""
    reserved = state.get("reserved_seconds") or 0
    run.usage.active_seconds += min(reserved, run.usage.reserved_active_seconds)
    run.usage.reserved_active_seconds = max(0, run.usage.reserved_active_seconds - reserved)


def abandon(run, *, at) -> None:
    """An open intent whose result was never saved: not decided "outcome_unknown". Its calls'
    spend is unknown, so one paid call records the whole reservation, held; its lease goes,
    and the time it reserved counts as spent. No turn is stored."""
    state = run.upright
    attempt = state.get("attempt") or run.attempts.get(STEP, 1)
    reserved = state.get("reserved_micros") or 0
    if run.profile.execution.price_list is not None and not any(
            call["step"] == STEP and call["attempt"] == attempt for call in run.paid_calls):
        _paid_call(run, attempt=attempt, route=state.get("route"), reserved=reserved, cost=reserved,
            basis="reserved", outcome="unknown", code="outcome_unknown")
    run.lease_until = None
    _charge_lost_time(run, state)
    _end(run, NOT_DECIDED, at=at, attempt=attempt, reason="outcome_unknown", route=state.get("route"))


def _ask(ask, specimen, region, route, seconds, order) -> upright.Reply:
    """One call for a label, its panels in `order` (None: the first call's). Nothing it
    raises reaches the run: an adapter that breaks its contract is a call whose cost is not
    known."""
    try:
        reply = ask(specimen, region, route, seconds, order)
    except Exception:  # noqa: BLE001 - the step never fails on the detector
        LOGGER.warning("upright turn: the call failed", exc_info=True)
        return upright.Reply(code="error")
    return reply if isinstance(reply, upright.Reply) else upright.Reply(code="error")


def run_step(workflow, principal, specimen, revision):
    """The step, once (module docstring). Returns the saved record."""
    from .lane_costs import model_cost
    from .reliability import checked_usage, has_active_lease
    from .second_opinion_step import headroom
    from .worker_deadline import current_deadline

    run = specimen.run
    policy = run.profile.execution
    rule = _rule(run)
    at = workflow.clock()
    if run.upright.get("status") == ASKING:
        if has_active_lease(run, at):
            return specimen  # Another worker holds it (storage.work_available_at waits for the lease).
        abandon(run, at=at)
        return _save(workflow, principal, specimen, revision, "upright-lost")
    route = rule["route"]
    # A region that stores its own crop is read as that crop (integrity.verify_evidence holds
    # the two equal), so it is never turned here. The label finder's regions and the
    # whole-frame region store none (sam3_effect.py, label_coverage.py).
    ordered = [region for region in sorted(run.regions, key=lambda region: region.order) if region.crop_ref is None]
    # A label already read holds the crop it was read from (integrity.verify_evidence): the
    # step comes before the first reading or not at all.
    read = bool(run.observations or run.transcripts)
    # The labels asked: the first `max_regions` in order, and of those as many as the run's
    # token and call limits hold beside the mandatory steps ahead (`_fit`).
    regions = ordered[: _fit(run, min(len(ordered), rule["max_regions"]))]
    ask = getattr(workflow.adapters, "upright_turn", None)
    timeout = _seconds_left(run)
    price = upright.route_price(run)
    # One call's worst case; a label's reservation is both of the calls it may take.
    bound = 0 if run.profile.synthetic else upright.call_bound_micros(price)
    cost = upright.CALLS * (bound or 0) * len(regions)
    release = None
    if read:
        code = "already_read"
    elif not ordered:
        code = "no_regions"
    elif ask is None:
        code = "switched_off"
    elif bound is None or (policy.price_list is None and not run.profile.synthetic):
        code = "unconfigured"
    else:
        code = _refusal(workflow, principal, specimen, cost, timeout, len(regions))
        if code is None and headroom(specimen) < ROOM_BYTES:
            # No room for the intent and the result: nothing is reserved or sent.
            code = "record_too_large"
        if code is None and not run.profile.synthetic:
            code, release = _reserve(workflow, principal, specimen, cost)
    if code is not None:
        _end(run, NOT_DECIDED, at=at, attempt=run.attempts.get(STEP, 0), reason=code, route=route)
        return _save(workflow, principal, specimen, revision, "upright-refused", release=release)
    # The intent, saved before the first request: no blocker; a lost outcome is found by the
    # next step once the lease ends (above).
    run.usage.steps += 1
    run.usage.external_calls += len(regions) * LABEL_REQUESTS
    run.usage.reserved_tokens += 0 if run.profile.synthetic else len(regions) * LABEL_TOKENS
    run.usage.reserved_cost_micros += cost
    run.usage.reserved_active_seconds += timeout
    run.lease_until = (at + timedelta(seconds=policy.lease_seconds)).isoformat()
    run.attempts[STEP] = run.attempts.get(STEP, 0) + 1
    attempt = run.attempts[STEP]
    run.upright = {"version": upright.VERSION, "method": upright.METHOD, "status": ASKING, "attempt": attempt,
        "at": at.isoformat(), "route": route, "reserved_micros": cost, "reserved_seconds": timeout}
    from .active_graph import GraphTooLarge
    from .storage import Conflict, SnapshotTooLarge

    try:
        specimen = workflow.repository.save(principal, specimen, revision, f"upright-intent:{revision}",
            digest({"step": STEP, "run": run.id, "label": "intent"}))
    except Conflict:
        return workflow.repository.get(principal.scope, specimen.id)
    except (GraphTooLarge, SnapshotTooLarge):
        # Nothing was sent. What the ledgers reserved stays held (the room checked above
        # makes this rare), and the step ends on the record as it was.
        return _too_large(workflow, principal, specimen.id)
    revision, run = specimen.version, specimen.run
    policy = run.profile.execution
    asked = {region.id for region in regions}
    regions = [region for region in sorted(run.regions, key=lambda region: region.order) if region.id in asked]
    deadline = current_deadline()
    started = workflow.monotonic()

    def call(region, order=None):
        # Its deadline ends before the step's time does: a child that runs to its deadline
        # is cleaned up inside the time reserved.
        left = timeout - (workflow.monotonic() - started) - CLEANUP_SECONDS
        if deadline is not None:
            left = min(left, deadline.remaining() - MARGIN_SECONDS)
        if left < MIN_CALL_SECONDS:
            # Not made: nothing was sent, a known zero.
            return upright.Reply(code="no_time_left", sent=False)
        return _ask(ask, specimen, region, route, min(CALL_SECONDS, left), order)

    replies = []
    for region in regions:
        first = call(region)
        turn = upright.named_turn(first)
        # A first answer that names a turn counts only once a call in another order names it too.
        replies.append((first, call(region, upright.confirm_order(turn)) if turn else None))
    run.usage.active_seconds += max(0, workflow.monotonic() - started)
    run.usage.reserved_active_seconds = max(0, run.usage.reserved_active_seconds - timeout)
    run.lease_until = None
    decisions, spent = [], 0
    kept_tokens = kept_calls = 0
    for region, (first, confirm) in zip(regions, replies, strict=True):
        decision = upright.decide(region.id, first, confirm)
        if decision.applied:
            region.rotation_quarter_turns = decision.turns
        decisions.append(decision)
        try:
            run.evidence.append(upright.evidence_row(decision, first, confirm, asset_id=specimen.asset.id,
                route=route, blobs=workflow.blobs))
        except Exception:  # noqa: BLE001 - the turn stands without its row; the summary names it
            LOGGER.warning("upright turn: evidence not stored", exc_info=True)
    # Each call made, or not made for want of time: its cost and what it keeps of the run's
    # limits. A confirming call that was not needed is no call.
    held = bound
    for reply in (reply for pair in replies for reply in pair if reply is not None):
        usage = checked_usage(reply.usage)
        requests = reply.requests if type(reply.requests) is int and 1 <= reply.requests <= upright.REQUESTS else None
        # What the call keeps of the run's token and call limits: nothing when nothing was
        # sent. Else, of the token limit, the tokens the provider reported, or all the call
        # reserved when they are not known; of the call limit, the requests the provider
        # answered when the call returned its answer or reported its tokens (no other
        # request was sent then), or all it reserved.
        if usage is not None or reply.sent:
            kept_tokens += upright.TOKEN_LIMIT if usage is None else min(
                upright.TOKEN_LIMIT, usage["input_tokens"] + usage["output_tokens"])
            counted = requests is not None and (usage is not None or reply.answer is not None)
            kept_calls += requests if counted else upright.REQUESTS
        if run.profile.synthetic or policy.price_list is None:
            continue
        known = None
        if usage is not None:
            known = model_cost(policy.price_list, route, usage["input_tokens"], usage["output_tokens"])
            run.usage.tokens += usage["input_tokens"] + usage["output_tokens"]
        if known is not None:
            _paid_call(run, attempt=attempt, route=route, reserved=held, cost=known, basis="computed",
                outcome="completed" if reply.answer is not None else "failed", usage=usage,
                code=reply.code, requests=requests or 0)
        elif not reply.sent:
            _paid_call(run, attempt=attempt, route=route, reserved=held, cost=0, basis="refused",
                outcome="failed", code=reply.code)
        else:
            _paid_call(run, attempt=attempt, route=route, reserved=held, cost=held, basis="reserved",
                outcome="unknown", code=reply.code)
            spent = None
        if spent is not None:
            spent += known or 0
    # The finished calls' share of the run's limits is what they are known to have used.
    run.usage.external_calls -= len(regions) * LABEL_REQUESTS - kept_calls
    if not run.profile.synthetic:
        run.usage.reserved_tokens -= len(regions) * LABEL_TOKENS - kept_tokens
    _end(run, DECIDED, at=at, attempt=attempt, route=route,
        regions=[decision.summary() for decision in decisions]
        + [{"region_id": region.id, "turns": None, "confidence": "none", "applied": False, "code": "not_asked"}
           for region in sorted(run.regions, key=lambda region: region.order) if region.id not in asked])
    settle = None
    if not run.profile.synthetic and spent is not None:
        # The run's side of the settlement is saved with the result; the shared ledgers are
        # settled only once that save has succeeded (lane_costs.settle_step then finds the
        # run's side recorded).
        settlements = run.dependencies.setdefault("ordinary_cost_settlements", {})
        settlements[f"{STEP}:{attempt}"] = {"reserved_micros": cost, "settled_micros": spent}
        run.usage.reserved_cost_micros += spent - cost

        def settle(saved):
            from .lane_costs import settle_step

            try:
                settle_step(workflow.repository, principal, saved, STEP, cost, workflow.clock)
                if workflow.settle_retained_cost is not None:
                    workflow.settle_retained_cost(principal, saved, STEP)
            except Exception:  # noqa: BLE001 - the ledgers then keep the whole reservation
                LOGGER.warning("upright turn: ledger settlement failed", exc_info=True)

    return _save(workflow, principal, specimen, revision, "upright", settle=settle)
