"""Each label's upright turn (application/upright.py, upright_step.py).

Measured by the collections program (2026-12-04): 54 of 60 Economic Geology label photos were
shot sideways, and 29 of the 60 cleared without a person once turned upright, against 3 as
shot. The step decides each label's turn after segmentation, under a profile that turns it
on, and stores it on the region, so every later crop is upright. These tests pin: the rule
that decides, the panels a reader is shown, the profile setting, the step's lifecycle and
what it records of its cost, that a sideways label reaches every reader upright through the
workflow's own steps, that a person's regions are never asked, and that a profile without
the setting (the insect profile) runs exactly as before.
"""

from __future__ import annotations

import hashlib
import io
import json
from datetime import datetime, timedelta, timezone

import pytest
import test_step as rig_module
from PIL import Image
from test_step import make_specimen

from specimen_digitization.application import bounded_effect, lane_allowance, tenant_budget, upright, upright_step
from specimen_digitization.application.collection_profiles import (
    CollectionProfile,
    UprightRule,
    preview_registry,
    published_registry,
)
from specimen_digitization.application.domain import ExecutionPolicy, Region, Run
from specimen_digitization.application.integrity import verify_evidence
from specimen_digitization.application.label_coverage import WHOLE_FRAME
from specimen_digitization.application.lane_costs import model_cost
from specimen_digitization.application.region_pixels import region_png
from specimen_digitization.application.storage import LocalBlobs, SQLiteRepository
from specimen_digitization.application.workflow import Workflow, crop_bytes

PUBLISHED = published_registry(environ={})
PREVIEW = preview_registry(PUBLISHED)
DECLARED = {profile.id: profile for profile in PREVIEW.profiles if profile.declares_fields}
INSECTS = [profile for profile in PUBLISHED.profiles if not profile.declares_fields]
GEOLOGY = DECLARED["geology_economic_geology_meteorites_labels"]
ROUTE = "handwriting-qwen"
RULE = {"version": "upright-turn-v1", "route": ROUTE, "max_regions": 6}
WORDS = "Cat. No. 20795 Department of Geology"
USAGE = {"input_tokens": 2400, "output_tokens": 40}
NOON = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)


def reply(panel, *, certain=True, words=WORDS, usage=USAGE, requests=1):
    return upright.Reply(answer=upright.PanelAnswer(panel=panel, certain=certain, words=words),
        usage=dict(usage) if usage else None, requests=requests, record={"model_id": "test"})


def upright_label():
    """A label 60 by 24 as a person holds it to read: a black bar at its top left and a blue
    block at its bottom right, so each of its four turns is a different picture."""
    image = Image.new("RGB", (60, 24), "white")
    image.paste((0, 0, 0), (2, 2, 30, 8))
    image.paste((0, 0, 255), (50, 16, 58, 22))
    return image


def lying(turns_needed):
    """The label as a photo holds it when `turns_needed` quarter turns clockwise stand it upright."""
    image = upright_label()
    for _ in range(turns_needed):
        image = image.transpose(Image.Transpose.ROTATE_90)  # A quarter turn counter-clockwise.
    return image


def photo(turns_needed=1, at=(40, 30)):
    """A 160 by 120 photo with the label lying in it, and the label's box."""
    canvas = Image.new("RGB", (160, 120), (128, 128, 128))
    label = lying(turns_needed)
    canvas.paste(label, at)
    return canvas, (at[0], at[1], label.width, label.height)


def pixels(png: bytes):
    image = Image.open(io.BytesIO(png)).convert("RGB")
    return image.size, image.tobytes()


def same_picture(png: bytes, image) -> bool:
    return pixels(png) == (image.size, image.convert("RGB").tobytes())


# ---------------------------------------------------------------- the rule that decides


@pytest.mark.parametrize(("first", "confirm", "expected"), [
    # As the photo holds it, named confidently: no second call is needed.
    (reply(1), None, (0, "high", True, None)),
    # A turn counts when the confirming call names it too. Its panels are the two other
    # turns, the named turn, as shot: the named turn is its Panel 3.
    (reply(2), reply(3), (1, "high", True, None)),
    (reply(3), reply(3), (2, "high", True, None)),
    (reply(4), reply(3), (3, "high", True, None)),
    # Not confirmed: no second call, as shot named, another turn named, an unsure answer,
    # no words, a call that failed.
    (reply(4), None, (3, "low", False, "not_confirmed")),
    (reply(4), reply(4), (3, "low", False, "not_confirmed")),
    (reply(4), reply(1), (3, "low", False, "not_confirmed")),
    (reply(4), reply(2), (3, "low", False, "not_confirmed")),
    (reply(4), reply(3, certain=False), (3, "low", False, "not_confirmed")),
    (reply(4), reply(3, words=""), (3, "low", False, "not_confirmed")),
    (reply(4), reply(0, words=""), (3, "low", False, "not_confirmed")),
    (reply(4), upright.Reply(code="provider_deadline_outcome_unknown"), (3, "low", False, "not_confirmed")),
    (reply(4), upright.Reply(code="no_time_left", sent=False), (3, "low", False, "not_confirmed")),
    # A first answer that is not confident names nothing, whatever follows.
    (reply(0, words=""), None, (None, "none", False, "cannot_tell")),
    (reply(2, certain=False), reply(3), (1, "low", False, "not_certain")),
    (reply(4, words=""), reply(3), (3, "low", False, "no_words_read")),
    (reply(4, words="a . -"), None, (3, "low", False, "no_words_read")),
    (reply(4, words="Geology"), None, (3, "low", False, "no_words_read")),
    (upright.Reply(code="provider_deadline_outcome_unknown"), None, (None, "none", False, "provider_deadline_outcome_unknown")),
    (upright.Reply(), None, (None, "none", False, "no_answer")),
])
def test_a_turn_is_applied_only_when_two_confident_answers_name_it(first, confirm, expected):
    decision = upright.decide("region-1", first, confirm)
    assert (decision.turns, decision.confidence, decision.applied, decision.code) == expected
    assert decision.region_id == "region-1"
    # Whatever is not applied leaves the label as every run read it before.
    assert decision.applied is (decision.confidence == "high")


@pytest.mark.parametrize("turn", (1, 2, 3))
def test_the_confirming_call_shows_the_named_turn_third_and_as_shot_last(turn):
    order = upright.confirm_order(turn)
    assert sorted(order) == [0, 1, 2, 3] and order[2:] == (turn, 0) and order != upright.FIRST_ORDER
    # The measured order (upright-orders-1, its "confirm" arm): the two other turns first.
    assert order == {1: (2, 3, 1, 0), 2: (1, 3, 2, 0), 3: (1, 2, 3, 0)}[turn]
    assert upright.valid_order(order) and upright.valid_order(upright.FIRST_ORDER)
    # No other order is one a call may show, whatever its numbers are made of.
    for wrong in ((3, 2, 1, 0), (0, turn), (turn, 0), order[:3], (*order, 0), tuple(float(n) for n in order),
            tuple(bool(n) if n < 2 else n for n in upright.FIRST_ORDER)):
        assert not upright.valid_order(wrong)
    # The turn an answer names is read through the order its panels were shown in.
    assert upright.named_turn(reply(3), order) == turn and upright.named_turn(reply(4), order) == 0
    assert upright.named_turn(reply(1), order) not in (turn, 0)
    assert upright.named_turn(reply(turn + 1)) == turn
    for unsure in (reply(3, certain=False), reply(3, words="Geology"), reply(0, words=""), upright.Reply(code="x"), None):
        assert upright.named_turn(unsure, order) is None


def test_the_answer_names_a_panel_or_none_and_nothing_else():
    with pytest.raises(ValueError):
        upright.PanelAnswer(panel=5, certain=True, words="x")
    with pytest.raises(ValueError):
        upright.PanelAnswer(panel=-1, certain=True, words="x")
    with pytest.raises(ValueError):
        upright.PanelAnswer.model_validate({"panel": 1, "certain": True, "words": "x", "turn": 2})


# ---------------------------------------------------------------- the panels


@pytest.mark.parametrize("turns_needed", range(4))
def test_each_panel_is_what_a_reader_is_sent_under_that_turn(turns_needed):
    canvas, (x, y, width, height) = photo(turns_needed)
    region = Region(asset_id="a", x=x, y=y, width=width, height=height, order=0, method="sam3", version="1")
    shown = upright.panels(canvas, region)
    assert len(shown) == upright.PANELS == 4
    for turn, panel in enumerate(shown):
        # Small enough not to be fitted: the reader's own crop under that turn, pixel for pixel.
        turned = region.model_copy(update={"rotation_quarter_turns": turn})
        assert pixels(panel) == pixels(region_png(canvas, turned))
    # The panel the label stands upright in is the one its turn names: Panel k is turn k - 1.
    assert same_picture(shown[turns_needed], upright_label())
    assert [same_picture(panel, upright_label()) for panel in shown].count(True) == 1


def test_a_large_label_is_fitted_inside_the_panel_side_and_never_enlarged():
    canvas = Image.new("RGB", (3000, 1200), "white")
    canvas.paste((0, 0, 0), (100, 100, 900, 300))
    region = Region(asset_id="a", x=0, y=0, width=3000, height=1200, order=0, method="sam3", version="1")
    sizes = [Image.open(io.BytesIO(panel)).size for panel in upright.panels(canvas, region)]
    assert sizes == [(768, 307), (307, 768), (768, 307), (307, 768)]
    assert max(sizes[0]) == upright.PANEL_SIDE
    small = Region(asset_id="a", x=0, y=0, width=200, height=80, order=0, method="sam3", version="1")
    assert Image.open(io.BytesIO(upright.panels(canvas, small)[0])).size == (200, 80)


def test_the_request_names_each_panel_before_its_picture():
    from pydantic_ai import BinaryContent

    parts = upright.request_parts([b"one", b"two", b"three", b"four"])
    assert [part for part in parts if isinstance(part, str)] == [
        "Which panel shows the label upright?", "Panel 1:", "Panel 2:", "Panel 3:", "Panel 4:"]
    assert [part.data for part in parts if isinstance(part, BinaryContent)] == [b"one", b"two", b"three", b"four"]
    assert all(part.media_type == "image/png" for part in parts if isinstance(part, BinaryContent))


# ---------------------------------------------------------------- the profile setting and its cost


