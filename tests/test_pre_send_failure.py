"""A model call that failed before it was sent is a known failure.

On 2026-11-25 the Hub's provider mapping came back empty, so huggingface_hub
refused every call with ``ValueError("Model ... is not supported by provider
...")`` before sending anything. PrivateProviderModel made that the opaque
``RuntimeError("provider_request_failed")``, the model child could not map it,
and the workflow recorded the parse step of specimen #105526325 as
``external_outcome_unknown``, which no action could clear once the run was
cancelled. Now the inference client reports when it hands a request to the
network, a failure before that is ``model_request_not_sent`` with a known
outcome, and an administrator may start a new run in place of a cancelled run
an unknown outcome blocks.
"""

import asyncio

import httpx
import pytest
from huggingface_hub import AsyncInferenceClient
from pydantic_ai import Agent
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.providers.huggingface import HuggingFaceProvider
from pydantic_ai.usage import UsageLimits

from specimen_digitization.application.reliability import (
    AdapterFailure,
    run_agent_bounded,
)
from specimen_digitization.field_research.experts import ClientTimeouts
from specimen_digitization.model_gateway import (
    ArgumentPreservingHuggingFaceModel,
    HuggingFaceModelGateway,
    SendReportingInferenceClient,
)
from specimen_digitization.provider_privacy import (
    PrivateProviderModel,
    ProviderRequestNotSent,
)

MODEL = "example-org/example-vl-model"


def provider_model(client_class=SendReportingInferenceClient):
    """A model on a provider transport, as the routes were on 2026-11-25."""
    client = client_class(provider="novita", api_key="hf_fixture")
    return ArgumentPreservingHuggingFaceModel(
        MODEL, provider=HuggingFaceProvider(hf_client=client, api_key="hf_fixture")
    )


def call(model):
    agent = Agent(PrivateProviderModel(ClientTimeouts(model)), output_type=str)
    return run_agent_bounded(
        agent, "Read the label.", timeout_seconds=30, usage_limits=UsageLimits()
    )


@pytest.fixture
def empty_mapping(monkeypatch):
    """The Hub lists no provider for the model (2026-11-25)."""
    from huggingface_hub.inference._providers import _common

    monkeypatch.setattr(_common, "_fetch_inference_provider_mapping", lambda model: [])


@pytest.fixture
def no_network(monkeypatch):
    """Fail the test if anything reaches the network."""

    async def refuse(self, request):
        raise AssertionError("a request reached the network")

    monkeypatch.setattr(httpx.AsyncClient, "send", refuse)


def test_an_empty_provider_mapping_is_a_known_failure(empty_mapping, no_network):
    with pytest.raises(AdapterFailure) as raised:
        call(provider_model())

    failure = raised.value
    assert failure.code == "model_request_not_sent"
    assert failure.outcome_unknown is False
    # A provider failure is retried (reliability.failure_is_retryable); its
    # reservation stays in full, as for every failure but a first-request refusal.
    assert failure.status.value == "provider_error"
    assert failure.refused is False
    # The provider's message never crosses: only the sanitized class does.
    assert isinstance(failure.__cause__, ProviderRequestNotSent)
    assert "not supported" not in str(failure.__cause__)
    assert failure.__cause__.__cause__ is None


def test_a_failure_after_the_send_stays_unknown(monkeypatch):
    async def dropped(self, request, **kwargs):
        raise httpx.ConnectError("connection dropped")

    monkeypatch.setattr(httpx.AsyncClient, "send", dropped)

    from huggingface_hub.inference._providers import _common
    from huggingface_hub.inference._providers._common import InferenceProviderMapping

    monkeypatch.setattr(
        _common,
        "_fetch_inference_provider_mapping",
        lambda model: [
            InferenceProviderMapping(
                provider="novita",
                hf_model_id=model,
                providerId=model,
                status="live",
                task="conversational",
            )
        ],
    )

    # Not an AdapterFailure: the model child cannot map it, so the parent
    # keeps the outcome unknown (model_runtime.child_without_answer).
    with pytest.raises(RuntimeError, match="^provider_request_failed$") as raised:
        call(provider_model())
    assert not isinstance(raised.value, (AdapterFailure, ProviderRequestNotSent))


def test_a_timeout_after_the_send_stays_unknown(monkeypatch):
    async def slow(self, *args, **kwargs):
        from specimen_digitization.provider_privacy import request_sending

        request_sending()
        raise httpx.ReadTimeout("no answer")

    monkeypatch.setattr(AsyncInferenceClient, "_inner_post", slow)
    monkeypatch.setattr(
        "huggingface_hub.inference._providers._common.TaskProviderHelper._prepare_mapping_info",
        lambda self, model: type(
            "Mapping", (), {"provider_id": model, "adapter_weights_path": None}
        )(),
    )

    with pytest.raises(AdapterFailure) as raised:
        call(provider_model())
    assert raised.value.code == "provider_deadline_outcome_unknown"
    assert raised.value.outcome_unknown is True


def test_a_client_that_does_not_report_its_send_stays_unknown(empty_mapping, no_network):
    """Only a client that reports its send can prove a request unsent."""
    with pytest.raises(RuntimeError, match="^provider_request_failed$") as raised:
        call(provider_model(AsyncInferenceClient))
    assert not isinstance(raised.value, (AdapterFailure, ProviderRequestNotSent))


