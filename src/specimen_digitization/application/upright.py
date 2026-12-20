"""The upright turn of a label: which quarter turn stands its writing upright.

WHY. A reader reads a label's crop as the photo holds it. The collections program measured
(2026-12-04, 223 label photos of nine collections) that 54 of 60 Economic Geology photos were
shot sideways and that 29 of the 60 cleared without a person once the files were turned
upright, against 3 as shot. Every crop already follows its region's own turn
(`Region.rotation_quarter_turns`, region_pixels.region_png), and so do the second opinion and
the app; until this module only a person set it, in the app's region editor.

WHAT IS ASKED. One label, cut from the photo's canonical pixels and fitted inside PANEL_SIDE
pixels, is shown to one of the profile's own readers four times in one request, each panel a
different quarter turn clockwise. Each panel is made by `region_png` itself, so a panel shows
exactly what a reader would be sent under that turn. The reader names the panel whose writing
stands upright (or 0: none, cannot tell), says whether it is certain, and copies a few words
it read there. The first call shows the turns in order (FIRST_ORDER: as the photo holds it,
then one, two and three quarter turns). When its answer names a turn, a second, confirming
call shows the same four panels in another order (`confirm_order`): the two other turns,
then the turn it named, then the label as the photo holds it, last.

WHAT COUNTS (`decide`). An answer is confident only when the reader names a panel, says it is
certain, and the words it copied are at least MIN_WORDS words of two letters or digits each.
A turn is stored on the region only when both calls confidently name it. Anything else leaves
the turn at 0, which is how every run read its labels before: no answer, a failed call,
"cannot tell", an uncertain answer, one without readable words, or a confirming call that
names anything else.

WHY TWO CALLS. Measured on the program's 302 labels of 223 photos, each disputed label settled
by eye (2026-12-04; collections-program runs upright-measure-1 and upright-orders-1). One
call in the fixed order found the panel of a label that needs a turn 97 times in 99, and
would have turned away 36 of the 203 labels that were upright as shot: the reader misses the
panel in the first position about one time in five, whichever turn is shown there, and as
shot is first. With the confirming call, in which as shot is the last panel, 4 upright
labels of the 203 are turned away, 91 of the 99 turns are stored, none is stored wrong, and
8 labels that need a turn are left as shot, as every label was before. All 54 of the
Economic Geology labels that need a turn are stored and none of its upright ones is turned.

WHY THIS CONFIRMING CALL. A confirming call of two panels (the named turn, then as shot) was
measured beside it: 1 upright label turned away, 82 turns stored, 2 of the Economic Geology
turns lost. The program's coordinator ruled between the two (2026-12-04): a label turned
away is read sideways and held for a person, who can correct the turn in the region editor,
and a missed turn is how labels were read before; both fail safe, so the rule that reads more
labels upright is the one built.

WHY A READER AND NOT A LOCAL DETECTOR. The worker image is python:3.12-slim with the locked
Python packages only (containers/worker/Dockerfile): no Tesseract, no system package, and the
image's inputs are immutable. Pillow alone can tell the axis of printed lines, not which way
up they are, and the labels include handwriting and cards in several directions. The call is
one of the profile's pinned reader routes at its pinned price: no new provider, no new model.

WHAT IT COSTS. A call is four panels of at most PANEL_SIDE pixels a side, the instructions and
an answer capped at OUTPUT_CAP tokens: measured about USD 0.0004 a call at the pilot price
list. A label costs one call when the first answer
names it as the photo holds it and two when it names a turn. `call_bound_micros` is one
call's worst case; the step reserves both calls for a label before it asks (upright_step.py).

The instructions are fixed here and named by METHOD in every record: they are no managed
prompt, so a change to them is a reviewed change with a new METHOD.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .domain import Evidence, Region

VERSION = "upright-turn-v1"
METHOD = "reader-four-panels-confirmed-v1"
STEP = "upright"
SOURCE = "upright"
# Not "derived": field research reads derived rows for values (catalogue_code, step).
KIND = "orientation"
LOCATOR = "check:upright_turn"
# The longer side of each panel, in pixels.
PANEL_SIDE = 768
PANELS = 4
# One answer's cap, and the requests one call may make: the agent asks again once when the
# answer does not validate, as a reading does.
OUTPUT_CAP = 512
REQUESTS = 2
# The call's own token limit (run_agent_bounded): both requests' input and output.
TOKEN_LIMIT = 12_000
MIN_WORDS = 2
# The turns the first call shows, in order: Panel k is turn FIRST_ORDER[k - 1].
FIRST_ORDER = (0, 1, 2, 3)
# The calls one label may take: the first, and the confirming one.
CALLS = 2

INSTRUCTIONS = (
    "You are shown one photograph of a museum specimen label four times, as Panel 1, "
    "Panel 2, Panel 3 and Panel 4. Every panel is the same picture, turned by a different "
    "quarter turn. Find the panel in which the label's writing is upright: its lines run "
    "from left to right and its letters stand the right way up, as you would hold the "
    "label to read it. If the label carries writing in more than one direction, choose the "
    "panel in which most of its writing is upright.\n"
    "Answer with:\n"
    "- panel: the number of that panel, 1 to 4; or 0 when no panel shows writing you can "
    "read, or you cannot tell which panel is upright.\n"
    "- certain: true only when you can read words in that panel and are sure it is the "
    "upright one.\n"
    "- words: up to eight consecutive words you read in that panel, copied exactly as "
    "written; an empty string when panel is 0.\n"
    "Do not describe the label and do not answer anything else."
)


class PanelAnswer(BaseModel):
    """The reader's answer (INSTRUCTIONS)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    panel: int = Field(ge=0, le=PANELS)
    certain: bool
    words: str = Field(max_length=400)


