"""A first pass its provider rate-limits goes to the route's second pinned provider.

2026-12-04: Baseten refused first passes with HTTP 429 in bursts (the full run
of 223 collection photos; 2 of 3 probe calls the same day). `first-pass-glm`
now names a second provider of the same model, Together, at the same list
price. A run pins it beside the route. When the route's provider answers a
first pass with a rate limit, the run's pin moves to the second provider and
the step's next attempt goes there, inside the same `max_attempts`; a failed
attempt at the second provider moves the pin back. The run records which
provider each attempt was sent to (the cost row's `served_by`, the step's audit
event) and which one answered (the decision's call).

The first-pass calls here go through the real isolated model child
(`model_runtime.invoke_model`) with an offline fixture provider behind each of
the two providers, in the lab of test_rate_limit_refusal: the published pilot
profile's prices and pins and both ledgers. No live model request is made.
"""

import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from specimen_digitization.application.domain import Disposition
from specimen_digitization.application.production import ProductionAdapters
from specimen_digitization.application.storage import LocalBlobs
from specimen_digitization.model_gateway import (
    HUGGINGFACE_ROUTES,
    HUGGINGFACE_ROUTER_URL,
    HuggingFaceInferenceRoute,
    HuggingFaceModelGateway,
    ModelGatewayConfigurationError,
)

from test_first_pass_given_up import given_up_findings
from test_first_pass_transient_recovery import comparison_lab, comparison_step

ROUTE = "first-pass-glm"
MODEL = "zai-org/GLM-5.3-Flash"
PRIMARY = {"model_id": MODEL, "provider": "baseten"}
FALLBACK = {"model_id": MODEL, "provider": "together"}
# The stored names, written out: a run document holds them.
PIN_KEY = "first_pass_fallback"
PIN = {"route_id": ROUTE, **FALLBACK}
RULE = "first-pass-rate-limit-fallback-v1"
# A failed attempt at the second provider whose HTTP status would block the
# run at the route's own provider, or is 402, carries the status in its code.
AT_FALLBACK = "first_pass_fallback_http_"
WORKER_LOG = "specimen_digitization.application.workflow"
PROVIDERS = "SPECIMEN_TEST_PROVIDERS"


def two_provider_child(payload):
    """The isolated model child with a fixture provider behind each of the route's
    two providers.

    SPECIMEN_TEST_PROVIDERS scripts them, for example "baseten=429,ok;together=ok":
    each provider's answers to the requests it is sent, in order, the last one
    repeating. `ok` is a valid units answer, a number is that HTTP status. Each
    request is recorded, by provider, in a file beside the blobs.
    """
    from pydantic_ai.exceptions import ModelHTTPError
    from pydantic_ai.messages import ModelResponse, ToolCallPart
    from pydantic_ai.models.function import FunctionModel
    from pydantic_ai.usage import RequestUsage

    from specimen_digitization.application import first_pass
    from specimen_digitization.application.model_runtime import model_child

    script = {
        provider: answers.split(",")
        for provider, answers in (part.split("=") for part in os.environ[PROVIDERS].split(";"))
    }
    sent = Path(payload["storage"]["root"]).parent / "requests-first_pass"

    def provider_model(route):
        def respond(messages, info):
            earlier = sent.read_text().splitlines().count(route.provider) if sent.exists() else 0
            with sent.open("a") as requests:
                requests.write(route.provider + "\n")
            answers = script[route.provider]
            answer = answers[min(earlier, len(answers) - 1)]
            if answer != "ok":
                raise ModelHTTPError(int(answer), route.route_id, body="provider_request_failed")
            text = " ".join(
                item
                for message in messages
                for part in message.parts
                for item in (part.content if isinstance(part.content, list) else [part.content])
                if isinstance(item, str)
            )
            last = int(re.search(r"Group segments 1 to (\d+)", text).group(1))
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        info.output_tools[0].name,
                        {"units": [{"first": 1, "last": last, "image": "B"}]},
                    )
                ],
                usage=RequestUsage(input_tokens=1_000, output_tokens=40),
                finish_reason="stop",
            )

        return FunctionModel(respond, model_name=route.served_model_name)

    class Gateway:
        def __init__(self, timeout_seconds=None):
            self.routes = dict(HUGGINGFACE_ROUTES)

        def route(self, route_id):
            return self.routes[route_id]

        def model_for(self, route_id):
            return provider_model(self.routes[route_id])

        def fallback_model_for(self, route_id):
            return provider_model(self.routes[route_id].fallback)

    first_pass.HuggingFaceModelGateway = Gateway
    return model_child(payload)


def fallback_lab(tmp_path, monkeypatch, providers, *, regions=1, pin_fallback=True):
    """The comparison lab (small fixture prices, so that three held attempts fit)
    whose every first pass goes to the two-provider child."""
    monkeypatch.setenv(PROVIDERS, providers)
    workflow, principal, ident, _, adapter = comparison_lab(
        tmp_path, monkeypatch, "http_503", 99, small_prices=True
    )
    adapter.model_effect = two_provider_child
    adapter.regions = regions
    if not pin_fallback:
        # A run pinned before the route had a second provider.
        adapter.pin_dependencies = lambda run: {
            key: value
            for key, value in ProductionAdapters.pin_dependencies(adapter, run).items()
            if key != PIN_KEY
        }
    return workflow, principal, ident


