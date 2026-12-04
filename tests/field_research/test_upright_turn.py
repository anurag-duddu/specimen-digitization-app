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

from specimen_digitization.application import upright, upright_step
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


@pytest.mark.parametrize(("given", "expected"), [
    (reply(1), (0, "high", True, None)),
    (reply(2), (1, "high", True, None)),
    (reply(3), (2, "high", True, None)),
    (reply(4), (3, "high", True, None)),
    (reply(0, words=""), (None, "none", False, "cannot_tell")),
    (reply(2, certain=False), (1, "low", False, "not_certain")),
    (reply(4, words=""), (3, "low", False, "no_words_read")),
    (reply(4, words="a . -"), (3, "low", False, "no_words_read")),
    (reply(4, words="Geology"), (3, "low", False, "no_words_read")),
    (upright.Reply(code="provider_deadline_outcome_unknown"), (None, "none", False, "provider_deadline_outcome_unknown")),
    (upright.Reply(), (None, "none", False, "no_answer")),
])
def test_a_turn_is_applied_only_on_a_certain_answer_with_words_read(given, expected):
    decision = upright.decide("region-1", given)
    assert (decision.turns, decision.confidence, decision.applied, decision.code) == expected
    assert decision.region_id == "region-1"
    # Whatever is not applied leaves the label as every run read it before.
    assert decision.applied is (decision.confidence == "high")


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
    # A route with no documented image-token rule, or no context length, cannot be sized.
    assert upright.call_bound_micros({k: v for k, v in price.items() if k != "image_tokens"}) is None
    assert upright.call_bound_micros({k: v for k, v in price.items() if k != "context_tokens"}) is None
    assert upright.call_bound_micros(None) is None


# ---------------------------------------------------------------- the step, through the workflow


class Asked(rig_module.SeeingFirstPass):
    """The rig's adapters with a label finder that returns `boxes`, the upright turn's call
    answered from `replies` in order, and readers that keep the crop each was sent
    (workflow.crop_bytes, as production's reader cuts it)."""

    def __init__(self, blobs, boxes, replies):
        super().__init__(blobs, rig_module.TEXT)
        self.boxes, self.replies = boxes, list(replies)
        self.asked, self.read = [], []

    def segment(self, specimen):
        answer = {"cross_check": {"concept": "text", "detections": []}}
        raw = json.dumps(answer, sort_keys=True).encode()
        specimen.run.segmentation = dict(answer, validation="valid", input_sha256=specimen.asset.sha256,
            blob_ref=self.blobs.put(raw), sha256=hashlib.sha256(raw).hexdigest())
        return [Region(asset_id=specimen.asset.id, x=x, y=y, width=width, height=height, order=order,
            method="sam3", version="1") for order, (x, y, width, height) in enumerate(self.boxes)]

    def upright_turn(self, specimen, region, route, seconds):
        self.asked.append((region.id, route, seconds, region.rotation_quarter_turns))
        answer = self.replies.pop(0)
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
    # One call, to the profile's reader, for the label as the photo holds it.
    [(asked_region, route, seconds, turn_when_asked)] = adapters.asked
    assert (asked_region, route, turn_when_asked) == (region.id, ROUTE, 0) and 0 < seconds <= upright_step.CALL_SECONDS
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
        f"(method reader-four-panels-v1 on {ROUTE}, confidence high)")
    assert not [word for word in WORDS.split() if len(word) > 3 and word in row.excerpt]
    record = json.loads(blobs.get(row.raw_ref))
    assert hashlib.sha256(blobs.get(row.raw_ref)).hexdigest() == row.digest
    assert record["answer"] == {"panel": turns_needed + 1, "certain": True, "words": WORDS}
    assert (record["method"], record["route"], record["usage"]) == (upright.METHOD, ROUTE, USAGE)
    verify_evidence(decided, blobs)

    # The call, in the cost record like every other paid step, settled to what it cost.
    prices = run.profile.execution.price_list
    cost = model_cost(prices, ROUTE, USAGE["input_tokens"], USAGE["output_tokens"])
    bound = upright.call_bound_micros(prices["models"][ROUTE])
    [call] = upright_calls(run)
    assert (call["kind"], call["route_id"], call["attempt"], call["outcome"]) == ("model", ROUTE, 1, "completed")
    assert (call["cost_basis"], call["cost_micros"], call["reserved_micros"]) == ("computed", cost, bound)
    assert call["usage"] == {"model_calls": 1, **USAGE} and 0 < cost < bound
    assert run.dependencies["ordinary_cost_settlements"]["upright:1"] == {"reserved_micros": bound, "settled_micros": cost}
    assert run.usage.reserved_cost_micros == segmented.run.usage.reserved_cost_micros + cost
    # Of the run's token and call limits it keeps what the call used.
    assert run.usage.reserved_tokens == segmented.run.usage.reserved_tokens + sum(USAGE.values())
    assert run.usage.external_calls == segmented.run.usage.external_calls + 1
    assert run.attempts["upright"] == 1 and "upright" not in run.completed_steps

    # Every reader's crop is the label upright, pixel for pixel.
    routes = run.profile.routes
    for _ in routes:
        step()
    assert [(region_id, route) for region_id, route, _ in adapters.read] == [(region.id, route) for route in routes]
    for _, _, crop in adapters.read:
        assert same_picture(crop, upright_label())
        assert not same_picture(crop, lying(turns_needed))
    assert len(adapters.asked) == 1  # Asked once, never again.