def test_the_nine_declared_profiles_turn_it_on_and_the_insect_profile_cannot():
    assert len(DECLARED) == 9 and INSECTS
    for profile in DECLARED.values():
        assert profile.processing.upright == UprightRule(route=ROUTE, max_regions=6)
        assert profile.processing.upright.route in profile.model_routes
    for profile in INSECTS:
        assert profile.processing.upright is None
        raw = profile.model_dump(mode="json")
        # The setting is no part of the insect profile's stored form: its digest is unchanged.
        assert "upright" not in raw["processing"]
        raw["processing"]["upright"] = RULE
        with pytest.raises(ValueError, match="only a profile that declares its fields"):
            CollectionProfile.model_validate(raw)
    raw = GEOLOGY.model_dump(mode="json")
    raw["processing"]["upright"] = dict(RULE, route="first-pass-glm")
    with pytest.raises(ValueError, match="one of the profile's readers"):
        CollectionProfile.model_validate(raw)
    raw["processing"]["upright"] = dict(RULE, max_regions=7)
    with pytest.raises(ValueError):
        CollectionProfile.model_validate(raw)


def test_a_policy_and_a_run_without_the_setting_store_no_trace_of_it():
    assert "upright" not in ExecutionPolicy().model_dump(mode="json")
    assert "upright" not in Run().model_dump(mode="json")
    assert ExecutionPolicy(upright=RULE).model_dump(mode="json")["upright"] == RULE


def test_queueing_a_run_copies_the_setting_from_its_profile_and_only_then():
    from test_lane_profile import USER
    from test_lane_trigger import specimen_with

    from specimen_digitization.application.api import SYNTHETIC_COLLECTION
    from specimen_digitization.application.domain import Profile
    from specimen_digitization.application.lane import queue

    insect = specimen_with(Run(profile=Profile(synthetic=False)))
    queue(insect, published_registry({SYNTHETIC_COLLECTION: "insects"}, environ={}), USER)
    assert insect.run.profile.execution.upright is None
    assert "upright" not in insect.run.model_dump(mode="json")["profile"]["execution"]

    geology = specimen_with(Run(profile=Profile(synthetic=False)))
    # The program's one ledger stays the insect collection's, bound to a collection of its own.
    bindings = {SYNTHETIC_COLLECTION: "geology", "0b8f6a0e-3c56-4d0b-9d5e-1f2a3b4c5d6e": "insects"}
    queue(geology, preview_registry(published_registry(bindings, environ={})), USER)
    assert geology.run.profile.execution.upright == RULE