def settle(workflow, principal, ident):
    """Drain the run, an hour later each time a retry is scheduled; every state
    it was left in, the last one settled."""
    now, seen = workflow.clock(), []
    for hour in range(1, 9):
        seen.append(workflow.drain(principal, ident))
        if seen[-1].run.stage != "retry_scheduled":
            return seen
        workflow.clock = lambda later=now + timedelta(hours=hour): later
    raise AssertionError("the run kept scheduling retries: " + str(seen[-1].run.blocker))


class WorkerStopped(BaseException):
    """The worker process ending during a step: none of the step's handlers runs."""


def later(workflow, hours=1):
    at = workflow.clock() + timedelta(hours=hours)
    workflow.clock = lambda: at


def lost(workflow, principal, ident):
    """Drain a run whose worker stops mid-step; the run as stored: the
    attempt's intent alone (an unknown outcome under a lease)."""
    with pytest.raises(WorkerStopped):
        workflow.drain(principal, ident)
    run = workflow.repository.get(principal.scope, ident).run
    assert run.blocker == "external_outcome_unknown" and run.lease_until
    return run


def stop_during_call(workflow, number):
    """The worker stops during the run's `number`-th first-pass call, after the
    provider was asked and before anything is saved or settled."""
    adapter, calls = workflow.adapters, []
    kept = adapter.first_pass_units

    def stopping(specimen, region, readings):
        calls.append(region.id)
        result = kept(specimen, region, readings)
        if len(calls) == number:
            raise WorkerStopped
        return result

    adapter.first_pass_units = stopping


def stop_after_settling(monkeypatch):
    """The worker stops after its first answered first pass settled the ledger
    and before the run is saved (as tests/test_lost_reading.py does for a reader)."""
    from specimen_digitization.application import active_graph

    kept, stopped = active_graph.save_recoverably, []

    def save(repository, principal, specimen, revision, key, value):
        if key.startswith("result:") and not stopped and specimen.run.first_pass_decisions:
            stopped.append(key)
            raise WorkerStopped
        return kept(repository, principal, specimen, revision, key, value)

    monkeypatch.setattr(active_graph, "save_recoverably", save)
    return stopped


def sent(tmp_path):
    """The provider each first-pass request went to, in order."""
    log = tmp_path / "requests-first_pass"
    return log.read_text().splitlines() if log.exists() else []


def failure_lines(caplog, step):
    """The worker's log line for each failed attempt of the step: its fields."""
    return [
        dict(field.split("=", 1) for field in message.split(": ", 1)[1].split(" "))
        for message in caplog.messages
        if message.startswith("Specimen step failed: ") and f"step={step} " in message
    ]


def rows(run, step):
    return [
        (c["attempt"], c["outcome"], c["cost_basis"], c.get("served_by"), c.get("failure_code"))
        for c in run.paid_calls
        if c["step"] == step
    ]


def audited(specimen, step):
    """The provider each of the step's audit events names."""
    return [
        event.after.get("provider")
        for event in specimen.audit
        if event.action == "workflow_step" and event.reason == step
    ]


def moves(run):
    return [
        (move["from_provider"], move["to_provider"], move["rule"])
        for move in run.dependencies.get("route_repins", [])
    ]


# ---- the route and the gateway ---------------------------------------------


def test_only_the_glm_first_pass_route_names_a_second_provider():
    route = HUGGINGFACE_ROUTES[ROUTE]
    assert (route.provider, route.fallback_provider) == ("baseten", "together")
    fallback = route.fallback
    # The same model, request options and transport; a fallback has none itself.
    assert (fallback.route_id, fallback.model_id, fallback.provider) == (ROUTE, MODEL, "together")
    assert fallback.request_options == route.request_options
    assert fallback.served_model_name == MODEL + ":together"
    assert fallback.fallback_provider is None and fallback.fallback is None
    assert fallback.serves_with_images("transcription_first_pass")
    others = {name for name, other in HUGGINGFACE_ROUTES.items() if other.fallback_provider}
    assert others == {ROUTE}  # No reader, harness, NVIDIA or second-opinion route.


@pytest.mark.parametrize(
    "changes",
    [
        {"fallback_provider": "baseten"},  # The route's own provider.
        {"fallback_provider": "auto"},
        {"fallback_provider": ""},
        {"fallback_provider": "together", "transport": "provider"},
    ],
)
def test_a_fallback_is_another_concrete_provider_on_the_router(changes):
    route = {
        "route_id": "x", "logical_capability": "transcription_first_pass", "model_id": MODEL,
        "provider": "baseten", "transport": "router",
    }
    assert HuggingFaceInferenceRoute(**route, fallback_provider="together").fallback.provider == "together"
    with pytest.raises(ValueError):
        HuggingFaceInferenceRoute(**{**route, **changes})