Confidence = Literal["high", "low", "none"]


@dataclass(frozen=True)
class Reply:
    """What one call came to (ProductionAdapters.upright_turn; a test's own adapter).

    `answer` is the reader's validated answer, or None with the `code` it failed with.
    `usage` is what the provider reported for every request the call sent
    (reliability.reported_usage), or None when that is not known. `requests` is the
    requests the provider answered, 0 when that is not known. `sent` is False when
    no request left the worker, or on a first-request refusal
    (reliability.REFUSAL_HTTP_STATUSES): recorded at zero. A call with neither usage
    nor `sent=False` has an unknown cost.
    `record` is what the child stored of the call (model, provider, the answer's stored
    responses, each panel's digest), kept in the region's evidence record.
    """

    answer: PanelAnswer | None = None
    code: str | None = None
    usage: dict | None = None
    sent: bool = True
    requests: int = 0
    record: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Decision:
    """One region's decision: the quarter turns clockwise the reader named (None when it
    named none), the confidence (`decide`), and whether the turn is the region's now."""

    region_id: str
    turns: int | None
    confidence: Confidence
    applied: bool
    code: str | None = None

    def summary(self) -> dict:
        return {"region_id": self.region_id, "turns": self.turns, "confidence": self.confidence,
            "applied": self.applied, **({"code": self.code} if self.code else {})}


def readable_words(words: str) -> int:
    """How many of the copied words hold two letters or digits or more."""
    return sum(1 for word in words.split() if sum(c.isalnum() for c in word) >= 2)


def confirm_order(turn: int) -> tuple[int, int, int, int]:
    """The confirming call's panels for a first answer that named `turn` (1 to 3): the two
    other turns, then that turn, then the label as the photo holds it. As measured
    (upright-orders-1, its "confirm" arm): the reader misses the first position most, and
    neither the named turn nor as shot stands there."""
    return (*(other for other in (1, 2, 3) if other != turn), turn, 0)


def valid_order(order) -> bool:
    """The orders a call may show: the first call's, or a confirming call's."""
    return all(type(turn) is int for turn in order) and (
        order == FIRST_ORDER or order in {confirm_order(turn) for turn in (1, 2, 3)})