def test_one_call_is_sized_at_its_worst_case_under_the_routes_own_price():
    prices = GEOLOGY.processing.price_list.model_dump(mode="json")
    price = prices["models"][ROUTE]
    bound = upright.call_bound_micros(price)
    # Both requests at four full panels, the prompt and the answer's cap cost no more.
    tokens = 4 * (upright.PANEL_SIDE // price["image_tokens"]["pixels_per_token"]) ** 2 + upright.prompt_tokens()
    worst = model_cost(prices, ROUTE, upright.REQUESTS * tokens, upright.REQUESTS * upright.OUTPUT_CAP)
    assert 0 < worst <= bound < 10_000
    # The request is sent whole whatever input cap the price row names: it lowers nothing.
    assert upright.call_bound_micros({**price, "max_input_tokens": 1}) == bound
    # A route with no documented image-token rule, or no context length, cannot be sized.
    assert upright.call_bound_micros({k: v for k, v in price.items() if k != "image_tokens"}) is None
    assert upright.call_bound_micros({k: v for k, v in price.items() if k != "context_tokens"}) is None
    assert upright.call_bound_micros(None) is None


# ---------------------------------------------------------------- the step, through the workflow


class Asked(rig_module.SeeingFirstPass):
    """The rig's adapters with a label finder that returns `boxes`, the upright turn's first
    calls answered from `replies` in order, its confirming calls from `confirms` (when None
    each confirms: Panel 3 is the named turn, upright.confirm_order), and readers that keep
    the crop each was sent (workflow.crop_bytes, as production's reader cuts it)."""

    def __init__(self, blobs, boxes, replies, confirms=None):
        super().__init__(blobs, rig_module.TEXT)
        self.boxes, self.replies = boxes, list(replies)
        self.confirms = None if confirms is None else list(confirms)
        self.asked, self.confirmed, self.read = [], [], []

    def segment(self, specimen):
        answer = {"cross_check": {"concept": "text", "detections": []}}
        raw = json.dumps(answer, sort_keys=True).encode()
        specimen.run.segmentation = dict(answer, validation="valid", input_sha256=specimen.asset.sha256,
            blob_ref=self.blobs.put(raw), sha256=hashlib.sha256(raw).hexdigest())
        return [Region(asset_id=specimen.asset.id, x=x, y=y, width=width, height=height, order=order,
            method="sam3", version="1") for order, (x, y, width, height) in enumerate(self.boxes)]

    def upright_turn(self, specimen, region, route, seconds, order=None):
        if order is None:
            self.asked.append((region.id, route, seconds, region.rotation_quarter_turns))
            answer = self.replies.pop(0)
        else:
            self.confirmed.append((region.id, tuple(order)))
            answer = reply(3) if self.confirms is None else self.confirms.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def transcribe(self, specimen, region, route):
        self.read.append((region.id, route, crop_bytes(self.blobs, specimen, region)))
        return super().transcribe(specimen, region, route)


class NoneFound(Asked):
    """A label finder whose valid answer has no region (test_whole_frame_region)."""

    def segment(self, specimen):
        super().segment(specimen)
        return []


class Unable(rig_module.SeeingFirstPass):
    """Adapters that cannot ask at all (no `upright_turn`), with the same label finder."""

    def __init__(self, blobs, boxes):
        super().__init__(blobs, rig_module.TEXT)
        self.boxes = boxes

    segment = Asked.segment


def before_segment(blobs, profile, canvas, *, setting="profile"):
    """A run of `profile` on `canvas` with the label finder next, its policy as lane.queue
    makes it from the profile (test_queueing_a_run_copies_the_setting...)."""
    specimen = make_specimen(blobs, profile=profile)
    output = io.BytesIO()
    canvas.save(output, format="PNG")
    data = output.getvalue()
    asset = specimen.asset
    asset.blob_ref, asset.sha256 = blobs.put(data), hashlib.sha256(data).hexdigest()
    asset.media_type, asset.size_bytes, (asset.width, asset.height) = "image/png", len(data), canvas.size
    run = specimen.run
    run.regions, run.observations, run.coverage_confirmed = [], [], False
    run.completed_steps = ["pin_dependencies", "classify", "quality_check"]
    rule = profile.processing.upright if setting == "profile" else setting
    limits = {name: getattr(profile.processing, name) for name in (
        "max_tokens", "max_external_calls", "external_timeout_seconds", "reader_timeout_seconds", "lease_seconds")}
    run.profile.execution = run.profile.execution.model_copy(update={
        **limits,
        "stage_cost_reservations": profile.processing.stage_cost_micros,
        "upright": rule and (rule if isinstance(rule, dict) else rule.model_dump(mode="json"))})
    return specimen


def start(tmp_path, adapters_of, canvas, *, profile=GEOLOGY, setting="profile", clock=None, monotonic=None):
    blobs = LocalBlobs(tmp_path / "blobs")
    specimen = before_segment(blobs, profile, canvas, setting=setting)
    repository = SQLiteRepository(tmp_path / "records.sqlite")
    principal = rig_module.worker_principal()
    adapters = adapters_of(blobs)
    workflow = Workflow(repository, blobs, adapters, clock=clock or (lambda: NOON), monotonic=monotonic)
    created = repository.create(principal, specimen, "intake", "intake")
    assert workflow.next_step(created.run) == "segment"

    def step():
        return workflow.step(principal, created.id)

    return step, adapters, workflow, blobs


def upright_calls(run):
    return [call for call in run.paid_calls if call["step"] == "upright"]


def turn_rows(run):
    return [row for row in run.evidence if upright.is_turn_row(row)]


@pytest.mark.parametrize("turns_needed", (1, 2, 3))
def test_a_sideways_label_reaches_every_reader_upright(tmp_path, turns_needed):
    canvas, box = photo(turns_needed)
    step, adapters, workflow, blobs = start(
        tmp_path, lambda blobs: Asked(blobs, [box], [reply(turns_needed + 1)]), canvas)

    segmented = step()
    [region] = segmented.run.regions
    assert region.rotation_quarter_turns == 0 and segmented.run.upright == {"version": "upright-turn-v1", "status": "due"}
    assert adapters.asked == [] and adapters.read == []

    decided = step()
    run = decided.run
    # One first call, to the profile's reader, for the label as the photo holds it; and one
    # confirming call, its panels in the order that turn asks for.
    [(asked_region, route, seconds, turn_when_asked)] = adapters.asked
    assert (asked_region, route, turn_when_asked) == (region.id, ROUTE, 0) and 0 < seconds <= upright_step.CALL_SECONDS
    assert adapters.confirmed == [(region.id, upright.confirm_order(turns_needed))]
    assert (run.stage, run.blocker, run.lease_until) == (segmented.run.stage, None, None)
    [stored] = run.regions
    assert stored.rotation_quarter_turns == turns_needed and stored.id == region.id
    assert run.upright["status"] == "decided" and run.upright["method"] == upright.METHOD
    assert run.upright["regions"] == [
        {"region_id": region.id, "turns": turns_needed, "confidence": "high", "applied": True}]
    assert adapters.read == []  # No reader ran before the turn was stored.

    # The decision, where the run's other evidence lives: the method and the confidence, and
    # not a word of the label.
    [row] = turn_rows(run)
    assert (row.kind, row.source, row.locator, row.region_id) == ("orientation", "upright", "check:upright_turn", region.id)
    assert row.excerpt == (f"upright turn: {turns_needed} quarter turn(s) clockwise; applied "
        f"(method reader-four-panels-confirmed-v1 on {ROUTE}, confidence high)")
    assert not [word for word in WORDS.split() if len(word) > 3 and word in row.excerpt]
    record = json.loads(blobs.get(row.raw_ref))
    assert hashlib.sha256(blobs.get(row.raw_ref)).hexdigest() == row.digest
    assert record["first"]["answer"] == {"panel": turns_needed + 1, "certain": True, "words": WORDS}
    assert record["confirm"]["answer"] == {"panel": 3, "certain": True, "words": WORDS}
    assert (record["method"], record["route"]) == (upright.METHOD, ROUTE)
    assert record["first"]["usage"] == record["confirm"]["usage"] == USAGE
    verify_evidence(decided, blobs)

    # Both calls, in the cost record like every other paid step, settled to what they cost.
    prices = run.profile.execution.price_list
    cost = model_cost(prices, ROUTE, USAGE["input_tokens"], USAGE["output_tokens"])
    bound = upright.call_bound_micros(prices["models"][ROUTE])
    calls = upright_calls(run)
    assert len(calls) == 2
    for call in calls:
        assert (call["kind"], call["route_id"], call["attempt"], call["outcome"]) == ("model", ROUTE, 1, "completed")
        assert (call["cost_basis"], call["cost_micros"], call["reserved_micros"]) == ("computed", cost, bound)
        assert call["usage"] == {"model_calls": 1, **USAGE} and 0 < cost < bound
    assert run.dependencies["ordinary_cost_settlements"]["upright:1"] == {
        "reserved_micros": 2 * bound, "settled_micros": 2 * cost}
    assert run.usage.reserved_cost_micros == segmented.run.usage.reserved_cost_micros + 2 * cost
    # Of the run's token and call limits it keeps what the calls used.
    assert run.usage.reserved_tokens == segmented.run.usage.reserved_tokens + 2 * sum(USAGE.values())
    assert run.usage.external_calls == segmented.run.usage.external_calls + 2
    assert run.attempts["upright"] == 1 and "upright" not in run.completed_steps

    # Every reader's crop is the label upright, pixel for pixel.
    routes = run.profile.routes
    for _ in routes:
        step()
    assert [(region_id, route) for region_id, route, _ in adapters.read] == [(region.id, route) for route in routes]
    for _, _, crop in adapters.read:
        assert same_picture(crop, upright_label())
        assert not same_picture(crop, lying(turns_needed))
    assert len(adapters.asked) == len(adapters.confirmed) == 1  # Asked once, never again.


def test_an_upright_label_is_confirmed_and_left_as_it_is(tmp_path):
    canvas, box = photo(0)
    step, adapters, _, _ = start(tmp_path, lambda blobs: Asked(blobs, [box], [reply(1)]), canvas)
    segmented = step().run
    run = step().run
    assert run.regions[0].rotation_quarter_turns == 0
    # One call: an answer that names the label as the photo holds it needs no second, and
    # the second's share of the reservation and of the run's limits is given back.
    assert len(adapters.asked) == 1 and adapters.confirmed == [] and len(upright_calls(run)) == 1
    prices = run.profile.execution.price_list
    cost = model_cost(prices, ROUTE, USAGE["input_tokens"], USAGE["output_tokens"])
    assert run.dependencies["ordinary_cost_settlements"]["upright:1"] == {
        "reserved_micros": 2 * upright.call_bound_micros(prices["models"][ROUTE]), "settled_micros": cost}
    assert run.usage.reserved_cost_micros == segmented.usage.reserved_cost_micros + cost
    assert run.usage.reserved_tokens == segmented.usage.reserved_tokens + sum(USAGE.values())
    assert run.usage.external_calls == segmented.usage.external_calls + 1
    assert run.upright["regions"][0] == {"region_id": run.regions[0].id, "turns": 0, "confidence": "high", "applied": True}
    assert "none needed; applied" in turn_rows(run)[0].excerpt
    step()
    assert same_picture(adapters.read[0][2], upright_label())


@pytest.mark.parametrize(("answer", "code", "basis", "cost_known"), [
    (reply(2, certain=False), "not_certain", "computed", True),
    (reply(0, words=""), "cannot_tell", "computed", True),
    (reply(2, words=""), "no_words_read", "computed", True),
    (upright.Reply(code="model_malformed_response", usage=USAGE, requests=2), "model_malformed_response", "computed", True),
    # A call cut off at its output cap after one answered request, and one whose answered
    # requests are not known: the tokens are known either way.
    (upright.Reply(code="model_usage_limit", usage=USAGE, requests=1), "model_usage_limit", "computed", True),
    (upright.Reply(code="model_usage_limit", usage=USAGE), "model_usage_limit", "computed", True),
    (upright.Reply(code="pinned_model_route_unavailable", sent=False), "pinned_model_route_unavailable", "refused", True),
    (upright.Reply(code="provider_deadline_outcome_unknown"), "provider_deadline_outcome_unknown", "reserved", False),
    (RuntimeError("the adapter broke"), "error", "reserved", False),
    ("not a reply", "error", "reserved", False),
])
def test_without_a_confident_answer_the_turn_stays_zero_and_the_run_goes_on(tmp_path, answer, code, basis, cost_known):
    canvas, box = photo(1)
    step, adapters, _, blobs = start(tmp_path, lambda blobs: Asked(blobs, [box], [answer]), canvas)
    segmented = step()
    decided = step()
    run = decided.run
    [region] = run.regions
    assert region.rotation_quarter_turns == 0
    assert (run.stage, run.blocker, run.next_retry_at) == (segmented.run.stage, None, None)
    assert run.upright["status"] == "decided"
    [summary] = run.upright["regions"]
    assert (summary["applied"], summary["code"]) == (False, code)
    [row] = turn_rows(run)
    assert "not applied" in row.excerpt and code in row.excerpt
    verify_evidence(decided, blobs)

    prices = run.profile.execution.price_list
    bound = upright.call_bound_micros(prices["models"][ROUTE])
    [call] = upright_calls(run)
    assert call["cost_basis"] == basis and call["reserved_micros"] == bound
    settled = run.dependencies.get("ordinary_cost_settlements", {}).get("upright:1")
    before = segmented.run.usage
    if basis == "computed":
        usage = answer.usage
        cost = model_cost(prices, ROUTE, usage["input_tokens"], usage["output_tokens"])
        assert call["cost_micros"] == cost and settled == {"reserved_micros": 2 * bound, "settled_micros": cost}
        # Of the run's limits the call keeps the tokens the provider reported and the requests
        # it answered; both requests it reserved when their number is not known.
        assert run.usage.reserved_tokens == before.reserved_tokens + sum(usage.values())
        assert run.usage.external_calls == before.external_calls + (answer.requests or upright.REQUESTS)
        assert call["usage"] == {**({"model_calls": answer.requests} if answer.requests else {}), **usage}
    elif basis == "refused":
        # Nothing left the worker: a known zero, and nothing kept of the run's limits.
        assert call["cost_micros"] == 0 and settled == {"reserved_micros": 2 * bound, "settled_micros": 0}
        assert run.usage.reserved_cost_micros == before.reserved_cost_micros
        assert (run.usage.reserved_tokens, run.usage.external_calls) == (before.reserved_tokens, before.external_calls)
    else:
        # A cost nobody knows is held at the call's worst case, the step's whole reservation
        # stays held, and so does the call's share of the run's room.
        assert call["cost_micros"] == bound and call["outcome"] == "unknown" and settled is None
        assert run.usage.reserved_cost_micros == before.reserved_cost_micros + 2 * bound
        assert run.usage.actual_cost_micros is None
        assert run.usage.reserved_tokens == before.reserved_tokens + upright.TOKEN_LIMIT
        assert run.usage.external_calls == before.external_calls + upright.REQUESTS
    assert cost_known is (settled is not None)

    # The reader reads the label as the photo holds it, as every run did before.
    step()
    assert same_picture(adapters.read[0][2], lying(1))
    assert len(adapters.asked) == 1 and adapters.confirmed == []


@pytest.mark.parametrize(("confirm", "basis"), [
    (reply(4), "computed"),  # The confirming call names the label as the photo holds it.
    (reply(1), "computed"),  # It names another turn.
    (reply(3, certain=False), "computed"),
    (upright.Reply(code="model_malformed_response", usage=USAGE, requests=2), "computed"),
    (upright.Reply(code="provider_deadline_outcome_unknown"), "reserved"),
    (upright.Reply(code="no_time_left", sent=False), "refused"),
])
def test_a_turn_the_confirming_call_does_not_name_is_not_stored(tmp_path, confirm, basis):
    """The measured fault (2026-12-04): a label upright as shot, and a first answer that
    names a turn for it. The turn is stored only when a second call names it too."""
    canvas, box = photo(0)
    step, adapters, _, blobs = start(tmp_path, lambda blobs: Asked(blobs, [box], [reply(4)], [confirm]), canvas)
    segmented = step().run
    decided = step()
    run = decided.run
    [region] = run.regions
    assert region.rotation_quarter_turns == 0
    assert adapters.confirmed == [(region.id, (1, 2, 3, 0))]
    assert run.upright["regions"] == [
        {"region_id": region.id, "turns": 3, "confidence": "low", "applied": False, "code": "not_confirmed"}]
    [row] = turn_rows(run)
    assert "not applied" in row.excerpt and "not_confirmed" in row.excerpt
    record = json.loads(blobs.get(row.raw_ref))
    assert record["first"]["answer"]["panel"] == 4 and record["confirm"]["code"] == confirm.code
    verify_evidence(decided, blobs)
    first, second = upright_calls(run)
    assert (first["cost_basis"], second["cost_basis"]) == ("computed", basis)
    bound = upright.call_bound_micros(run.profile.execution.price_list["models"][ROUTE])
    if basis == "reserved":
        assert run.usage.reserved_cost_micros == segmented.usage.reserved_cost_micros + 2 * bound
        assert run.usage.actual_cost_micros is None
    else:
        spent = first["cost_micros"] + second["cost_micros"]
        assert run.dependencies["ordinary_cost_settlements"]["upright:1"] == {
            "reserved_micros": 2 * bound, "settled_micros": spent}
        assert run.usage.reserved_cost_micros == segmented.usage.reserved_cost_micros + spent
    # Every reader reads the label as the photo holds it, which is upright.
    step()
    assert same_picture(adapters.read[0][2], upright_label())


def test_a_confirming_call_the_time_does_not_reach_is_not_made(tmp_path):
    canvas, box = photo(1)
    ticks = iter(range(0, 100_000, 40))
    step, adapters, _, _ = start(tmp_path, lambda blobs: Asked(blobs, [box], [reply(2)]), canvas,
        monotonic=lambda: next(ticks))
    step()
    first_call = adapters.upright_turn

    def slow(specimen, region, route, seconds, order=None):
        # The first call uses up the step's time.
        for _ in range(8):
            next(ticks)
        return first_call(specimen, region, route, seconds, order)

    adapters.upright_turn = slow
    run = step().run
    assert len(adapters.asked) == 1 and adapters.confirmed == []
    assert run.regions[0].rotation_quarter_turns == 0
    assert run.upright["regions"][0]["code"] == "not_confirmed"
    first, second = upright_calls(run)
    assert (second["cost_basis"], second["cost_micros"], second["failure_code"]) == ("refused", 0, "no_time_left")


def test_each_label_gets_its_own_turn_and_labels_past_the_limit_are_not_asked(tmp_path):
    canvas = Image.new("RGB", (400, 200), (128, 128, 128))
    boxes = []
    for index, turns_needed in enumerate((1, 0, 3)):
        label = lying(turns_needed)
        canvas.paste(label, (20 + 120 * index, 20))
        boxes.append((20 + 120 * index, 20, label.width, label.height))
    answers = [reply(2), reply(1, certain=False)]
    step, adapters, _, _ = start(tmp_path, lambda blobs: Asked(blobs, boxes, answers), canvas,
        setting=dict(RULE, max_regions=2))
    step()
    run = step().run
    regions = sorted(run.regions, key=lambda region: region.order)
    assert [region.rotation_quarter_turns for region in regions] == [1, 0, 0]
    assert [asked[0] for asked in adapters.asked] == [regions[0].id, regions[1].id]
    assert [(entry["region_id"], entry.get("code")) for entry in run.upright["regions"]] == [
        (regions[0].id, None), (regions[1].id, "not_certain"), (regions[2].id, "not_asked")]
    # Two calls for the first label (its turn confirmed), one for the second, a row a label.
    assert len(upright_calls(run)) == 3 and len(turn_rows(run)) == 2
    assert adapters.confirmed == [(regions[0].id, upright.confirm_order(1))]


def test_the_whole_frame_fallback_region_gets_its_turn_too(tmp_path):
    canvas = lying(3).resize((96, 240), Image.Resampling.NEAREST)
    step, adapters, _, _ = start(tmp_path, lambda blobs: NoneFound(blobs, [], [reply(4)]), canvas)
    segmented = step().run
    [region] = segmented.regions
    assert region.method == WHOLE_FRAME and segmented.upright["status"] == "due"
    run = step().run
    assert run.regions[0].rotation_quarter_turns == 3 and run.regions[0].method == WHOLE_FRAME
    step()
    size, _ = pixels(adapters.read[0][2])
    assert size == (240, 96)  # The whole photo, turned.
    assert same_picture(adapters.read[0][2], upright_label().resize((240, 96), Image.Resampling.NEAREST))


@pytest.mark.parametrize(("change", "reason"), [
    ("no_adapter", "switched_off"),
    ("unpriced", "unconfigured"),
    ("no_cost_room", "budget"),
    ("no_allowance", "budget"),
    ("no_cap", "budget"),
    ("attempts", "attempts_used"),
    ("no_token_room", "run_limit"),
    ("no_call_room", "run_limit"),
    ("no_step_room", "run_limit"),
    ("no_time_room", "run_limit"),
    ("no_record_room", "record_too_large"),
])
def test_a_step_that_cannot_ask_ends_not_decided_and_reserves_nothing(tmp_path, monkeypatch, change, reason):
    canvas, box = photo(1)
    make = (lambda blobs: Unable(blobs, [box])) if change == "no_adapter" else (lambda blobs: Asked(blobs, [box], []))
    step, adapters, workflow, _ = start(tmp_path, make, canvas)
    segmented = step()
    principal = rig_module.worker_principal()
    run = segmented.run
    policy = run.profile.execution
    if change == "unpriced":
        prices = json.loads(json.dumps(policy.price_list))
        del prices["models"][ROUTE]["image_tokens"]
        run.profile.execution = policy.model_copy(update={"price_list": prices})
    elif change == "no_cost_room":
        # Room for the largest reservation ahead, and not for the label's call beside it.
        run.profile.execution = policy.model_copy(update={"approved_cost_limit_micros":
            run.usage.reserved_cost_micros + upright_step._ahead(run)[2] + 1})
    elif change in ("no_allowance", "no_cap"):
        # The ledger that runs share has less left than the label's two calls reserve.
        shared_ledger(workflow, run, change == "no_cap", label_cost(run) - 1)
    elif change == "attempts":
        run.attempts["upright"] = policy.max_attempts
    elif change == "no_token_room":
        # Room for every mandatory step ahead, and not one label's call beside it.
        ahead = upright_step._ahead(run)[0]
        run.profile.execution = policy.model_copy(update={
            "max_tokens": run.usage.reserved_tokens + ahead + upright_step.LABEL_TOKENS - 1})
    elif change == "no_call_room":
        ahead = upright_step._ahead(run)[1]
        run.profile.execution = policy.model_copy(update={
            "max_external_calls": run.usage.external_calls + ahead + upright_step.LABEL_REQUESTS - 1})
    elif change == "no_step_room":
        # Room for every mandatory step ahead, each once, and not for this one beside them:
        # a reading for each route and a first pass for the label, and the ten after.
        ahead = upright_step._ahead(run)[3]
        assert ahead == len(run.profile.routes) + 1 + 10
        run.profile.execution = policy.model_copy(update={"max_steps": run.usage.steps + ahead})
    elif change == "no_time_room":
        # Time for every mandatory step ahead at its own timeout, and not for one call beside it.
        ahead = upright_step._seconds_ahead(run)
        assert ahead == len(run.profile.routes) * policy.reader_timeout_seconds + 4 * policy.external_timeout_seconds
        run.profile.execution = policy.model_copy(update={"max_active_seconds":
            run.usage.active_seconds + run.usage.reserved_active_seconds + ahead
            + upright_step.MIN_CALL_SECONDS + upright_step.CLEANUP_SECONDS - 1})
    elif change == "no_record_room":
        from specimen_digitization.application import second_opinion_step

        monkeypatch.setattr(second_opinion_step, "headroom", lambda specimen: upright_step.ROOM_BYTES - 1)
    if change != "no_adapter":
        segmented = workflow.repository.save(principal, segmented, segmented.version, f"test-{change}", change)
    before = segmented.run.usage.model_dump(mode="json")

    ended = step().run
    assert ended.upright["status"] == "not_decided" and ended.upright["reason"] == reason
    assert (ended.blocker, ended.next_retry_at, ended.lease_until) == (None, None, None)
    assert ended.usage.model_dump(mode="json") == before
    assert upright_calls(ended) == [] and turn_rows(ended) == []
    assert ended.regions[0].rotation_quarter_turns == 0
    assert getattr(adapters, "asked", []) == []
    # It is not asked again: the next step is the first reading.
    assert not upright_step.pending(ended)
    if change in ("no_allowance", "no_cap"):
        # Nothing stays held there; the reading then meets the same ledger on its own account.
        assert reserved_on(workflow, ended, change == "no_cap") == 0
        return
    step()
    if change != "no_adapter":
        assert adapters.asked == [] and len(adapters.read) == 1


def test_a_region_that_stores_its_own_crop_is_never_turned(tmp_path):
    """integrity.verify_evidence holds a stored crop equal to the crop its region cuts, so a
    turn would break it: such a region is not asked."""
    canvas, box = photo(1)

    class Stored(Asked):
        def segment(self, specimen):
            [region] = super().segment(specimen)
            region.crop_ref = self.blobs.put(region_png(canvas, region))
            return [region]

    step, adapters, _, blobs = start(tmp_path, lambda blobs: Stored(blobs, [box], [reply(2)]), canvas)
    step()
    decided = step()
    assert adapters.asked == [] and decided.run.regions[0].rotation_quarter_turns == 0
    assert (decided.run.upright["status"], decided.run.upright["reason"]) == ("not_decided", "no_regions")
    verify_evidence(decided, blobs)


def test_the_step_leaves_the_mandatory_steps_their_room_and_asks_as_many_labels_as_fit(tmp_path):
    canvas = Image.new("RGB", (400, 200), (128, 128, 128))
    boxes = [(20 + 120 * index, 20, 24, 60) for index in range(3)]
    step, adapters, workflow, _ = start(
        tmp_path, lambda blobs: Asked(blobs, boxes, [reply(1), reply(1), reply(1)]), canvas)
    segmented = step()
    run = segmented.run
    from specimen_digitization.application.lane_reservations import step_reservation

    tokens, calls, cost, _ = upright_step._ahead(run)
    routes = len(run.profile.routes)
    # Every label's readings and first pass, the organiser's step, field research and the
    # second opinion, each once: 16,000 tokens and two calls a step (workflow._step).
    steps = 3 * (routes + 1) + 3
    assert (tokens, calls) == (steps * 16_000, steps * 2)
    # Cost settles step by step: the room kept is the largest single reservation ahead.
    ahead = [f"transcribe:{region.id}:{route}" for region in run.regions for route in run.profile.routes]
    ahead += [f"first_pass:{region.id}" for region in run.regions] + ["parse"]
    assert cost == max(step_reservation(run, name) for name in ahead) >= 20_000
    # Room for all of that and for two labels' calls: two are asked, the third is not.
    run.profile.execution = run.profile.execution.model_copy(update={
        "max_tokens": run.usage.reserved_tokens + tokens + 2 * upright_step.LABEL_TOKENS + 5})
    workflow.repository.save(rig_module.worker_principal(), segmented, segmented.version, "test-room", "room")
    decided = step().run
    assert len(adapters.asked) == 2
    assert [entry.get("code") for entry in decided.upright["regions"]] == [None, None, "not_asked"]
    # What is left is what the mandatory steps ahead reserve, and more.
    left = decided.profile.execution.max_tokens - decided.usage.reserved_tokens
    assert left >= tokens


def test_with_room_for_every_step_ahead_the_label_is_asked(tmp_path):
    canvas, box = photo(1)
    step, adapters, workflow, _ = start(tmp_path, lambda blobs: Asked(blobs, [box], [reply(2)]), canvas)
    segmented = step()
    run = segmented.run
    run.profile.execution = run.profile.execution.model_copy(update={
        "max_steps": run.usage.steps + 1 + upright_step._ahead(run)[3]})
    workflow.repository.save(rig_module.worker_principal(), segmented, segmented.version, "test-steps", "steps")
    decided = step().run
    assert decided.upright["status"] == "decided" and decided.regions[0].rotation_quarter_turns == 1
    # What is left of the step limit is what the steps ahead take, each once.
    assert decided.profile.execution.max_steps - decided.usage.steps == upright_step._ahead(decided)[3]


def test_the_step_takes_only_the_time_the_mandatory_steps_ahead_cannot_need(tmp_path):
    """Active time is counted for good. With 40 seconds beyond what the readings, the first
    pass and the closing steps may take at their own timeouts, the step reserves 40, gives
    each call no more, and leaves the steps ahead all their time."""
    canvas, box = photo(1)
    step, adapters, workflow, _ = start(tmp_path, lambda blobs: Asked(blobs, [box], [reply(2)]), canvas)
    segmented = step()
    run = segmented.run
    policy = run.profile.execution
    ahead = upright_step._seconds_ahead(run)
    assert upright_step._seconds_left(run) == policy.external_timeout_seconds
    run.profile.execution = policy.model_copy(update={
        "max_active_seconds": run.usage.active_seconds + run.usage.reserved_active_seconds + ahead + 40})
    assert upright_step._seconds_left(run) == 40
    segmented = workflow.repository.save(rig_module.worker_principal(), segmented, segmented.version, "test-time", "time")
    seen = {}
    first_call = adapters.upright_turn

    def watched(specimen, region, route, seconds, order=None):
        seen.setdefault("reserved", specimen.run.usage.reserved_active_seconds)
        seen.setdefault("intent", specimen.run.upright["reserved_seconds"])
        return first_call(specimen, region, route, seconds, order)

    adapters.upright_turn = watched
    decided = step().run
    assert seen == {"reserved": segmented.run.usage.reserved_active_seconds + 40, "intent": 40}
    # Each call's deadline ends before the step's time does, by the child's cleanup.
    assert all(upright_step.MIN_CALL_SECONDS <= asked[2] <= 40 - upright_step.CLEANUP_SECONDS for asked in adapters.asked)
    assert decided.regions[0].rotation_quarter_turns == 1
    left = decided.profile.execution.max_active_seconds - decided.usage.active_seconds - decided.usage.reserved_active_seconds
    assert left >= ahead


def test_a_call_that_runs_to_its_deadline_and_is_cleaned_up_stays_inside_the_time_reserved(tmp_path):
    """A child that stalls to its deadline is then ended and killed (bounded_effect._cleanup:
    three seconds at most). That time is charged, and still falls inside what the step
    reserved, so the steps ahead keep all their time."""
    assert upright_step.CLEANUP_SECONDS > bounded_effect.TERMINATE_GRACE_SECONDS + bounded_effect.KILL_GRACE_SECONDS
    canvas, box = photo(1)
    now = {"at": 100.0}
    step, adapters, workflow, _ = start(tmp_path, lambda blobs: Asked(blobs, [box], [reply(2)]), canvas,
        monotonic=lambda: now["at"])
    segmented = step()
    run = segmented.run
    ahead = upright_step._seconds_ahead(run)
    run.profile.execution = run.profile.execution.model_copy(update={
        "max_active_seconds": run.usage.active_seconds + run.usage.reserved_active_seconds + ahead + 40})
    segmented = workflow.repository.save(rig_module.worker_principal(), segmented, segmented.version, "test-stall", "stall")
    first_call = adapters.upright_turn

    def stalled(specimen, region, route, seconds, order=None):
        now["at"] += seconds + bounded_effect.TERMINATE_GRACE_SECONDS + bounded_effect.KILL_GRACE_SECONDS
        return first_call(specimen, region, route, seconds, order)

    adapters.upright_turn = stalled
    decided = step().run
    # The confirming call is not made: no time for it is left.
    assert len(adapters.asked) == 1 and decided.regions[0].rotation_quarter_turns == 0
    spent = decided.usage.active_seconds - segmented.run.usage.active_seconds
    assert 0 < spent <= 40 and decided.usage.reserved_active_seconds == segmented.run.usage.reserved_active_seconds
    left = decided.profile.execution.max_active_seconds - decided.usage.active_seconds - decided.usage.reserved_active_seconds
    assert left >= ahead


def label_cost(run) -> int:
    """What the step reserves for one label: both of its calls, each at its worst case."""
    return upright.CALLS * upright.call_bound_micros(upright.route_price(run))


def shared_ledger(workflow, run, monthly_cap: bool, micros: int) -> None:
    """Give the run a monthly cap of `micros` on its organization, or a program allowance of
    `micros`: the two ledgers that runs share."""
    scope = rig_module.worker_principal().scope
    if monthly_cap:
        workflow.repository.tenant_caps = lambda asked: {
            "caps": [{"collection_key": tenant_budget.ORGANIZATION, "monthly_cap_micros": micros}],
            "collections": [{"id": scope.collection_id, "parent_id": None}]}
    else:
        # A new, empty fixture ledger (test_lane_costs.seed_synthetic_ledger).
        ledger = lane_allowance.ProgramLedger(workflow.repository, scope)
        workflow.repository.put_document(scope, lane_allowance.LEDGER_KIND, ledger.ident,
            {"sensitive": False, "reserved_total_micros": 0}, 0)
        run.profile.execution = run.profile.execution.model_copy(update={
            "program_allowance_micros": micros, "program_ledger_collection": scope.collection_id})


def reserved_on(workflow, run, monthly_cap: bool) -> int:
    scope = rig_module.worker_principal().scope
    if monthly_cap:
        ledger = tenant_budget.TenantLedger(workflow.repository, scope, tenant_budget.ORGANIZATION,
            tenant_budget.month_of(NOON))
    else:
        ledger = lane_allowance.ProgramLedger(workflow.repository, scope)
    return ledger.read()["reserved_total_micros"]


@pytest.mark.parametrize("monthly_cap", [False, True])
def test_on_a_ledger_that_runs_share_the_step_reserves_its_own_amount_and_settles_at_what_it_cost(tmp_path, monthly_cap):
    """A monthly cap and the program's allowance: the step reserves the label's two calls
    there, as every paid step reserves its own amount, and what stays held once it has
    answered is what its calls cost."""
    canvas, box = photo(1)
    step, adapters, workflow, _ = start(tmp_path, lambda blobs: Asked(blobs, [box], [reply(2)]), canvas)
    segmented = step()
    run = segmented.run
    shared_ledger(workflow, run, monthly_cap, label_cost(run))
    workflow.repository.save(rig_module.worker_principal(), segmented, segmented.version, "test-shared", "shared")
    first_call = adapters.upright_turn
    seen = []

    def watched(specimen, region, route, seconds, order=None):
        seen.append(reserved_on(workflow, specimen.run, monthly_cap))
        return first_call(specimen, region, route, seconds, order)

    adapters.upright_turn = watched
    decided = step().run
    assert decided.upright["status"] == "decided" and decided.regions[0].rotation_quarter_turns == 1
    assert seen == [label_cost(run)] * 2
    spent = sum(call["cost_micros"] for call in upright_calls(decided))
    assert 0 < spent < label_cost(run) and reserved_on(workflow, decided, monthly_cap) == spent


def doubles(value):
    """`value` as SQL Connect's Struct transport may return it: every whole number a double."""
    if isinstance(value, dict):
        return {key: doubles(item) for key, item in value.items()}
    if isinstance(value, list):
        return [doubles(item) for item in value]
    return float(value) if type(value) is int else value


def test_a_setting_and_a_price_restored_as_doubles_are_read_as_the_whole_numbers_they_are(tmp_path):
    """A stored record's untyped numbers may come back as doubles. The step counts labels
    with `max_regions` and reserves whole micro-dollars: with one label allowed of two, the
    first is asked and every amount it records is an integer."""
    canvas = Image.new("RGB", (400, 200), (128, 128, 128))
    boxes = []
    for index in range(2):
        label = lying(1)
        canvas.paste(label, (20 + 120 * index, 20))
        boxes.append((20 + 120 * index, 20, label.width, label.height))
    step, adapters, workflow, _ = start(tmp_path, lambda blobs: Asked(blobs, boxes, [reply(2), reply(2)]), canvas)
    segmented = step()
    run = segmented.run
    policy = run.profile.execution
    run.profile.execution = policy.model_copy(update={
        "upright": doubles({**policy.upright, "max_regions": 1}), "price_list": doubles(policy.price_list)})
    assert type(run.profile.execution.upright["max_regions"]) is float
    assert type(upright.route_price(run)["input_micros_per_million"]) is int
    assert upright_step._rule(run) == {**RULE, "max_regions": 1}
    workflow.repository.save(rig_module.worker_principal(), segmented, segmented.version, "test-doubles", "doubles")
    decided = step().run
    assert [region.rotation_quarter_turns for region in sorted(decided.regions, key=lambda region: region.order)] == [1, 0]
    assert len(adapters.asked) == 1 and decided.upright["status"] == "decided"
    calls = upright_calls(decided)
    assert len(calls) == 2 and all(type(call[key]) is int for call in calls for key in ("cost_micros", "reserved_micros"))
    assert type(decided.usage.reserved_cost_micros) is int
    # A setting the profile's own model refuses is no setting: the step is not due.
    run.profile.execution = policy.model_copy(update={"upright": {**policy.upright, "max_regions": 1.5}})
    assert upright_step._rule(run) is None and not upright_step.pending(run)


def test_a_completed_call_keeps_the_requests_it_made_though_its_tokens_are_not_known(tmp_path):
    """A confident answer naming the label as shot, on the first request, whose tokens the
    provider did not report: the cost and the tokens are held in full, and of the run's
    external calls the call keeps the one request it made."""
    canvas, box = photo(0)
    step, _, _, _ = start(tmp_path, lambda blobs: Asked(blobs, [box], [reply(1, usage=None, requests=1)]), canvas)
    before = step().run.usage
    run = step().run
    [call] = upright_calls(run)
    assert (call["cost_basis"], call["outcome"], call["usage"]) == ("reserved", "unknown", None)
    assert run.usage.reserved_tokens == before.reserved_tokens + upright.TOKEN_LIMIT
    assert run.usage.external_calls == before.external_calls + 1


def test_an_answer_whose_cost_is_not_known_still_turns_the_label_and_is_held_in_full(tmp_path):
    """A confident answer that came after a reply whose tokens the provider did not report
    (upright.ask_direct: usage None): the turn stands, the cost is held at its worst case."""
    canvas, box = photo(1)
    step, _, _, blobs = start(tmp_path, lambda blobs: Asked(blobs, [box], [reply(2, usage=None, requests=2)]), canvas)
    segmented = step()
    decided = step()
    run = decided.run
    assert run.regions[0].rotation_quarter_turns == 1 and run.upright["regions"][0]["applied"]
    bound = upright.call_bound_micros(run.profile.execution.price_list["models"][ROUTE])
    call, confirming = upright_calls(run)
    assert (call["cost_basis"], call["cost_micros"], call["outcome"]) == ("reserved", bound, "unknown")
    assert (confirming["cost_basis"], confirming["outcome"]) == ("computed", "completed")
    # One unknown cost keeps the step's whole reservation.
    assert run.dependencies.get("ordinary_cost_settlements", {}).get("upright:1") is None
    assert run.usage.reserved_cost_micros == segmented.run.usage.reserved_cost_micros + 2 * bound
    assert run.usage.actual_cost_micros is None
    verify_evidence(decided, blobs)


def test_a_label_already_read_is_never_turned(tmp_path):
    """A reading holds the crop it was read from (integrity.verify_evidence): a run that is
    due with a reading already stored ends the step without asking or turning."""
    canvas, box = photo(1)
    step, adapters, workflow, blobs = start(tmp_path, lambda blobs: Asked(blobs, [box], [reply(2)]), canvas)
    principal = rig_module.worker_principal()
    segmented = step()
    segmented.run.upright = None
    workflow.repository.save(principal, segmented, segmented.version, "test-read-first", "read-first")
    read = step()
    assert len(read.run.observations) == 1 and adapters.asked == []
    read.run.upright = {"version": upright.VERSION, "status": "due"}
    due = workflow.repository.save(principal, read, read.version, "test-due-again", "due-again")
    assert upright_step.pending(due.run)
    before = due.run.usage.model_dump(mode="json")

    ended = step()
    assert (ended.run.upright["status"], ended.run.upright["reason"]) == ("not_decided", "already_read")
    assert adapters.asked == [] and ended.run.regions[0].rotation_quarter_turns == 0
    assert ended.run.usage.model_dump(mode="json") == before and upright_calls(ended.run) == []
    # The crop the label cuts is still the crop its reading was made from.
    assert crop_bytes(blobs, ended, ended.run.regions[0]) == adapters.read[0][2]
    assert not upright_step.pending(ended.run)


@pytest.mark.parametrize(("refused", "asked", "marker"), [
    # The save that would end a step that cannot ask: the marker with its reason, on the record as it was.
    (("upright-refused",), 0, {"status": "not_decided", "reason": "record_too_large"}),
    # That one refused too: the bare marker; and that one too: no marker, which is smaller than "due".
    (("upright-refused", "upright-too-large-0"), 0, {"status": "not_decided"}),
    (("upright-refused", "upright-too-large-0", "upright-too-large-1"), 0, None),
    # The intent's save: nothing is sent.
    (("upright-intent",), 0, {"status": "not_decided", "reason": "record_too_large"}),
    # The result's save, after the call: the intent's reservation is held, as a lost outcome's is.
    (("upright:",), 1, {"status": "not_decided", "reason": "record_too_large"}),
    (("upright:", "upright-too-large-0"), 1, {"status": "not_decided"}),
])
def test_a_save_the_size_limit_refuses_never_leaves_the_step_due(tmp_path, refused, asked, marker):
    from specimen_digitization.application.active_graph import GraphTooLarge

    canvas, box = photo(1)
    make = (lambda blobs: Unable(blobs, [box])) if refused[0] == "upright-refused" else (
        lambda blobs: Asked(blobs, [box], [reply(2)]))
    step, adapters, workflow, _ = start(tmp_path, make, canvas)
    segmented = step()
    save, keys = workflow.repository.save, []

    def limited(principal, specimen, revision, key, request_digest):
        keys.append(key)
        if key.startswith(refused):
            raise GraphTooLarge("active_graph_limit_exceeded")
        return save(principal, specimen, revision, key, request_digest)

    workflow.repository.save = limited
    ended = step()
    run = ended.run
    assert len(getattr(adapters, "asked", [])) == len(getattr(adapters, "confirmed", [])) == asked
    assert not upright_step.pending(run) and (run.blocker, run.lease_until) == (None, None)
    assert run.regions[0].rotation_quarter_turns == 0 and turn_rows(run) == []
    if marker is None:
        assert run.upright is None
    else:
        assert {name: run.upright.get(name) for name in ("status", "reason")} == {"reason": None, **marker}
    bound = upright.call_bound_micros(run.profile.execution.price_list["models"][ROUTE])
    held = 2 * bound if refused[0] == "upright:" else 0
    # An intent that was stored keeps its reservation in the run's budget; a held amount is no measured actual.
    assert run.usage.reserved_cost_micros == segmented.run.usage.reserved_cost_micros + held
    assert run.usage.reserved_active_seconds == 0
    # The time a stored intent reserved may have been used: it counts as spent, under either marker.
    spent = run.profile.execution.external_timeout_seconds if held else 0
    assert run.usage.active_seconds == segmented.run.usage.active_seconds + spent
    if held:
        assert run.usage.actual_cost_micros is None
        calls = upright_calls(run)
        if "reason" in marker:
            assert [(call["cost_basis"], call["cost_micros"], call["failure_code"]) for call in calls] == [
                ("reserved", held, "outcome_unknown")]
        else:
            assert calls == []
    # The run goes on to its first reading, with the label as the photo holds it.
    workflow.repository.save = save
    if hasattr(adapters, "read"):
        step()
        assert len(adapters.read) == 1 and same_picture(adapters.read[0][2], lying(1))


def test_a_lost_outcome_is_held_in_full_and_the_run_goes_on(tmp_path):
    canvas, box = photo(1)
    clock = {"now": NOON}
    step, adapters, workflow, _ = start(tmp_path, lambda blobs: Asked(blobs, [box], [reply(2)]), canvas,
        clock=lambda: clock["now"])
    segmented = step()
    principal = rig_module.worker_principal()

    # The worker stops between the intent and the result: the intent alone is saved.
    class Stopped(BaseException):
        pass

    def stop(*_):
        raise Stopped

    adapters.upright_turn = stop
    with pytest.raises(Stopped):
        step()
    intent = workflow.repository.get(principal.scope, segmented.id)
    run = intent.run
    prices = run.profile.execution.price_list
    # The label's reservation: both of the calls it may take.
    bound = 2 * upright.call_bound_micros(prices["models"][ROUTE])
    assert run.upright["status"] == "asking" and run.upright["reserved_micros"] == bound
    assert (run.blocker, run.attempts["upright"]) == (None, 1)
    assert run.lease_until == (NOON + timedelta(seconds=run.profile.execution.lease_seconds)).isoformat()
    assert run.usage.reserved_cost_micros == segmented.run.usage.reserved_cost_micros + bound
    assert upright_step.waiting_until(run) == run.lease_until
    from specimen_digitization.application.storage import work_available_at

    assert work_available_at(intent) == run.lease_until

    # While the lease runs another worker leaves it alone.
    adapters.upright_turn = lambda *_: pytest.fail("asked again")
    clock["now"] = NOON + timedelta(seconds=30)
    waiting = step()
    assert waiting.version == intent.version and waiting.run.upright["status"] == "asking"

    # Once it ends: not decided, the whole reservation held, no turn, never asked again.
    clock["now"] = NOON + timedelta(seconds=run.profile.execution.lease_seconds + 1)
    lost = step().run
    assert lost.upright["status"] == "not_decided" and lost.upright["reason"] == "outcome_unknown"
    assert (lost.blocker, lost.lease_until, lost.regions[0].rotation_quarter_turns) == (None, None, 0)
    [call] = upright_calls(lost)
    assert (call["cost_basis"], call["cost_micros"], call["outcome"], call["failure_code"]) == (
        "reserved", bound, "unknown", "outcome_unknown")
    assert lost.usage.reserved_cost_micros == segmented.run.usage.reserved_cost_micros + bound
    assert lost.usage.actual_cost_micros is None and lost.usage.reserved_active_seconds == 0
    # The lost attempt may have run for all the time it reserved: that time is spent.
    assert lost.usage.active_seconds == segmented.run.usage.active_seconds + run.profile.execution.external_timeout_seconds
    assert not upright_step.pending(lost)
    step()
    assert len(adapters.read) == 1 and same_picture(adapters.read[0][2], lying(1))


def test_a_run_that_starts_on_a_persons_regions_is_never_asked(tmp_path):
    """A person's regions decision, and a run that keeps a person's regions, start after the
    label finder (api.regions, human_field_carry.keep_regions): the turn a person set stands."""
    canvas, box = photo(1)
    blobs = LocalBlobs(tmp_path / "blobs")
    specimen = before_segment(blobs, GEOLOGY, canvas)
    run = specimen.run
    x, y, width, height = box
    run.regions = [Region(asset_id=specimen.asset.id, x=x, y=y, width=width, height=height, order=0,
        method="human", version="1", rotation_quarter_turns=2)]
    run.completed_steps = ["pin_dependencies", "classify", "quality_check", "segment"]
    run.coverage_confirmed = True
    assert run.profile.execution.upright == RULE and run.upright is None
    assert not upright_step.pending(run) and upright_step.waiting_until(run) is None
    repository = SQLiteRepository(tmp_path / "records.sqlite")
    principal = rig_module.worker_principal()
    adapters = Asked(blobs, [box], [])
    workflow = Workflow(repository, blobs, adapters, clock=lambda: NOON)
    created = repository.create(principal, specimen, "intake", "intake")
    read = workflow.step(principal, created.id).run
    assert adapters.asked == [] and len(adapters.read) == 1
    assert read.regions[0].rotation_quarter_turns == 2 and read.upright is None
    assert same_picture(adapters.read[0][2], region_png(canvas, run.regions[0]) and Image.open(
        io.BytesIO(region_png(canvas, run.regions[0]))))
    assert upright_calls(read) == [] and turn_rows(read) == []


def test_the_api_regions_decision_starts_a_run_the_step_never_marks():
    """The two places a run is given a person's regions build the run without the label
    finder's step, which alone marks the turn due."""
    import inspect

    from specimen_digitization.application import api, human_field_carry, workflow

    assert "mark_upright_due(run)" in inspect.getsource(workflow.Workflow._step)
    assert inspect.getsource(workflow).count("mark_upright_due(") == 1
    for module in (api, human_field_carry):
        source = inspect.getsource(module)
        assert "mark_due" not in source and "upright" not in source


# ---------------------------------------------------------------- the call itself, in the model child


def upright_child(payload):
    """The isolated model child, spawned by name, with a fake reader behind the gateway that
    answers as UPRIGHT_TEST_ANSWER says (a JSON answer, "malformed", "http_<status>" for a
    provider that answers every request with that status, or "malformed-then-http_<status>"
    for one that gives a malformed answer with usage and answers the retry with that status)."""
    import os

    from pydantic_ai.exceptions import ModelHTTPError
    from pydantic_ai.messages import BinaryContent, ModelResponse, ToolCallPart
    from pydantic_ai.models.function import FunctionModel
    from pydantic_ai.usage import RequestUsage

    from specimen_digitization import model_gateway
    from specimen_digitization.application.model_runtime import model_child

    answer = os.environ["UPRIGHT_TEST_ANSWER"]

    class Gateway:
        def __init__(self, timeout_seconds=None):
            pass

        def model_for(self, route_id):
            def respond(messages, info):
                sent = [item for part in messages[0].parts if isinstance(part.content, list)
                    for item in part.content if isinstance(item, BinaryContent)]
                # Four pictures, each a PNG, and an answer capped at the module's cap.
                assert len(sent) == 4 and all(item.data[:8] == b"\x89PNG\r\n\x1a\n" for item in sent)
                assert info.model_settings["max_tokens"] <= 512
                if answer.startswith("http_"):
                    raise ModelHTTPError(int(answer[5:]), "fake-reader", body="provider_request_failed")
                if answer.startswith("malformed-then-http_"):
                    if sum(message.kind == "request" for message in messages) == 1:
                        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, "{}")],
                            usage=RequestUsage(input_tokens=2400, output_tokens=5), finish_reason="stop")
                    raise ModelHTTPError(int(answer.rsplit("_", 1)[1]), "fake-reader", body="provider_request_failed")
                if answer.startswith("unreported-then:"):
                    # A first reply that is malformed and reports no input tokens, then a valid one.
                    if sum(message.kind == "request" for message in messages) == 1:
                        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, "{}")],
                            usage=RequestUsage(input_tokens=0, output_tokens=5), finish_reason="stop")
                    return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name,
                        answer.removeprefix("unreported-then:"))], finish_reason="stop")
                if answer == "cut-off":
                    # One answer, cut off at its output cap before it said anything.
                    return ModelResponse(parts=[], usage=RequestUsage(input_tokens=2400, output_tokens=512),
                        finish_reason="length")
                arguments = "{}" if answer == "malformed" else answer
                return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, arguments)], finish_reason="stop")

            return FunctionModel(respond, model_name="fake-reader")

    model_gateway.HuggingFaceModelGateway = Gateway
    return model_child(payload)