def test_the_gateway_builds_the_fallback_s_model_at_its_provider():
    gateway = HuggingFaceModelGateway(token="fixture-token")
    route = gateway.route(ROUTE)
    primary, fallback = gateway.model_for(ROUTE), gateway.fallback_model_for(ROUTE)
    assert primary.model_name == MODEL + ":baseten" and route.matches_model(primary)
    assert fallback.model_name == MODEL + ":together"
    assert fallback.provider.client.model == HUGGINGFACE_ROUTER_URL
    assert route.fallback.matches_model(fallback) and not route.matches_model(fallback)
    # The route's request options travel to the fallback.
    assert fallback.settings == primary.settings == {"extra_body": {"reasoning_effort": "medium"}}
    with pytest.raises(ModelGatewayConfigurationError):
        gateway.fallback_model_for("handwriting-qwen")


# ---- the pin ----------------------------------------------------------------


def test_a_run_pins_the_second_provider_when_it_is_first_pinned(tmp_path, monkeypatch):
    workflow, principal, ident = fallback_lab(tmp_path, monkeypatch, "baseten=ok;together=ok")
    adapter = workflow.adapters
    run = settle(workflow, principal, ident)[-1].run

    assert run.dependencies[PIN_KEY] == PIN
    assert run.dependencies["routes"][ROUTE] == PRIMARY
    # Pinned again (a resume): a run that holds the pin keeps it; a run pinned
    # before the route had one never gains it, so its stored pins stay the same.
    assert ProductionAdapters.pin_dependencies(adapter, run)[PIN_KEY] == PIN
    del run.dependencies[PIN_KEY]
    assert PIN_KEY not in ProductionAdapters.pin_dependencies(adapter, run)
    run.dependencies = {}
    assert ProductionAdapters.pin_dependencies(adapter, run)[PIN_KEY] == PIN
    # The key is what a run gains at its first pin, before it is classified; its
    # value is pinned again with the profile the run was classified to. A
    # profile whose first-pass route names no second provider pins None.
    run.dependencies = {"adapter_version": "production-v2", PIN_KEY: None}
    assert ProductionAdapters.pin_dependencies(adapter, run)[PIN_KEY] == PIN
    nvidia = run.profile.model_copy(update={"first_pass_route": "first-pass-nemotron"})
    unpinned = SimpleNamespace(profile=nvidia, dependencies={})
    monkeypatch.setattr(
        "specimen_digitization.application.production.pinned_prompt", lambda run, name: {}
    )
    pins = ProductionAdapters.pin_dependencies(adapter, unpinned)
    assert pins[PIN_KEY] is None and pins["routes"]["first-pass-nemotron"]["provider"] == "baseten"


def test_the_pin_survives_the_production_store_s_transport(tmp_path, monkeypatch):
    from google.protobuf import json_format, struct_pb2

    from specimen_digitization.application.first_pass import pinned_fallback, serving_route

    workflow, principal, ident = fallback_lab(tmp_path, monkeypatch, "baseten=429;together=ok")
    run = settle(workflow, principal, ident)[-1].run
    stored = json_format.MessageToDict(
        json_format.ParseDict(
            {"routes": run.dependencies["routes"], PIN_KEY: run.dependencies[PIN_KEY]},
            struct_pb2.Struct(),
        )
    )
    read = SimpleNamespace(profile=run.profile, dependencies=stored)
    assert pinned_fallback(read).provider == "together"
    assert serving_route(read).provider == "together"  # The run ended at the fallback.


def run_like(pin, fallback=PIN):
    """What the pin functions read of a run."""
    dependencies = {"routes": {ROUTE: dict(pin)}}
    if fallback is not None:
        dependencies[PIN_KEY] = dict(fallback)
    return SimpleNamespace(
        profile=SimpleNamespace(first_pass_route=ROUTE), dependencies=dependencies
    )


def test_only_the_route_s_own_fallback_is_a_run_s_fallback():
    from specimen_digitization.application.first_pass import (
        pinned_fallback,
        repinnable_first_pass_route,
        sent_to_provider,
        serving_route,
        turn_provider,
    )

    at = datetime.now(timezone.utc)
    # A pin at the pinned fallback is served there and is not a stale pin.
    moved = run_like(FALLBACK)
    assert serving_route(moved).provider == sent_to_provider(moved) == "together"
    assert repinnable_first_pass_route(moved) is None
    # The same pin without the fallback pin is the stale pin it always was: the
    # registry's provider takes it back, and nothing is served there.
    stale = run_like(FALLBACK, fallback=None)
    assert serving_route(stale) is None and sent_to_provider(stale) is None
    assert repinnable_first_pass_route(stale).provider == "baseten"
    # A fallback pin that is not the route's own (another provider, another
    # model, another route, extra keys) is no fallback: a rate limit moves nothing.
    for wrong in (
        {**PIN, "provider": "fireworks"},
        {**PIN, "model_id": "other/model"},
        {**PIN, "route_id": "first-pass-nemotron"},
        {**PIN, "extra": 1},
        {"provider": "together"},
    ):
        run = run_like(PRIMARY, fallback=wrong)
        assert pinned_fallback(run) is None
        assert turn_provider(run, at, rate_limited=True) is None
        assert run.dependencies["routes"][ROUTE] == PRIMARY and "route_repins" not in run.dependencies
        # A pin at that provider is served by nobody: its step blocks.
        elsewhere = run_like({"model_id": MODEL, "provider": "fireworks"}, fallback=wrong)
        assert serving_route(elsewhere) is None
    # A pin of another model is never moved, with or without a fallback.
    other = run_like({"model_id": "other/model", "provider": "baseten"})
    assert turn_provider(other, at, rate_limited=True) is None and serving_route(other) is None


