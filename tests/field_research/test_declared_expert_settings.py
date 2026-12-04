"""What each request of a field expert carries, by profile: the insect experts' settings are
the ones they always sent, and a profile that declares its own fields asks for low reasoning
effort and a larger answer limit (experts.model_settings)."""

from __future__ import annotations

import logging

import pytest
from pydantic_ai.messages import ModelResponse
from pydantic_ai.models.function import FunctionModel
from test_declared_catalogue_holds import DECLARED, FOSSILS, KEY, answer, ask, four, offered
from test_experts import FakeTools, Script, call, resolve, task

from specimen_digitization.application.collection_profiles import insects_registry, published_registry
from specimen_digitization.field_research import budget, experts
from specimen_digitization.field_research import step as field_step

INSECT_SETTINGS = {"max_tokens": 2048, "temperature": 0}
DECLARED_SETTINGS = {"max_tokens": 4096, "temperature": 0, "extra_body": {"reasoning_effort": "low"}}


def test_an_insect_experts_request_carries_what_it_always_did():
    script = Script({"outcome": "label_lacks_field"})
    resolve(script, task("taxon"))
    assert dict(script.seen[0][1].model_settings) == INSECT_SETTINGS == dict(experts.MODEL_SETTINGS)
    for profile in (None, *insects_registry().profiles, *(p for p in published_registry().profiles if not p.declares_fields)):
        assert dict(experts.model_settings(profile)) == INSECT_SETTINGS
        assert experts.max_output_tokens(profile) == budget.DEFAULT_MAX_TOKENS == 2048


@pytest.mark.parametrize("profile", DECLARED.values(), ids=DECLARED)
def test_a_declared_profiles_experts_ask_for_low_reasoning_and_a_larger_answer(profile):
    assert dict(experts.model_settings(profile)) == DECLARED_SETTINGS
    assert experts.max_output_tokens(profile) == 4096


def test_a_declared_experts_request_carries_those_settings_and_is_reserved_at_them(monkeypatch):
    reserved = []
    reserve = budget.CostMeter.reserve

    async def recording(self, input_tokens, output_tokens):
        reserved.append(output_tokens)
        return await reserve(self, input_tokens, output_tokens)

    monkeypatch.setattr(budget.CostMeter, "reserve", recording)
    script = Script(call("check_catalog_number", literal="P 10018"), answer("P 10018"))
    outcome = ask(script, FOSSILS, KEY, four("P 10018", "P 10018"), offered("P 10018", "P 10018"))
    assert outcome.answer is not None and outcome.answer.outcome == "resolved"
    assert [dict(info.model_settings) for _, info in script.seen] == [DECLARED_SETTINGS] * 2
    assert reserved == [4096, 4096]


def test_a_routes_own_request_option_wins_over_the_declared_default():
    """Pydantic AI replaces a model's `extra_body` with the agent's: the route's measured
    options (model_gateway request_options) are carried into the agent's and kept."""
    routed = FunctionModel(lambda messages, info: ModelResponse(parts=[]),
        settings={"extra_body": {"reasoning_effort": "medium", "top_k": 1}})
    assert dict(experts.model_settings(FOSSILS, routed)) == {**DECLARED_SETTINGS,
        "extra_body": {"reasoning_effort": "medium", "top_k": 1}}
    assert dict(experts.model_settings(None, routed)) == INSECT_SETTINGS


def test_one_request_is_priced_at_the_profiles_own_answer_limit():
    """The step asks whether one more request fits what is left (step.one_request_micros) at
    the limit the meter reserves: 48,512 input tokens, and 2,048 or 4,096 output tokens."""
    price = FOSSILS.processing.price_list.models[FOSSILS.harness_route]
    meter = field_step.cost_meter(0, price)
    insect = published_registry().profiles[0]
    assert not insect.declares_fields
    assert field_step.one_request_micros(price) == field_step.one_request_micros(price, insect) == meter.cost(48_512, 2048)
    assert field_step.one_request_micros(price, FOSSILS) == meter.cost(48_512, 4096)
    # At the published DeepSeek price: USD 0.010932 and USD 0.012160 a request at most.
    assert (meter.cost(48_512, 2048), meter.cost(48_512, 4096)) == (10_932, 12_160)


def _reasoning_only(messages, info):
    """What 80 of 533 expert requests returned in the paid sample of 2026-12-03: nothing but
    hidden reasoning when the provider stopped the answer at its token limit."""
    return ModelResponse(parts=[], finish_reason="length")


def test_an_answer_cut_off_inside_its_reasoning_is_logged_apart_from_one_cut_off_in_its_call(caplog):
    with caplog.at_level(logging.WARNING, logger="specimen_digitization.field_research.experts"):
        outcome = resolve(Script(_reasoning_only), task("taxon"), FakeTools())
    assert outcome.answer is not None and outcome.answer.explanation == experts.UNCHECKED
    assert "error=UnexpectedModelBehavior cause=token_limit_before_answer retries=none" in caplog.text