def asked_through_the_child(tmp_path, monkeypatch, answer, *, pinned=True, approved=True, order=None,
        bound=None, box=None):
    from types import SimpleNamespace

    from specimen_digitization.application import model_runtime
    from specimen_digitization.application.domain import Asset, Profile
    from specimen_digitization.model_gateway import READER_HUGGINGFACE_ROUTES

    monkeypatch.setenv("UPRIGHT_TEST_ANSWER", answer if isinstance(answer, str) else json.dumps(answer))
    if approved:
        monkeypatch.setenv("SPECIMEN_APPROVED_INFERENCE", "true")
    else:
        monkeypatch.delenv("SPECIMEN_APPROVED_INFERENCE", raising=False)
    blobs = LocalBlobs(tmp_path / "blobs")
    canvas, (x, y, width, height) = photo(1)
    output = io.BytesIO()
    canvas.save(output, format="PNG")
    data = output.getvalue()
    asset = Asset(id="asset-1", sha256=hashlib.sha256(data).hexdigest(), blob_ref=blobs.put(data),
        media_type="image/png", size_bytes=len(data), width=canvas.width, height=canvas.height,
        filename="label.png", uploader="synthetic")
    if box is not None:
        x, y, width, height = box
    region = Region(asset_id=asset.id, x=x, y=y, width=width, height=height, order=0, method="sam3", version="1")
    route = READER_HUGGINGFACE_ROUTES[ROUTE]
    pins = {ROUTE: {"model_id": route.model_id, "provider": route.provider}} if pinned else {}
    run = Run(profile=Profile(), dependencies={"routes": pins,
        **({} if bound is None else {"reader_crop_bound": bound})})
    got = model_runtime.invoke_upright(SimpleNamespace(blobs=blobs, model_effect=upright_child),
        SimpleNamespace(id="specimen-1", asset=asset, run=run), region, ROUTE, 60.0, order)
    return got, blobs, canvas, region, route