def test_the_pin_turns_on_a_rate_limit_and_returns_on_any_failure():
    from specimen_digitization.application.first_pass import turn_provider

    at = datetime.now(timezone.utc)
    run = run_like(PRIMARY)
    # At the route's provider only a rate limit moves the pin.
    assert turn_provider(run, at, rate_limited=False) is None
    assert run.dependencies["routes"][ROUTE] == PRIMARY
    assert turn_provider(run, at, rate_limited=True) == "fallback"
    assert run.dependencies["routes"][ROUTE] == FALLBACK
    # At the fallback any failed attempt moves it back.
    assert turn_provider(run, at, rate_limited=False) == "primary"
    assert run.dependencies["routes"][ROUTE] == PRIMARY
    assert turn_provider(run, at, rate_limited=True) == "fallback"
    assert turn_provider(run, at, rate_limited=True) == "primary"
    assert moves(run) == [
        ("baseten", "together", RULE), ("together", "baseten", RULE),
        ("baseten", "together", RULE), ("together", "baseten", RULE),
    ]
    assert all(datetime.fromisoformat(move["at"]) == at for move in run.dependencies["route_repins"])


# ---- the workflow -----------------------------------------------------------


def test_a_rate_limited_first_pass_is_answered_by_the_second_provider(tmp_path, monkeypatch):
    from specimen_digitization.application.circuit_runtime import circuit_for
    from specimen_digitization.application.cost_ledger import call_rows

    workflow, principal, ident = fallback_lab(tmp_path, monkeypatch, "baseten=429;together=ok")
    began = workflow.clock()

    first = workflow.drain(principal, ident)
    step = comparison_step(first.run)
    # The refusal: the pin has moved, and the retry waits the ordinary backoff
    # (2 to 4 s after a first attempt), not the rate limit's 30 s floor: it is
    # not asking the provider that refused.
    assert (first.run.stage, first.run.blocker) == ("retry_scheduled", "model_rate_limited")
    assert first.run.dependencies["routes"][ROUTE] == FALLBACK
    assert first.run.circuit["provider"] == "baseten"
    wait = datetime.fromisoformat(first.run.next_retry_at) - began
    assert timedelta(seconds=2) <= wait < timedelta(seconds=30)
    # Each provider has its own circuit: the next attempt asks the fallback's.
    _, key = circuit_for(workflow, principal, first.run, step)
    assert key.provider == "together"
    assert key.storage_key != first.run.circuit["storage_key"]

    specimen = settle(workflow, principal, ident)[-1]
    run = specimen.run

    assert (run.stage, run.blocker) == ("finalized", None)
    assert sent(tmp_path) == ["baseten", "together"]
    # Within the attempt budget: the fallback's attempt is the step's second.
    assert run.attempts[step] == 2 <= run.profile.execution.max_attempts
    # Who answered: the decision's call, the cost rows, the audit events, the move.
    (decision,) = run.first_pass_decisions
    assert (decision.call.provider, decision.call.model_id, decision.call.route_id) == (
        "together", MODEL, ROUTE,
    )
    assert rows(run, step) == [
        (1, "failed", "refused", "baseten", "model_rate_limited"),
        (2, "completed", "computed", "together", None),
    ]
    assert audited(specimen, step) == ["baseten", "together"]
    assert moves(run) == [("baseten", "together", RULE)]
    assert not given_up_findings(run)
    # The cost meter's rows derive from these calls as before.
    derived = call_rows(
        principal.scope.organization_id, principal.scope.collection_id, specimen.id, run.id,
        run.paid_calls,
    )
    assert len(derived) == len(run.paid_calls)


def test_the_pin_holds_for_the_run_s_later_labels(tmp_path, monkeypatch):
    workflow, principal, ident = fallback_lab(
        tmp_path, monkeypatch, "baseten=429;together=ok", regions=2
    )

    run = settle(workflow, principal, ident)[-1].run

    assert (run.stage, run.blocker) == ("finalized", None)
    # The second label's first pass starts where the first one was answered.
    assert sent(tmp_path) == ["baseten", "together", "together"]
    assert sorted(d.call.provider for d in run.first_pass_decisions) == ["together", "together"]
    assert moves(run) == [("baseten", "together", RULE)]


def test_a_failure_at_the_second_provider_sends_the_next_attempt_back(tmp_path, monkeypatch):
    workflow, principal, ident = fallback_lab(tmp_path, monkeypatch, "baseten=429,ok;together=503")

    specimen = settle(workflow, principal, ident)[-1]
    run, step = specimen.run, comparison_step(specimen.run)

    assert (run.stage, run.blocker) == ("finalized", None)
    assert sent(tmp_path) == ["baseten", "together", "baseten"]
    assert run.attempts[step] == 3 == run.profile.execution.max_attempts
    assert run.first_pass_decisions[0].call.provider == "baseten"
    assert [(row[0], row[1], row[3]) for row in rows(run, step)] == [
        (1, "failed", "baseten"), (2, "failed", "together"), (3, "completed", "baseten"),
    ]
    assert audited(specimen, step) == ["baseten", "together", "baseten"]
    assert moves(run) == [("baseten", "together", RULE), ("together", "baseten", RULE)]