def test_an_upright_label_is_confirmed_and_left_as_it_is(tmp_path):
    canvas, box = photo(0)
    step, adapters, _, _ = start(tmp_path, lambda blobs: Asked(blobs, [box], [reply(1)]), canvas)
    step()
    run = step().run
    assert run.regions[0].rotation_quarter_turns == 0
    assert run.upright["regions"][0] == {"region_id": run.regions[0].id, "turns": 0, "confidence": "high", "applied": True}
    assert "none needed; applied" in turn_rows(run)[0].excerpt
    step()
    assert same_picture(adapters.read[0][2], upright_label())


@pytest.mark.parametrize(("answer", "code", "basis", "cost_known"), [
    (reply(2, certain=False), "not_certain", "computed", True),
    (reply(0, words=""), "cannot_tell", "computed", True),
    (reply(2, words=""), "no_words_read", "computed", True),
    (upright.Reply(code="model_malformed_response", usage=USAGE, requests=2), "model_malformed_response", "computed", True),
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
        assert call["cost_micros"] == cost and settled == {"reserved_micros": bound, "settled_micros": cost}
        assert run.usage.reserved_tokens == before.reserved_tokens + sum(usage.values())
        assert run.usage.external_calls == before.external_calls + answer.requests
    elif basis == "refused":
        # Nothing left the worker: a known zero, and nothing kept of the run's limits.
        assert call["cost_micros"] == 0 and settled == {"reserved_micros": bound, "settled_micros": 0}
        assert run.usage.reserved_cost_micros == before.reserved_cost_micros
        assert (run.usage.reserved_tokens, run.usage.external_calls) == (before.reserved_tokens, before.external_calls)
    else:
        # A cost nobody knows is held at the call's worst case, and so is the run's room.
        assert call["cost_micros"] == bound and call["outcome"] == "unknown" and settled is None
        assert run.usage.reserved_cost_micros == before.reserved_cost_micros + bound
        assert run.usage.actual_cost_micros is None
        assert run.usage.reserved_tokens == before.reserved_tokens + upright.TOKEN_LIMIT
        assert run.usage.external_calls == before.external_calls + upright.REQUESTS
    assert cost_known is (settled is not None)

    # The reader reads the label as the photo holds it, as every run did before.
    step()
    assert same_picture(adapters.read[0][2], lying(1))
    assert len(adapters.asked) == 1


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
    assert len(upright_calls(run)) == 2 and len(turn_rows(run)) == 2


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
    ("attempts", "attempts_used"),
    ("no_token_room", "run_limit"),
    ("no_call_room", "run_limit"),
])
def test_a_step_that_cannot_ask_ends_not_decided_and_reserves_nothing(tmp_path, change, reason):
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
    elif change == "attempts":
        run.attempts["upright"] = policy.max_attempts
    elif change == "no_token_room":
        # Room for every mandatory step ahead, and not one label's call beside it.
        ahead = upright_step._ahead(run)[0]
        run.profile.execution = policy.model_copy(update={
            "max_tokens": run.usage.reserved_tokens + ahead + upright.TOKEN_LIMIT - 1})
    elif change == "no_call_room":
        ahead = upright_step._ahead(run)[1]
        run.profile.execution = policy.model_copy(update={
            "max_external_calls": run.usage.external_calls + ahead + upright.REQUESTS - 1})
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

    tokens, calls, cost = upright_step._ahead(run)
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
        "max_tokens": run.usage.reserved_tokens + tokens + 2 * upright.TOKEN_LIMIT + 5})
    workflow.repository.save(rig_module.worker_principal(), segmented, segmented.version, "test-room", "room")
    decided = step().run
    assert len(adapters.asked) == 2
    assert [entry.get("code") for entry in decided.upright["regions"]] == [None, None, "not_asked"]
    # What is left is what the mandatory steps ahead reserve, and more.
    left = decided.profile.execution.max_tokens - decided.usage.reserved_tokens
    assert left >= tokens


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
    bound = upright.call_bound_micros(prices["models"][ROUTE])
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
    answers as UPRIGHT_TEST_ANSWER says (a JSON answer, or "malformed")."""
    import os

    from pydantic_ai.messages import BinaryContent, ModelResponse, ToolCallPart
    from pydantic_ai.models.function import FunctionModel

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
                arguments = "{}" if answer == "malformed" else answer
                return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, arguments)], finish_reason="stop")

            return FunctionModel(respond, model_name="fake-reader")

    model_gateway.HuggingFaceModelGateway = Gateway
    return model_child(payload)


def asked_through_the_child(tmp_path, monkeypatch, answer, *, pinned=True, approved=True):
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
    region = Region(asset_id=asset.id, x=x, y=y, width=width, height=height, order=0, method="sam3", version="1")
    route = READER_HUGGINGFACE_ROUTES[ROUTE]
    pins = {ROUTE: {"model_id": route.model_id, "provider": route.provider}} if pinned else {}
    run = Run(profile=Profile(), dependencies={"routes": pins})
    got = model_runtime.invoke_upright(SimpleNamespace(blobs=blobs, model_effect=upright_child),
        SimpleNamespace(id="specimen-1", asset=asset, run=run), region, ROUTE, 60.0)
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
    assert upright.decide(region.id, got).turns == 1 and upright.decide(region.id, got).applied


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
    # An out-of-range panel is no answer either.
    wild, *_ = asked_through_the_child(tmp_path / "d", monkeypatch, {"panel": 9, "certain": True, "words": WORDS})
    assert (wild.answer, wild.code) == (None, "model_malformed_response")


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
    # A refusal before any work (HTTP 429 on the first request) sent nothing that is billed.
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