def test_the_call_crosses_the_model_child_and_back(tmp_path, monkeypatch):
    answer = {"panel": 2, "certain": True, "words": WORDS}
    got, blobs, canvas, region, route = asked_through_the_child(tmp_path, monkeypatch, answer)
    assert got.code is None and got.answer == upright.PanelAnswer(**answer)
    assert got.sent and got.requests == 1 and got.usage["input_tokens"] > 0 and set(got.usage) == set(USAGE)
    record = got.record
    assert (record["model_id"], record["provider"], record["panel_side"]) == (route.model_id, route.provider, 768)
    # The four pictures sent are the module's own panels of this label.
    assert record["panel_sha256"] == [hashlib.sha256(panel).hexdigest() for panel in upright.panels(canvas, region)]
    assert hashlib.sha256(blobs.get(record["raw_ref"])).hexdigest() == record["raw_sha256"]
    assert record["order"] == [0, 1, 2, 3] and upright.named_turn(got) == 1


def test_a_sliver_labels_panels_are_padded_under_the_runs_crop_bound(tmp_path, monkeypatch):
    """A 160 by 3 label (53:1) is sent padded to 32:1 under a run's second crop bound, in
    every panel; under the first bound or none, its panels are what they were (2026-12-19:
    Baseten refuses an image past 40:1)."""
    v1 = {"version": "reader-crop-bound-v1", "max_side": 3_072, "max_pixels": 8_000_000,
        "max_bytes": 8_000_000}
    v2 = {**v1, "version": "reader-crop-bound-v2", "max_aspect": 32}
    answer = {"panel": 1, "certain": True, "words": WORDS}
    sliver = (0, 40, 160, 3)
    got, _, canvas, region, _ = asked_through_the_child(tmp_path / "v2", monkeypatch, answer,
        bound=v2, box=sliver)
    shown = upright.panels(canvas, region, bound=v2)
    assert got.record["panel_sha256"] == [hashlib.sha256(panel).hexdigest() for panel in shown]
    assert [pixels(panel)[0] for panel in shown] == [(160, 5), (5, 160), (160, 5), (5, 160)]
    unbounded = upright.panels(canvas, region)
    assert [pixels(panel)[0] for panel in unbounded] == [(160, 3), (3, 160), (160, 3), (3, 160)]
    for bound in (v1, None):
        got, _, canvas, region, _ = asked_through_the_child(tmp_path / str(bound is None), monkeypatch,
            answer, bound=bound, box=sliver)
        assert got.record["panel_sha256"] == [hashlib.sha256(panel).hexdigest() for panel in unbounded]