def test_both_providers_rate_limited_ends_within_the_attempt_budget(tmp_path, monkeypatch):
    workflow, principal, ident = fallback_lab(tmp_path, monkeypatch, "baseten=429;together=429")

    workflow.drain(principal, ident)
    later = workflow.clock() + timedelta(hours=1)
    workflow.clock = lambda: later
    back = workflow.drain(principal, ident).run
    # Back at the route's provider after the fallback's refusal, the wait is the
    # rate limit's again (its floor after a second attempt is 90 s): that
    # provider refused moments ago.
    assert (back.stage, back.dependencies["routes"][ROUTE]) == ("retry_scheduled", PRIMARY)
    assert datetime.fromisoformat(back.next_retry_at) - later >= timedelta(seconds=90)

    seen = settle(workflow, principal, ident)
    run, step = seen[-1].run, comparison_step(seen[-1].run)

    # Never a fourth attempt: the first pass is given up on, as before, and the
    # label goes to review with its readings.
    limit = run.profile.execution.max_attempts
    assert sent(tmp_path) == ["baseten", "together", "baseten"] and limit == 3
    assert run.attempts[step] == limit
    assert given_up_findings(run) == [
        ("first_pass_given_up", "warning", f"first_pass_given_up:{run.regions[0].id}:model_rate_limited")
    ]
    assert run.blocker is None and run.disposition == Disposition.REVIEW
    assert not run.first_pass_decisions
    # Every refusal costs nothing and names who refused.
    assert rows(run, step) == [
        (1, "failed", "refused", "baseten", "model_rate_limited"),
        (2, "failed", "refused", "together", "model_rate_limited"),
        (3, "failed", "refused", "baseten", "model_rate_limited"),
    ]
    # The last refusal turned the pin once more, for the run's later labels.
    assert moves(run) == [
        ("baseten", "together", RULE), ("together", "baseten", RULE), ("baseten", "together", RULE),
    ]


@pytest.mark.parametrize("status", [400, 404, 413, 422, 401, 403])
def test_a_refusal_that_would_block_at_the_route_s_provider_never_blocks_at_the_second(
    tmp_path, monkeypatch, caplog, status
):
    caplog.set_level(logging.WARNING, logger=WORKER_LOG)
    workflow, principal, ident = fallback_lab(
        tmp_path, monkeypatch, f"baseten=429,ok;together={status}"
    )

    seen = settle(workflow, principal, ident)
    run, step = seen[-1].run, comparison_step(seen[-1].run)

    # At the second provider it is a failed attempt, retried at the route's
    # provider; it is never the block it is at the route's own provider (below).
    # While it waits the run shows a retry cause the app knows.
    assert (seen[1].run.stage, seen[1].run.blocker) == ("retry_scheduled", "model_provider_error")
    assert seen[1].run.dependencies["routes"][ROUTE] == PRIMARY
    assert (run.stage, run.blocker) == ("finalized", None)
    assert sent(tmp_path) == ["baseten", "together", "baseten"]
    assert run.first_pass_decisions[0].call.provider == "baseten"
    assert [(row[0], row[1], row[3]) for row in rows(run, step)] == [
        (1, "failed", "baseten"), (2, "failed", "together"), (3, "completed", "baseten"),
    ]
    # The worker's log names the provider and the status of each failed attempt.
    assert [
        (line["attempt"], line["code"], line["blocker"], line["provider"])
        for line in failure_lines(caplog, step)
    ] == [
        ("1", "model_rate_limited", "model_rate_limited", "baseten"),
        ("2", f"{AT_FALLBACK}{status}", "model_provider_error", "together"),
    ]


def test_a_402_at_the_second_provider_is_named_in_the_log_and_the_next_attempt_goes_back(
    tmp_path, monkeypatch, caplog
):
    # 2026-10-18: the production token was answered HTTP 402 at Together. Whether
    # it still is cannot be checked from here (HARNESS.md section 5). If it is,
    # this is what a run does and what the worker's log says.
    caplog.set_level(logging.WARNING, logger=WORKER_LOG)
    workflow, principal, ident = fallback_lab(tmp_path, monkeypatch, "baseten=429,ok;together=402")

    seen = settle(workflow, principal, ident)
    run, step = seen[-1].run, comparison_step(seen[-1].run)

    assert (seen[1].run.stage, seen[1].run.blocker) == ("retry_scheduled", "model_provider_error")
    assert seen[1].run.dependencies["routes"][ROUTE] == PRIMARY
    assert (run.stage, run.blocker) == ("finalized", None)
    assert sent(tmp_path) == ["baseten", "together", "baseten"]
    assert run.attempts[step] == 3 == run.profile.execution.max_attempts
    assert [
        (line["attempt"], line["code"], line["blocker"], line["provider"])
        for line in failure_lines(caplog, step)
    ] == [
        ("1", "model_rate_limited", "model_rate_limited", "baseten"),
        ("2", f"{AT_FALLBACK}402", "model_provider_error", "together"),
    ]
    # The failed attempt's cost row names who it was sent to and its code. It
    # costs nothing, as a 402 to a call's first request does anywhere by the change
    # of 2026-12-19 (reliability.REFUSAL_HTTP_STATUSES); before, it stayed held in full.
    assert rows(run, step)[:2] == [
        (1, "failed", "refused", "baseten", "model_rate_limited"),
        (2, "failed", "refused", "together", f"{AT_FALLBACK}402"),
    ]