def named_turn(reply: Reply | None, order: tuple[int, ...] = FIRST_ORDER) -> int | None:
    """The turn a reply confidently names when its panels were shown in `order`, or None."""
    answer = reply.answer if reply is not None else None
    if (answer is None or not 1 <= answer.panel <= len(order) or not answer.certain
            or readable_words(answer.words) < MIN_WORDS):
        return None
    return order[answer.panel - 1]


def decide(region_id: str, first: Reply, confirm: Reply | None = None) -> Decision:
    """The module's rule: a turn is applied only when the first call names it confidently
    and the confirming call (its panels `confirm_order` of that turn) names it too. A first
    answer that confidently names the label as the photo holds it needs no second call."""
    answer = first.answer
    if answer is None:
        return Decision(region_id, None, "none", False, first.code or "no_answer")
    if not 1 <= answer.panel <= len(FIRST_ORDER):
        return Decision(region_id, None, "none", False, "cannot_tell")
    turns = FIRST_ORDER[answer.panel - 1]
    if not answer.certain:
        return Decision(region_id, turns, "low", False, "not_certain")
    if readable_words(answer.words) < MIN_WORDS:
        return Decision(region_id, turns, "low", False, "no_words_read")
    if turns == 0:
        return Decision(region_id, 0, "high", True)
    if named_turn(confirm, confirm_order(turns)) != turns:
        return Decision(region_id, turns, "low", False, "not_confirmed")
    return Decision(region_id, turns, "high", True)


def panels(image, region, side: int = PANEL_SIDE, bound: dict | None = None) -> list[bytes]:
    """The region's crop fitted inside `side` pixels, as four PNGs: as the photo holds it,
    then one, two and three quarter turns clockwise. Each is `region_png`'s own output for
    that turn, so the picture at index k is what a reader is sent when the region's turn is
    k. Under a run's bound that bounds the aspect (`bound`, region_pixels.crop_bound_of,
    the second version) each panel is cut under it, so a sliver is padded as a reading's
    crop is. Under the first version or none a panel is cut with no bound, as it always
    was: the first version's byte bound would leave a large colour profile out of it."""
    from PIL import Image

    from .region_pixels import region_png

    crop = image.crop((region.x, region.y, region.x + region.width, region.y + region.height)).convert("RGB")
    crop.thumbnail((side, side), Image.Resampling.LANCZOS)
    whole = {"asset_id": region.asset_id, "x": 0, "y": 0, "width": crop.width, "height": crop.height,
        "order": 0, "method": "upright_panel", "version": VERSION}
    bound = bound if bound is not None and "max_aspect" in bound else None
    return [region_png(crop, Region(**whole, rotation_quarter_turns=turn), bound) for turn in range(PANELS)]


def request_parts(images: list[bytes]) -> list:
    """The request: each panel's name, then its picture."""
    from pydantic_ai import BinaryContent

    parts: list = ["Which panel shows the label upright?"]
    for number, data in enumerate(images, start=1):
        parts += [f"Panel {number}:", BinaryContent(data=data, media_type="image/png")]
    return parts


def prompt_tokens() -> int:
    """The instructions, the panels' names and the answer's schema, counted in bytes, with
    the chat template around them (lane_reservations.PROMPT_FRAMING_TOKENS)."""
    from .lane_reservations import PROMPT_FRAMING_TOKENS

    schema = json.dumps(PanelAnswer.model_json_schema())
    return len(INSTRUCTIONS.encode()) + len(schema.encode()) + 64 + PROMPT_FRAMING_TOKENS


def call_bound_micros(price: dict | None, side: int = PANEL_SIDE) -> int | None:
    """One call's worst case at `price` (a route's row of the run's price list): REQUESTS
    requests, each four panels of `side` pixels a side under the route's documented
    image-token rule, the prompt, and an answer of OUTPUT_CAP tokens
    (lane_reservations.call_micros). The price row's `max_input_tokens` is not applied: the
    request is sent whole whatever it names, so it bounds nothing here. None when the route
    has no such rule or no context length: the call cannot be sized, and is not made."""
    from .lane_reservations import call_micros, image_tokens

    if not price or not price.get("context_tokens") or not price.get("image_tokens"):
        return None
    tokens = PANELS * image_tokens(price["image_tokens"], side, side) + prompt_tokens()
    return call_micros({**price, "max_output_tokens": OUTPUT_CAP, "max_input_tokens": None}, tokens)