def test_under_the_first_crop_bound_panels_keep_a_large_colour_profile():
    """The first bound's byte bound never applied to panels: a photo carrying a 9 MB
    profile gives the same panels under it as under none (review of PR #505, round 2)."""
    from test_reader_crop_bound import PIN_V1, jpeg_with_profile, profile_bytes

    canvas, (x, y, width, height) = photo(1)
    image = jpeg_with_profile(canvas, profile_bytes(9_000_000))
    region = Region(asset_id="asset-1", x=x, y=y, width=width, height=height, order=0,
        method="sam3", version="1")
    unbounded = upright.panels(image, region)
    assert all(len(panel) > 8_000_000 for panel in unbounded)
    assert upright.panels(image, region, bound=PIN_V1) == unbounded


def test_the_confirming_call_sends_the_panels_in_its_own_order(tmp_path, monkeypatch):
    answer = {"panel": 3, "certain": True, "words": WORDS}
    order = upright.confirm_order(1)
    got, _, canvas, region, _ = asked_through_the_child(tmp_path / "a", monkeypatch, answer, order=order)
    shown = upright.panels(canvas, region)
    assert got.record["order"] == list(order)
    assert got.record["panel_sha256"] == [hashlib.sha256(shown[turn]).hexdigest() for turn in order]
    assert upright.named_turn(got, order) == 1
    # Anything but the first call's order or a confirming call's is sent nowhere.
    for wrong in ((0, 1, 2), (0, 1, 2, 2), (1, 2, 3, 4), (0, 1, 2, 3, 0), (3, 2, 1, 0), (1, 0),
            (2.0, 3.0, 1.0, 0.0), (2, 3, True, 0)):
        refused, *_ = asked_through_the_child(tmp_path / "-".join(map(str, wrong)), monkeypatch, answer, order=wrong)
        assert (refused.answer, refused.sent, refused.code) == (None, False, "upright_order_invalid")