def test_a_402_at_the_route_s_own_provider_keeps_its_code_and_stays_there(
    tmp_path, monkeypatch, caplog
):
    caplog.set_level(logging.WARNING, logger=WORKER_LOG)
    workflow, principal, ident = fallback_lab(tmp_path, monkeypatch, "baseten=402,ok;together=ok")

    seen = settle(workflow, principal, ident)
    run, step = seen[-1].run, comparison_step(seen[-1].run)

    assert (run.stage, run.blocker) == ("finalized", None)
    assert sent(tmp_path) == ["baseten", "baseten"]
    assert [
        (line["attempt"], line["code"], line["blocker"], line["provider"])
        for line in failure_lines(caplog, step)
    ] == [("1", "model_provider_error", "model_provider_error", "baseten")]
    # It costs nothing there too, and is no rate limit: the pin never moves.
    assert rows(run, step)[0] == (1, "failed", "refused", "baseten", "model_provider_error")
    assert moves(run) == []


def test_a_failure_renamed_at_the_second_provider_keeps_what_it_says_about_cost():
    from pydantic_ai.exceptions import ModelHTTPError

    from specimen_digitization.application.domain import LookupStatus
    from specimen_digitization.application.first_pass import fallback_failure, waiting_blocker
    from specimen_digitization.application.reliability import AdapterFailure

    def failed(status, code, lookup, **kept):
        try:
            try:
                raise ModelHTTPError(status, ROUTE, body="provider_request_failed")
            except ModelHTTPError as error:
                raise AdapterFailure(code, lookup, **kept) from error
        except AdapterFailure as failure:
            return failure

    usage = {"input_tokens": 7, "output_tokens": 3}
    unpaid = fallback_failure(
        failed(402, "model_provider_error", LookupStatus.PROVIDER, usage=usage)
    )
    assert (unpaid.code, unpaid.status) == (f"{AT_FALLBACK}402", LookupStatus.PROVIDER)
    assert (unpaid.usage, unpaid.refused, unpaid.outcome_unknown) == (usage, False, False)
    # A 402 that answered the call's first request (reliability.run_agent_bounded
    # marks it refused) is still recorded at no cost under its new code.
    first = fallback_failure(failed(402, "model_provider_error", LookupStatus.PROVIDER, refused=True))
    assert (first.code, first.refused, first.usage) == (f"{AT_FALLBACK}402", True, None)
    rejected = fallback_failure(failed(400, "model_request_rejected", LookupStatus.POLICY))
    assert (rejected.code, rejected.status) == (f"{AT_FALLBACK}400", LookupStatus.PROVIDER)
    # A rate limit keeps its code, so it is still recorded at no cost and still
    # waits the rate limit's floor; a server error keeps its unknown outcome.
    for status, code, lookup, kept in (
        (429, "model_rate_limited", LookupStatus.RATE_LIMITED, {"refused": True}),
        (503, "model_provider_error", LookupStatus.PROVIDER, {"outcome_unknown": True}),
        (500, "model_provider_error", LookupStatus.PROVIDER, {"outcome_unknown": True}),
    ):
        assert fallback_failure(failed(status, code, lookup, **kept)) is None
    # So does a failure with no HTTP error behind it.
    assert fallback_failure(AdapterFailure("provider_timeout", LookupStatus.TIMEOUT)) is None
    assert [
        waiting_blocker(code)
        for code in (f"{AT_FALLBACK}402", f"{AT_FALLBACK}400", "model_rate_limited")
    ] == ["model_provider_error", "model_provider_error", "model_rate_limited"]


# ---- an attempt whose worker stopped before saving it ---------------------------


def test_an_attempt_lost_at_the_second_provider_is_a_failed_attempt_there(
    tmp_path, monkeypatch, caplog
):
    caplog.set_level(logging.WARNING, logger=WORKER_LOG)
    workflow, principal, ident = fallback_lab(tmp_path, monkeypatch, "baseten=429,ok;together=ok")
    stop_during_call(workflow, 2)

    first = workflow.drain(principal, ident).run
    assert (first.stage, first.dependencies["routes"][ROUTE]) == ("retry_scheduled", FALLBACK)
    later(workflow)
    intent = lost(workflow, principal, ident)
    # Nothing of the lost attempt was saved: the pin is where it was sent.
    assert intent.dependencies["routes"][ROUTE] == FALLBACK
    later(workflow)

    specimen = workflow.drain(principal, ident)
    run, step = specimen.run, comparison_step(specimen.run)

    # Settled as a failed attempt at the second provider: the pin moves back,
    # and the attempt's row, audit event and log line name who it was sent to.
    assert (run.stage, run.blocker) == ("retry_scheduled", "first_pass_result_lost")
    assert run.dependencies["routes"][ROUTE] == PRIMARY
    assert rows(run, step) == [
        (1, "failed", "refused", "baseten", "model_rate_limited"),
        (2, "failed", "reserved", "together", "first_pass_result_lost"),
    ]
    assert audited(specimen, step)[-1] == "together"
    last = failure_lines(caplog, step)[-1]
    assert (last["code"], last["provider"], last["attempt"]) == (
        "first_pass_result_lost", "together", "2",
    )

    specimen = settle(workflow, principal, ident)[-1]
    run = specimen.run
    assert (run.stage, run.blocker) == ("finalized", None)
    assert sent(tmp_path) == ["baseten", "together", "baseten"]
    assert run.attempts[step] == 3 == run.profile.execution.max_attempts
    assert run.first_pass_decisions[0].call.provider == "baseten"
    assert rows(run, step)[-1][:4] == (3, "completed", "computed", "baseten")
    assert moves(run) == [("baseten", "together", RULE), ("together", "baseten", RULE)]