def test_a_model_without_the_client_stays_unknown():
    def broken(messages, info):
        raise ValueError("an error inside a model with no reporting client")

    with pytest.raises(RuntimeError, match="^provider_request_failed$") as raised:
        call(FunctionModel(broken))
    assert not isinstance(raised.value, AdapterFailure)


def test_a_wrapper_over_a_wrapper_keeps_the_known_failure(empty_mapping, no_network):
    """The research gateway wraps a PrivateProviderModel in another."""
    agent = Agent(
        PrivateProviderModel(PrivateProviderModel(ClientTimeouts(provider_model()))),
        output_type=str,
    )
    with pytest.raises(AdapterFailure) as raised:
        run_agent_bounded(
            agent, "Read the label.", timeout_seconds=30, usage_limits=UsageLimits()
        )
    assert raised.value.code == "model_request_not_sent"


def test_concurrent_requests_report_their_own_send(monkeypatch):
    """One request's send never marks another's: each holds its own record."""
    from specimen_digitization.provider_privacy import (
        _CURRENT_SEND,
        _Send,
        request_began,
        request_sending,
    )

    async def one(sends):
        send = _Send()
        token = _CURRENT_SEND.set(send)
        try:
            request_began()
            await asyncio.sleep(0)
            if sends:
                request_sending()
            await asyncio.sleep(0)
            return send.began, send.sending
        finally:
            _CURRENT_SEND.reset(token)

    async def both():
        return await asyncio.gather(one(True), one(False))

    assert asyncio.run(both()) == [(True, True), (True, False)]


def test_every_gateway_route_uses_the_reporting_client():
    gateway = HuggingFaceModelGateway(token="hf_fixture")
    for route_id in gateway.routes:
        model = gateway.model_for(route_id)
        assert isinstance(model.client, SendReportingInferenceClient), route_id


# A cancelled run an unknown outcome blocks: an administrator starts a new run.


def test_an_admin_starts_a_new_run_in_place_of_a_cancelled_unknown_run(tmp_path):
    from test_reconcile_unknown_outcome import (
        ROUTES,
        SCOPE,
        UNKNOWN,
        RecordingDispatcher,
        act,
        actions_of,
        admin,
        blocked_run,
    )

    repo, _, blocked = blocked_run(tmp_path, "transcribe:" + ROUTES[0])
    dispatcher = RecordingDispatcher()
    c = admin(tmp_path, dispatcher)
    # Blocked but not cancelled: no new run, for an administrator too.
    assert "reprocess" not in actions_of(c, blocked.id)
    assert act(c, blocked.id, "reprocess", "early").status_code == 409
    assert act(c, blocked.id, "cancel", "cancel-1").status_code == 200
    cancelled = repo.get(SCOPE, blocked.id)
    assert (cancelled.run.stage, cancelled.run.blocker) == ("cancelled", UNKNOWN)
    assert actions_of(c, blocked.id).count("reprocess") == 1
    # Retry and resume would run the blocked step again: still refused.
    assert not {"retry", "resume"}.intersection(actions_of(c, blocked.id))

    response = act(c, blocked.id, "reprocess", "reprocess-1")

    assert response.status_code == 200, response.text
    saved = repo.get(SCOPE, blocked.id)
    assert saved.run.id != cancelled.run.id
    assert saved.run.blocker is None
    assert saved.run.stage == "pending"
    # The cancelled run is kept as it was, with its blocker and unknown spend.
    old = saved.previous_runs[-1]
    assert old.id == cancelled.run.id
    assert (old.stage, old.blocker) == ("cancelled", UNKNOWN)
    assert old.usage == cancelled.run.usage
    assert saved.audit[-1].action == "reprocess"
    assert dispatcher.calls == 1


@pytest.mark.parametrize("role", ["operator", "reviewer", "manager"])
def test_only_an_admin_starts_a_new_run_in_place_of_an_unknown_one(tmp_path, role):
    from test_reconcile_unknown_outcome import (
        ROUTES,
        SCOPE,
        act,
        actions_of,
        admin,
        blocked_run,
    )

    repo, _, blocked = blocked_run(tmp_path, "transcribe:" + ROUTES[0])
    c = admin(tmp_path, role=role)
    assert act(c, blocked.id, "cancel", "cancel-1").status_code == 200
    cancelled = repo.get(SCOPE, blocked.id)
    assert "reprocess" not in actions_of(c, blocked.id)
    assert act(c, blocked.id, "reprocess", "reprocess-1").status_code == 409
    assert repo.get(SCOPE, blocked.id).version == cancelled.version


def test_a_live_lease_keeps_the_cancelled_unknown_run(tmp_path):
    from datetime import datetime, timedelta, timezone

    from test_reconcile_unknown_outcome import (
        ROUTES,
        SCOPE,
        act,
        actions_of,
        admin,
        blocked_run,
        mutate,
    )

    repo, _, blocked = blocked_run(tmp_path, "transcribe:" + ROUTES[0])
    c = admin(tmp_path)
    assert act(c, blocked.id, "cancel", "cancel-1").status_code == 200
    until = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()

    def lease(run):
        run.lease_until = until

    leased = mutate(repo, blocked.id, lease, "lease")
    assert "reprocess" not in actions_of(c, blocked.id)
    assert act(c, blocked.id, "reprocess", "reprocess-1").status_code == 409
    assert repo.get(SCOPE, blocked.id).version == leased.version