def test_a_block_before_the_call_sends_nothing_and_a_malformed_answer_is_costed(tmp_path, monkeypatch):
    answer = {"panel": 2, "certain": True, "words": WORDS}
    unapproved, *_ = asked_through_the_child(tmp_path / "a", monkeypatch, answer, approved=False)
    assert (unapproved.answer, unapproved.sent, unapproved.usage) == (None, False, None)
    assert unapproved.code == "provider_data_policy_and_spending_approval_required"
    unpinned, *_ = asked_through_the_child(tmp_path / "b", monkeypatch, answer, pinned=False)
    assert (unpinned.answer, unpinned.sent, unpinned.code) == (None, False, "pinned_model_route_unavailable")
    # An answer that stays invalid after its one retry: both requests' reported tokens are its cost.
    malformed, *_ = asked_through_the_child(tmp_path / "c", monkeypatch, "malformed")
    assert (malformed.answer, malformed.sent, malformed.code) == (None, True, "model_malformed_response")
    assert malformed.usage is not None and malformed.usage["input_tokens"] > 0
    # A failed call with known tokens says how many requests the provider answered, so the
    # step gives back the rest: two here, one for an answer cut off at its output cap.
    assert malformed.requests == 2
    cut, *_ = asked_through_the_child(tmp_path / "e", monkeypatch, "cut-off")
    assert (cut.answer, cut.sent, cut.code) == (None, True, "model_usage_limit")
    assert (cut.usage, cut.requests) == ({"input_tokens": 2400, "output_tokens": 512}, 1)
    # An out-of-range panel is no answer either.
    wild, *_ = asked_through_the_child(tmp_path / "d", monkeypatch, {"panel": 9, "certain": True, "words": WORDS})
    assert (wild.answer, wild.code) == (None, "model_malformed_response")