def test_an_answer_the_ledger_settled_before_the_worker_stopped_names_the_second_provider(
    tmp_path, monkeypatch
):
    workflow, principal, ident = fallback_lab(tmp_path, monkeypatch, "baseten=429,ok;together=ok")
    stopped = stop_after_settling(monkeypatch)

    workflow.drain(principal, ident)
    later(workflow)
    lost(workflow, principal, ident)
    later(workflow)

    specimen = workflow.drain(principal, ident)
    run, step = specimen.run, comparison_step(specimen.run)

    # Together answered, the ledger was settled to that answer's cost, and the
    # run was never saved: the attempt is recorded failed at the settled cost
    # (lane_costs.record_settled), and names Together as any other row does.
    assert stopped
    assert (run.stage, run.blocker) == ("retry_scheduled", "first_pass_result_lost")
    assert run.dependencies["routes"][ROUTE] == PRIMARY
    assert rows(run, step)[-1] == (
        2, "failed", "computed", "together", "first_pass_result_lost",
    )
    assert audited(specimen, step)[-1] == "together"

    run = settle(workflow, principal, ident)[-1].run
    assert (run.stage, run.blocker) == ("finalized", None)
    assert sent(tmp_path) == ["baseten", "together", "baseten"]
    assert run.first_pass_decisions[0].call.provider == "baseten"


def test_a_lost_attempt_names_the_second_provider_after_the_route_drops_it(tmp_path, monkeypatch):
    from dataclasses import replace

    workflow, principal, ident = fallback_lab(tmp_path, monkeypatch, "baseten=429,ok;together=ok")
    stop_during_call(workflow, 2)

    workflow.drain(principal, ident)
    later(workflow)
    intent = lost(workflow, principal, ident)
    assert intent.dependencies["routes"][ROUTE] == FALLBACK
    # A release between the worker stopping and the recovery: the route names
    # no second provider any more, so the run's pin at Together is a stale pin
    # the step repairs (the same model at the registered provider) before it
    # settles the lost attempt.
    from types import MappingProxyType

    from specimen_digitization import model_gateway

    dropped = replace(HUGGINGFACE_ROUTES[ROUTE], fallback_provider=None)
    monkeypatch.setattr(
        model_gateway,
        "HUGGINGFACE_ROUTES",
        MappingProxyType({**HUGGINGFACE_ROUTES, ROUTE: dropped}),
    )
    later(workflow)

    specimen = workflow.drain(principal, ident)
    run, step = specimen.run, comparison_step(specimen.run)

    assert (run.stage, run.blocker) == ("retry_scheduled", "first_pass_result_lost")
    assert run.dependencies["routes"][ROUTE] == PRIMARY
    # The lost attempt went to Together, whatever the pin says by now.
    assert rows(run, step)[-1] == (2, "failed", "reserved", "together", "first_pass_result_lost")
    assert audited(specimen, step)[-1] == "together"
    assert moves(run) == [
        ("baseten", "together", RULE),
        ("together", "baseten", "first-pass-same-model-provider-repin-v1"),
    ]


def test_an_attempt_lost_at_the_route_s_own_provider_stays_there(tmp_path, monkeypatch):
    workflow, principal, ident = fallback_lab(tmp_path, monkeypatch, "baseten=ok;together=ok")
    stop_during_call(workflow, 1)

    lost(workflow, principal, ident)
    later(workflow)
    specimen = workflow.drain(principal, ident)
    run, step = specimen.run, comparison_step(specimen.run)

    assert (run.stage, run.blocker) == ("retry_scheduled", "first_pass_result_lost")
    assert run.dependencies["routes"][ROUTE] == PRIMARY and "route_repins" not in run.dependencies
    assert rows(run, step) == [(1, "failed", "reserved", "baseten", "first_pass_result_lost")]
    assert audited(specimen, step)[-1] == "baseten"

    run = settle(workflow, principal, ident)[-1].run
    assert (run.stage, run.blocker) == ("finalized", None)
    assert sent(tmp_path) == ["baseten", "baseten"]


def test_a_lost_attempt_of_a_run_without_the_second_provider_names_no_provider(
    tmp_path, monkeypatch, caplog
):
    caplog.set_level(logging.WARNING, logger=WORKER_LOG)
    workflow, principal, ident = fallback_lab(
        tmp_path, monkeypatch, "baseten=ok;together=ok", pin_fallback=False
    )
    stop_during_call(workflow, 1)

    lost(workflow, principal, ident)
    later(workflow)
    specimen = workflow.drain(principal, ident)
    run, step = specimen.run, comparison_step(specimen.run)

    assert (run.stage, run.blocker) == ("retry_scheduled", "first_pass_result_lost")
    assert rows(run, step) == [(1, "failed", "reserved", None, "first_pass_result_lost")]
    assert all("served_by" not in call for call in run.paid_calls)
    assert audited(specimen, step) and set(audited(specimen, step)) == {None}
    assert all("provider" not in line for line in failure_lines(caplog, step))