def route_price(run) -> dict | None:
    """The price row of the route the run's profile asks, or None. Read through the price
    list's own model: a stored record's numbers may come back as doubles (SQL Connect's
    Struct transport), and a reservation is a whole number of micro-dollars. A row that
    model refuses is no price."""
    from pydantic import ValidationError

    from .collection_profiles import ModelPrice

    policy = run.profile.execution
    rule, prices = policy.upright, policy.price_list
    if not isinstance(rule, dict) or not isinstance(prices, dict):
        return None
    models = prices.get("models")
    row = models.get(rule.get("route")) if isinstance(models, dict) else None
    if not isinstance(row, dict):
        return None
    try:
        return ModelPrice.model_validate(row).model_dump(mode="json")
    except ValidationError:
        return None


def ask_panels(images: list[bytes], route: str, seconds: float):
    """One request to `route` with the four panels, in the order given: (the validated
    answer, the run's result).
    The product's call (ask_direct) and the program's measurement script both make it here,
    so what is measured is what runs. Raises what run_agent_bounded raises, with the
    requests the provider answered before the failure as its `requests`."""
    from pydantic_ai import Agent
    from pydantic_ai.models.wrapper import WrapperModel
    from pydantic_ai.usage import UsageLimits

    from ..field_research.experts import ClientTimeouts
    from ..model_gateway import HuggingFaceModelGateway
    from ..provider_privacy import PrivateProviderModel, private_instrumentation
    from .reliability import run_agent_bounded

    class Answered(WrapperModel):
        """Counts the requests that came back with an answer."""

        answered = 0

        async def request(self, messages, model_settings, model_request_parameters):
            response = await self.wrapped.request(messages, model_settings, model_request_parameters)
            self.answered += 1
            return response

    gateway = HuggingFaceModelGateway(timeout_seconds=seconds / 2)
    counted = Answered(ClientTimeouts(gateway.model_for(route)))
    agent = Agent(
        PrivateProviderModel(counted),
        name="upright_turn_" + route.replace("-", "_"),
        output_type=PanelAnswer,
        instructions=INSTRUCTIONS,
        model_settings={"max_tokens": OUTPUT_CAP},
    )
    # The answer copies words of the label, and nothing of this step puts label text in
    # telemetry: the spans record no message, no output and no image under any capture mode,
    # approved-content included. The whole answer is kept in the run's evidence (evidence_row).
    agent.instrument = private_instrumentation()
    try:
        result = run_agent_bounded(agent, request_parts(images), timeout_seconds=seconds,
            usage_limits=UsageLimits(request_limit=REQUESTS, total_tokens_limit=TOKEN_LIMIT))
    except Exception as exc:
        exc.requests = counted.answered
        raise
    return result.output, result