@pytest.mark.parametrize(("status", "code"), [(429, "model_rate_limited"), (402, "model_provider_error")])
def test_a_refusal_of_the_first_request_is_recorded_as_not_sent_and_one_after_an_answer_is_unknown(
        tmp_path, monkeypatch, status, code):
    """Through the model child: an HTTP 429 or 402 answering the call's first request is a
    first-request refusal (`sent` False, recorded at zero: reliability.REFUSAL_HTTP_STATUSES).
    The same status after an answer in the same call follows an answer: the
    call's cost is not known and it stays held. Another provider error is not known either."""
    refused, *_ = asked_through_the_child(tmp_path / "a", monkeypatch, f"http_{status}")
    assert (refused.answer, refused.sent, refused.usage, refused.code) == (None, False, None, code)
    later, *_ = asked_through_the_child(tmp_path / "b", monkeypatch, f"malformed-then-http_{status}")
    assert (later.answer, later.sent, later.usage, later.code) == (None, True, None, code)
    other, *_ = asked_through_the_child(tmp_path / "c", monkeypatch, "http_409")
    assert (other.answer, other.sent, other.usage, other.code) == (None, True, None, "model_provider_error")


def test_an_answer_after_a_reply_with_unreported_tokens_has_an_unknown_cost(tmp_path, monkeypatch):
    """The call's total hides a first reply that reported no input tokens and may have been
    billed: the answer stands, its cost is not known (reliability.reported_usage)."""
    answer = {"panel": 2, "certain": True, "words": WORDS}
    got, *_ = asked_through_the_child(tmp_path, monkeypatch, "unreported-then:" + json.dumps(answer))
    assert got.answer == upright.PanelAnswer(**answer) and got.requests == 2
    assert got.usage is None and got.sent


def test_a_child_that_ends_without_an_answer_has_an_unknown_cost(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from specimen_digitization.application import model_runtime

    blobs = LocalBlobs(tmp_path / "blobs")
    region = Region(asset_id="asset-1", x=0, y=0, width=9, height=9, order=0, method="sam3", version="1")
    asset = SimpleNamespace(model_dump=lambda **_: {"id": "asset-1"})
    specimen = SimpleNamespace(id="specimen-1", asset=asset, run=Run())
    adapter = SimpleNamespace(blobs=blobs, model_effect=None)

    def ended(status, value=b"", cleanup=True):
        result = SimpleNamespace(status=status, cleanup_complete=cleanup, value=value)
        monkeypatch.setattr(model_runtime, "run_isolated", lambda *args, **kw: result)
        return model_runtime.invoke_upright(adapter, specimen, region, ROUTE, 30.0)

    for status in ("deadline_exceeded", "worker_failed"):
        got = ended(status)
        assert (got.answer, got.usage, got.sent, got.code) == (None, None, True, "child_" + status)
    assert ended("completed", cleanup=False).code == "child_cleanup_incomplete"
    assert ended("completed", b"not json").code == "unrecognized_answer"
    assert ended("completed", json.dumps({"status": "completed", "value": {"answer": {"panel": 7}}}).encode()).code == (
        "unrecognized_answer")
    # A first-request refusal (HTTP 429 or 402 on the first request) is recorded as not sent.
    refused = ended("completed", json.dumps({"status": "adapter_failure", "code": "model_rate_limited", "refused": True}).encode())
    assert (refused.sent, refused.usage, refused.code) == (False, None, "model_rate_limited")
    failed = ended("completed", json.dumps({"status": "adapter_failure", "code": "model_provider_error"}).encode())
    assert (failed.sent, failed.usage) == (True, None)
    # The isolated runner refusing its arguments never started a child; anything else may have.
    def refuse(*args, **kw):
        raise ValueError("timeout_seconds must be finite")

    monkeypatch.setattr(model_runtime, "run_isolated", refuse)
    assert model_runtime.invoke_upright(adapter, specimen, region, ROUTE, 30.0).sent is False

    def broke(*args, **kw):
        raise OSError("no more processes")

    monkeypatch.setattr(model_runtime, "run_isolated", broke)
    got = model_runtime.invoke_upright(adapter, specimen, region, ROUTE, 30.0)
    assert (got.sent, got.usage, got.code) == (True, None, "call_failed")


@pytest.mark.parametrize("private", (True, False))
def test_the_words_the_reader_copies_never_reach_telemetry(capfire, monkeypatch, private):
    """Under approved-content, the capture mode production runs in, the call's spans hold no
    word of the label. With the instrumentation every reading uses in its place (the
    control), the same words are on the spans: the check can fail."""
    import logfire
    from pydantic_ai.messages import ModelResponse, ToolCallPart
    from pydantic_ai.models.function import FunctionModel

    from specimen_digitization import model_gateway, observability, provider_privacy

    # A plain token: Logfire's own scrubbing would hide a word like "secret" for another reason.
    canary = "LABELCANARY-m2q8 Department of Geology"
    monkeypatch.delenv("SPECIMEN_TRACE_EXPORT_MODE", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("LOGFIRE_CAPTURE_MODE", "approved-content")
    monkeypatch.setattr(observability, "_configured_settings", None)
    monkeypatch.setattr(logfire, "configure", lambda **options: None)
    assert observability.configure_observability(send_to_logfire=False).include_content is True
    assert provider_privacy.approved_content_configured()
    if not private:
        monkeypatch.setattr(provider_privacy, "private_instrumentation", provider_privacy.agent_instrumentation)

    class Gateway:
        def __init__(self, timeout_seconds=None):
            pass

        def model_for(self, route_id):
            def respond(messages, info):
                arguments = json.dumps({"panel": 2, "certain": True, "words": canary})
                return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, arguments)], finish_reason="stop")

            return FunctionModel(respond, model_name="fake-reader")

    monkeypatch.setattr(model_gateway, "HuggingFaceModelGateway", Gateway)
    canvas, (x, y, width, height) = photo(1)
    region = Region(asset_id="asset-1", x=x, y=y, width=width, height=height, order=0, method="sam3", version="1")
    answer, _ = upright.ask_panels(upright.panels(canvas, region), ROUTE, 30.0)
    assert answer.words == canary
    spans = capfire.exporter.exported_spans_as_dict()
    assert "invoke_agent upright_turn_handwriting_qwen" in [span["name"] for span in spans]
    trace = json.dumps({"spans": spans, "logs": capfire.log_exporter.exported_logs_as_dicts()}, default=str)
    assert ("LABELCANARY" in trace) is (not private)
    # The pictures are on no span either way.
    assert "data:image/" not in trace and "iVBORw0KGgo" not in trace


def test_the_model_child_knows_the_operation_and_no_other_new_one():
    from specimen_digitization.observability import isolated_model_span

    with pytest.raises(ValueError, match="Unknown trusted model operation"):
        with isolated_model_span({}, operation="upright_turn"):
            pass


# ---------------------------------------------------------------- a profile without the setting


def record_bytes(tmp_path, name, adapters_of, *, setting, steps):
    """The stored record after each of `steps` workflow steps of an insect run, as bytes, with
    the ids and times a run draws fixed, so two runs of the same code are byte for byte the same."""
    from unittest import mock

    from specimen_digitization.application import domain, provider_circuit

    counter = iter(range(1, 10**6))

    def fixed_uuid():
        import uuid

        return uuid.UUID(int=next(counter))

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOON if tz else NOON.replace(tzinfo=None)

    canvas, box = photo(1)
    with (mock.patch.object(domain, "uuid4", fixed_uuid), mock.patch.object(domain, "datetime", Frozen),
            mock.patch.object(provider_circuit, "uuid4", fixed_uuid)):
        step, adapters, workflow, _ = start(tmp_path / name, lambda blobs: adapters_of(blobs, box), canvas,
            profile=INSECTS[0], setting=setting, monotonic=lambda: 100.0)
        out = []
        for _ in range(steps):
            saved = step()
            out.append(saved.model_dump_json().encode())
    return out, adapters


def test_an_insect_run_is_byte_for_byte_what_it_was_and_never_asks(tmp_path):
    """The insect profile leaves the setting off. Its run through the label finder and both
    readings stores the same bytes whether or not the adapters can ask, holds no trace of the
    step, and differs from the same run with the setting forced on: the comparison has teeth."""
    profile = INSECTS[0]
    assert profile.processing.upright is None
    steps = 1 + len(profile.model_routes)
    able, asked = record_bytes(tmp_path, "able", lambda blobs, box: Asked(blobs, [box], [reply(2)]),
        setting="profile", steps=steps)
    unable, _ = record_bytes(tmp_path, "unable", lambda blobs, box: Unable(blobs, [box]),
        setting="profile", steps=steps)
    assert able == unable
    assert asked.asked == [] and len(asked.read) == len(profile.model_routes)
    for stored in able:
        assert b"upright" not in stored and b"orientation" not in stored
        record = json.loads(stored)
        assert record["run"]["regions"][0]["rotation_quarter_turns"] == 0
        assert "upright" not in record["run"] and "upright" not in record["run"]["profile"]["execution"]
        assert [call["step"] for call in record["run"]["paid_calls"] if call["step"] == "upright"] == []
    # The readers were sent the label as the photo holds it.
    assert all(same_picture(crop, lying(1)) for _, _, crop in asked.read)

    # With the setting forced on, the same run differs from its second step on: the step ran.
    forced, forced_adapters = record_bytes(tmp_path, "forced",
        lambda blobs, box: Asked(blobs, [box], [reply(2)]), setting=RULE, steps=steps)
    assert forced != able and len(forced_adapters.asked) == 1
    assert json.loads(forced[1])["run"]["regions"][0]["rotation_quarter_turns"] == 1


def test_the_insect_profiles_stored_form_and_digest_do_not_change():
    """The published insect profile as the registry stores and digests it holds no `upright`
    key, in the plain registry and in its NVIDIA readers variant."""
    from specimen_digitization.application.storage import digest

    for environ in ({}, {"SPECIMEN_NVIDIA_STAGES": "readers"}):
        registry = published_registry(environ=environ)
        insect = next(profile for profile in registry.profiles if profile.id == "zoology_insects_slides")
        stored = insect.model_dump(mode="json")
        assert "upright" not in json.dumps(stored)
        assert digest(stored) == digest(CollectionProfile.model_validate(stored).model_dump(mode="json"))
        declared = [profile for profile in registry.profiles if profile.declares_fields]
        assert len(declared) == 9 and all(profile.processing.upright.route == ROUTE for profile in declared)
        assert all(ROUTE in profile.model_routes for profile in declared)