# ---- what does not change -----------------------------------------------------


def test_a_request_the_route_s_own_provider_rejects_still_blocks(tmp_path, monkeypatch):
    workflow, principal, ident = fallback_lab(tmp_path, monkeypatch, "baseten=400;together=ok")

    run = settle(workflow, principal, ident)[-1].run

    assert (run.stage, run.blocker) == ("processing_blocked", "model_request_rejected")
    assert sent(tmp_path) == ["baseten"]
    assert run.dependencies["routes"][ROUTE] == PRIMARY and "route_repins" not in run.dependencies


def test_a_provider_error_at_the_route_s_provider_is_retried_there(tmp_path, monkeypatch):
    workflow, principal, ident = fallback_lab(tmp_path, monkeypatch, "baseten=503,ok;together=ok")

    run = settle(workflow, principal, ident)[-1].run

    assert (run.stage, run.blocker) == ("finalized", None)
    assert sent(tmp_path) == ["baseten", "baseten"]
    assert run.first_pass_decisions[0].call.provider == "baseten"
    assert run.dependencies["routes"][ROUTE] == PRIMARY and "route_repins" not in run.dependencies


def test_a_run_pinned_without_the_second_provider_never_uses_it(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger=WORKER_LOG)
    workflow, principal, ident = fallback_lab(
        tmp_path, monkeypatch, "baseten=429,429,ok;together=ok", pin_fallback=False
    )
    began = workflow.clock()

    first = workflow.drain(principal, ident)
    # As before: the same provider, after the rate limit's wait.
    assert first.run.dependencies["routes"][ROUTE] == PRIMARY
    assert datetime.fromisoformat(first.run.next_retry_at) - began >= timedelta(seconds=30)

    specimen = settle(workflow, principal, ident)[-1]
    run, step = specimen.run, comparison_step(specimen.run)

    assert (run.stage, run.blocker) == ("finalized", None)
    assert sent(tmp_path) == ["baseten", "baseten", "baseten"]
    assert PIN_KEY not in run.dependencies and "route_repins" not in run.dependencies
    # Its cost rows and audit events are the ones it always wrote.
    assert all("served_by" not in call for call in run.paid_calls)
    assert audited(specimen, step) == [None, None, None]
    lines = failure_lines(caplog, step)
    assert len(lines) == 2 and all("provider" not in line for line in lines)


def test_a_first_pass_that_is_not_an_ordinary_one_never_moves_its_pin(tmp_path, monkeypatch):
    """The evidence pilot's first pass is not ordinary
    (reliability.first_pass_failure_is_recoverable): the workflow's own test of
    that decides, here answered no for a run that pinned the second provider."""
    from specimen_digitization.application import workflow as workflow_module

    workflow, principal, ident = fallback_lab(tmp_path, monkeypatch, "baseten=429,ok;together=ok")
    monkeypatch.setattr(workflow_module, "first_pass_failure_is_recoverable", lambda run, step: False)

    run = settle(workflow, principal, ident)[-1].run

    assert run.dependencies[PIN_KEY] == PIN  # Pinned, as for any new run; never used.
    assert sent(tmp_path) == ["baseten", "baseten"]
    assert run.dependencies["routes"][ROUTE] == PRIMARY and "route_repins" not in run.dependencies


def test_an_evidence_pilot_begun_before_the_second_provider_resumes(tmp_path, monkeypatch):
    from specimen_digitization.application.storage import digest
    from test_evidence_pilot import pilot

    repo, principal, subject, _launch, workflow, _calls = pilot(tmp_path, monkeypatch)
    begun = workflow.step(principal, subject.id)
    assert PIN_KEY in begun.run.dependencies
    # The run as the code before this change stored it: no such key, and its
    # marker over those pins.
    pins = {
        key: value
        for key, value in begun.run.dependencies.items()
        if key not in (PIN_KEY, "evidence_pilot")
    }
    marker = {**begun.run.dependencies["evidence_pilot"], "runtime_pins_sha256": digest(pins)}
    begun.run.dependencies = {**pins, "evidence_pilot": marker}
    repo.save(principal, begun, begun.version, "pinned-before-the-second-provider", digest(marker))

    resumed = workflow.step(principal, subject.id)

    assert resumed.run.blocker is None and PIN_KEY not in resumed.run.dependencies
    assert resumed.run.dependencies["evidence_pilot"] == marker


def test_an_evidence_pilot_begun_with_the_second_provider_resumes(tmp_path, monkeypatch):
    from test_evidence_pilot import pilot

    _repo, principal, subject, _launch, workflow, _calls = pilot(tmp_path, monkeypatch)
    begun = workflow.step(principal, subject.id)

    resumed = workflow.step(principal, subject.id)

    assert resumed.run.blocker is None
    assert resumed.run.dependencies[PIN_KEY] == begun.run.dependencies[PIN_KEY]