def ask_direct(blobs, specimen, region, route: str, seconds: float, order=None) -> dict:
    """The call itself, in the model child (model_runtime): the reader's answer with its
    tokens and what was stored of it. `order` is the turn each panel shows (FIRST_ORDER when
    None; `confirm_order` for the confirming call). Raises what a reading raises
    (OperationalBlock before anything is sent; reliability.AdapterFailure, ReadingStopped),
    which the child maps."""
    import os
    import time

    from pydantic_ai.exceptions import UsageLimitExceeded
    from pydantic_ai.messages import ModelMessagesTypeAdapter

    from ..model_gateway import READER_HUGGINGFACE_ROUTES
    from .reliability import ReadingStopped, reported_usage, stopped_usage
    from .region_pixels import crop_bound_of
    from .source_pixels import source_image
    from .workflow import OperationalBlock

    if os.getenv("SPECIMEN_APPROVED_INFERENCE") != "true":
        raise OperationalBlock("provider_data_policy_and_spending_approval_required")
    selected = READER_HUGGINGFACE_ROUTES.get(route)
    pinned = specimen.run.dependencies.get("routes", {}).get(route)
    # Only a reader's route, pinned by this run with image input, is sent a crop
    # (HARNESS.md section 5): the same test a reading makes.
    if (selected is None or not selected.serves_with_images("handwriting_transcriber") or not pinned
            or pinned != {"model_id": selected.model_id, "provider": selected.provider}):
        raise OperationalBlock("pinned_model_route_unavailable")
    order = FIRST_ORDER if order is None else tuple(order)
    if not valid_order(order):
        raise OperationalBlock("upright_order_invalid")
    with source_image(specimen.asset, blobs) as image:
        shown = panels(image, region, bound=crop_bound_of(specimen.run))
    images = [shown[turn] for turn in order]
    started = time.monotonic()
    try:
        answer, result = ask_panels(images, route, seconds)
    except UsageLimitExceeded as exc:
        # The requests the provider answered go with the failure (ask_panels sets them; the
        # child passes them on), so the step gives back the rest of what the call reserved.
        stopped = ReadingStopped("model_usage_limit", stopped_usage(exc))
        stopped.requests = getattr(exc, "requests", 0)
        raise stopped from exc
    responses = [m for m in result.all_messages() if m.kind == "response"]
    raw = ModelMessagesTypeAdapter.dump_json(responses)
    return {
        "answer": answer.model_dump(mode="json"),
        # Every request's reported tokens, or None: an answer that came after a first reply
        # whose tokens the provider did not report has an unknown cost (reliability.reported_usage).
        "usage": reported_usage(result.all_messages(), result.usage, completed=True),
        "requests": result.usage.requests,
        "record": {
            "model_id": selected.model_id,
            "provider": selected.provider,
            "provider_model_id": getattr(responses[-1], "model_name", None) if responses else None,
            "raw_ref": blobs.put(raw),
            "raw_sha256": hashlib.sha256(raw).hexdigest(),
            "order": list(order),
            "panel_sha256": [hashlib.sha256(data).hexdigest() for data in images],
            "panel_side": PANEL_SIDE,
            "latency_seconds": round(time.monotonic() - started, 3),
        },
    }


EXCERPT = "upright turn: {turn}; {applied} (method {method} on {route}, confidence {confidence}{code})"


def is_turn_row(row) -> bool:
    return row.kind == KIND and row.source == SOURCE and row.locator == LOCATOR


def evidence_row(decision: Decision, first: Reply, confirm: Reply | None = None, *, asset_id: str, route: str,
        blobs) -> Evidence:
    """One asked region's decision as the run's evidence row. Its excerpt names the turn, the
    method and the confidence and never a word of the label; its stored record holds each
    call's whole answer (the words it copied among it) and what the child stored of the call.
    `confirm` is None when no confirming call was asked."""

    def call(reply):
        return None if reply is None else {
            "answer": reply.answer.model_dump(mode="json") if reply.answer else None,
            "code": reply.code, "usage": reply.usage, "requests": reply.requests, "call": reply.record}

    record = json.dumps({
        "version": VERSION, "method": METHOD, "route": route, "decision": decision.summary(),
        "first": call(first), "confirm": call(confirm),
    }, sort_keys=True).encode()
    turn = "not decided" if decision.turns is None else (
        "none needed" if decision.turns == 0 else f"{decision.turns} quarter turn(s) clockwise")
    excerpt = EXCERPT.format(turn=turn, applied="applied" if decision.applied else "not applied",
        method=METHOD, route=route, confidence=decision.confidence,
        code=f", {decision.code}" if decision.code else "")
    return Evidence(kind=KIND, asset_id=asset_id, region_id=decision.region_id, source=SOURCE, locator=LOCATOR,
        excerpt=excerpt, raw_ref=blobs.put(record), digest=hashlib.sha256(record).hexdigest())
