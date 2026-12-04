"""The LLM first pass (stage 6): a label's reading units.

first_pass_units_direct cuts one label's readings into reading units and judges the image at
each unit (docs/product-requirements/FIRST_PASS_UNITS_AND_SPECIMEN_ONTOLOGY.md section 3). It
settles nothing: its decision names no reading, and each of the alignment's differences carries
the verdict uncertain (_unpicked). A call stopped at its caps gives alignment_units, as does the
workflow for a label with one reading or with a first pass given up on. WP 1.8 of
docs/execution/units/PLAN.md removed the old first pass, which preferred a reader; g19_pick and
supports stay for the integrity check of the runs it wrote (integrity.verify_evidence).
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import string
import time
import unicodedata
from types import SimpleNamespace

from typing import Literal

from pydantic import BaseModel, Field, ValidationError
from pydantic_ai import Agent, BinaryContent, ModelRetry
from pydantic_ai.exceptions import UsageLimitExceeded
from pydantic_ai.messages import ModelMessagesTypeAdapter
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.usage import UsageLimits

from ..model_gateway import HuggingFaceModelGateway
from ..prompts import PromptName, ResolvedPrompt
from ..provider_privacy import PrivateProviderModel
from .domain import (
    MANDATORY,
    FirstPassDecision,
    FirstPassDifference,
    LookupStatus,
    Observation,
    ReaderHandoff,
    ReadingSpan,
    RunFinding,
)
from .reading_units import (
    NOT_VISIBLE,
    PERSON,
    UNCERTAIN,
    ReadingUnit,
    ReadingUnits,
    UnitText,
    declared_profile_for_run,
    part_roles,
    splits_a_range,
)
from .reading_units import problems as unit_problems

_TOKEN = re.compile(r"\w+|[^\w\s]")
SYNTHETIC_RATIONALE = "Synthetic fixture: no visual evidence."
# A first pass stopped by its caps selects no reading, and its label gets alignment_units.
CAP_RATIONALE = (
    "The first pass reached its token cap before an answer; no reading was selected."
)
# A first pass given up on after its last attempt failed (HARNESS.md section 3,
# Failures): a warning beside the record, `first_pass_given_up:<region>:<code>`.
GIVEN_UP = "first_pass_given_up"
GIVEN_UP_RULES = "first-pass-given-up-v1"


def _span(text: str, tokens: list[re.Match], start: int, end: int) -> ReadingSpan:
    if end > start:
        first, last = tokens[start].start(), tokens[end - 1].end()
    else:
        first = last = tokens[start - 1].end() if start else 0
    return ReadingSpan(start=first, end=last, text=text[first:last])


def _pair_tokens(a: list[str], b: list[str]) -> list[tuple[tuple, tuple]]:
    """Align a replaced block token by token: substituting a similar token
    costs less than deleting one and inserting another (Needleman-Wunsch)."""

    def substitute(x: str, y: str) -> float:
        return 1 - difflib.SequenceMatcher(None, x.lower(), y.lower()).ratio()

    cost = [[float(i + j) for j in range(len(b) + 1)] for i in range(len(a) + 1)]
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            cost[i][j] = min(
                cost[i - 1][j] + 1,
                cost[i][j - 1] + 1,
                cost[i - 1][j - 1] + substitute(a[i - 1], b[j - 1]),
            )
    pairs, i, j = [], len(a), len(b)
    while i or j:
        if (
            i
            and j
            and cost[i][j] == cost[i - 1][j - 1] + substitute(a[i - 1], b[j - 1])
        ):
            pairs.append(((i - 1, i), (j - 1, j)))
            i, j = i - 1, j - 1
        elif i and cost[i][j] == cost[i - 1][j] + 1:
            pairs.append(((i - 1, i), (j, j)))
            i -= 1
        else:
            pairs.append(((i, i), (j - 1, j)))
            j -= 1
    return pairs[::-1]


def reading_differences(
    first: str, second: str
) -> list[tuple[ReadingSpan, ReadingSpan]]:
    """Token differences between two readings, as exact spans of each reading.

    Differences in whitespace alone are dropped. A replaced block of at most
    twelve tokens a side is aligned token by token, so each difference stays
    as small as the alignment allows.
    """
    left, right = list(_TOKEN.finditer(first)), list(_TOKEN.finditer(second))
    matcher = difflib.SequenceMatcher(
        a=[m.group() for m in left], b=[m.group() for m in right], autojunk=False
    )
    differences = []
    for op, i1, i2, j1, j2 in matcher.get_opcodes():
        block = _span(first, left, i1, i2).text, _span(second, right, j1, j2).text
        if op == "equal" or "".join(block[0].split()) == "".join(block[1].split()):
            continue
        pairs = [((i1, i2), (j1, j2))]
        if op == "replace" and i2 - i1 <= 12 and j2 - j1 <= 12:
            pairs = [
                ((i1 + a1, i1 + a2), (j1 + b1, j1 + b2))
                for (a1, a2), (b1, b2) in _pair_tokens(
                    [m.group() for m in left[i1:i2]], [m.group() for m in right[j1:j2]]
                )
            ]
        for (a1, a2), (b1, b2) in pairs:
            a, b = _span(first, left, a1, a2), _span(second, right, b1, b2)
            if "".join(a.text.split()) != "".join(b.text.split()):
                differences.append((a, b))
    return differences


def _segments(first: str, other: str, left: list[re.Match], right: list[re.Match]):
    """Two readings' token alignment as reading_differences makes it, as
    consecutive segments (i1, i2, j1, j2, equal) that cover both readings'
    tokens: each equal block whole, and every other block split as
    reading_differences splits it (a replaced block of at most twelve tokens a
    side, unless it differs in whitespace alone, token by token)."""
    matcher = difflib.SequenceMatcher(
        a=[m.group() for m in left], b=[m.group() for m in right], autojunk=False
    )
    segments = []
    for op, i1, i2, j1, j2 in matcher.get_opcodes():
        if op == "equal":
            segments.append((i1, i2, j1, j2, True))
            continue
        block = _span(first, left, i1, i2).text, _span(other, right, j1, j2).text
        pairs = [((i1, i2), (j1, j2))]
        if (
            op == "replace"
            and i2 - i1 <= 12
            and j2 - j1 <= 12
            and "".join(block[0].split()) != "".join(block[1].split())
        ):
            pairs = [
                ((i1 + a1, i1 + a2), (j1 + b1, j1 + b2))
                for (a1, a2), (b1, b2) in _pair_tokens(
                    [m.group() for m in left[i1:i2]], [m.group() for m in right[j1:j2]]
                )
            ]
        segments += [(a1, a2, b1, b2, False) for (a1, a2), (b1, b2) in pairs]
    return segments


def _clusters(intervals) -> list[tuple[int, int]]:
    """The pairwise differences' token intervals on the first reading, merged
    where a difference crosses another: intervals that overlap by at least one
    token are one difference, as is an insertion point inside one; intervals
    that only touch stay apart, and insertions at one point are one. In reading
    order, an insertion before the tokens that start at its point."""
    merged: list[list[int]] = []
    for start, end in sorted({(s, e) for s, e in intervals if s < e}):
        if merged and start < merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    points = {
        s for s, e in intervals if s == e and not any(a < s < b for a, b in merged)
    }
    return sorted([*((a, b) for a, b in merged), *((p, p) for p in points)])


def reading_differences_among(texts) -> list[tuple[ReadingSpan, ...]]:
    """Token differences among two or more readings, one exact span per reading.

    Two readings: reading_differences, unchanged. With more, each later reading
    is aligned with the first as reading_differences aligns two (_segments),
    and the pairwise differences are merged on the first reading's tokens
    (_clusters): a difference grows until each of its ends is a point where
    every reading is aligned with the first, so it is as small as the pairwise
    alignments allow. Each reading's span is its text between those points:
    empty, at the offset where its text would be, when it has nothing there
    (an insertion in another reading, or an empty reading). A difference whose
    spans are all equal ignoring whitespace is dropped.
    """
    texts = list(texts)
    if len(texts) < 2:
        raise ValueError("Differences need two or more readings")
    if len(texts) == 2:
        return reading_differences(*texts)
    tokens = [list(_TOKEN.finditer(text)) for text in texts]
    first = tokens[0]
    intervals: list[tuple[int, int]] = []
    # For each later reading: the first reading's token boundaries mapped to its
    # own, lowest and highest (they differ where it inserted tokens).
    bounds = []
    for text, other in zip(texts[1:], tokens[1:]):
        low: dict[int, int] = {}
        high: dict[int, int] = {}

        def align(i: int, j: int) -> None:
            low[i], high[i] = min(low.get(i, j), j), max(high.get(i, j), j)

        align(0, 0)
        align(len(first), len(other))
        for i1, i2, j1, j2, equal in _segments(texts[0], text, first, other):
            if equal:
                for step in range(i2 - i1 + 1):
                    align(i1 + step, j1 + step)
            else:
                align(i1, j1)
                align(i2, j2)
                intervals.append((i1, i2))
        bounds.append((low, high))
    differences = []
    for start, end in _clusters(intervals):
        spans = [_span(texts[0], first, start, end)]
        for text, other, (low, high) in zip(texts[1:], tokens[1:], bounds):
            if start == end:
                spans.append(_span(text, other, low[start], high[start]))
            else:
                spans.append(_span(text, other, high[start], low[end]))
        if len({"".join(span.text.split()) for span in spans}) > 1:
            differences.append(tuple(spans))
    return differences


def is_material(spans) -> bool:
    """More than capitalization: the spans differ once lower-cased, so a spelling
    variant stays material. The code decides it, not the model (the coordinator's
    12:31Z reading and 14:05Z ruling; HARNESS.md section 3)."""
    return len({span.text.lower() for span in spans}) > 1


def supports(difference, selected: str | None) -> bool:
    """Whether a difference's verdict supports the selected reading: it names
    that reading, or a reading whose text there is the selected reading's,
    compared as is_material compares them (lower-cased). With two readings a
    material difference's two texts differ, so only a verdict naming the
    selected reading supports it; with more, readers that agree at a
    difference share its verdict."""
    if difference.verdict == selected:
        return True
    spans = difference.spans
    return (
        selected in spans
        and difference.verdict in spans
        and spans[difference.verdict].text.lower() == spans[selected].text.lower()
    )


def g19_pick(selected: str | None, differences) -> str | None:
    """The picked reading, or None when a material difference does not support
    it: material ambiguity returns no reading (G19; the coordinator's 12:31Z
    reading; HARNESS.md section 3). The integrity check of a stored run reads it
    (integrity.verify_evidence): the old first pass's records hold picks."""
    if any(
        is_material(d.spans.values()) and not supports(d, selected) for d in differences
    ):
        return None
    return selected


class InputBoundModel(WrapperModel):
    """Sends a request only when its input cannot exceed the route's bound, so
    the call never spends past its reservation (lane_reservations). A first
    request over the bound blocks the step; a retry over it stops the call at
    its cap, which gives the label alignment_units (first_pass_units_direct)."""

    def __init__(self, wrapped, bound: int, rule: dict | None):
        super().__init__(wrapped)
        self.bound, self.rule = bound, rule

    async def request(self, messages, model_settings, model_request_parameters):
        from .lane_reservations import request_input_tokens
        from .workflow import OperationalBlock

        size = request_input_tokens(messages, model_request_parameters, self.rule)
        if size is None or size > self.bound:
            if not any(message.kind == "response" for message in messages):
                raise OperationalBlock("first_pass_input_over_bound")
            raise UsageLimitExceeded("The retry's input could exceed its bound")
        return await self.wrapped.request(
            messages, model_settings, model_request_parameters
        )


def _prepared(adapter, specimen, region, readings):
    """The checks first_pass_units_direct makes before it sends anything, and what it sends
    with: the pinned route's model (bounded by its input and output caps), the pinned prompt
    (prompt__first_pass_units) and the crop."""
    from .lane_reservations import image_rule
    from .workflow import OperationalBlock, crop_bytes

    if os.getenv("SPECIMEN_APPROVED_INFERENCE") != "true":
        raise OperationalBlock("provider_data_policy_and_spending_approval_required")
    if not 2 <= len(readings) <= len(string.ascii_uppercase):
        # Two or more readings, one reader letter each (build_units_request): this
        # call could letter 26. A profile names at most 8 readers, so a label
        # never has more (review_risk.MAX_LABEL_READINGS).
        raise OperationalBlock("first_pass_reading_count_unsupported")
    run = specimen.run
    routes = [reading.route_id for reading in readings]
    if (
        any(reading.region_id != region.id for reading in readings)
        or any(
            reading.input_asset_id not in (None, specimen.asset.id)
            for reading in readings
        )
        or len({reading.id for reading in readings}) != len(readings)
        or routes != [route for route in run.profile.routes if route in routes]
    ):
        # The region's own readings, once each, in route order (HARNESS.md 3).
        raise OperationalBlock("first_pass_contract_invalid")
    route_id = run.profile.first_pass_route
    timeout = run.profile.execution.effect_timeout_for_step("first_pass:" + region.id)
    gateway = HuggingFaceModelGateway(timeout_seconds=timeout / 2)
    if route_id is None or route_id not in gateway.routes:
        raise OperationalBlock("pinned_model_route_unavailable")
    selected = gateway.route(route_id)
    if not selected.serves_with_images("transcription_first_pass"):
        # The crop goes only to a first-pass route with image input (HARNESS.md 5).
        raise OperationalBlock("pinned_model_route_unavailable")
    # The provider the run's pin names: the route's own, or its pinned fallback
    # after a rate limit (serving_route). Any other pin blocks.
    serving = serving_route(run, selected)
    if serving is None:
        raise OperationalBlock("pinned_model_route_unavailable")
    at_fallback = serving.provider != selected.provider
    selected = serving
    try:
        prompt = ResolvedPrompt.model_validate(
            run.dependencies["prompts"][PromptName.FIRST_PASS_UNITS.value]
        )
    except (KeyError, ValueError) as exc:
        raise OperationalBlock("pinned_prompt_unavailable") from exc
    image = crop_bytes(adapter.blobs, specimen, region)
    # The bounds the step's reservation assumed: each request's input, checked
    # before it is sent, and each answer's tokens, capped by the provider.
    prices = run.profile.execution.price_list or {}
    price = prices.get("models", {}).get(route_id) or {}
    # The HTTP client's own timeout is a timeout (experts.ClientTimeouts), as
    # the reader's is (transcription.build_literal_transcription_agent).
    from ..field_research.experts import ClientTimeouts

    model = PrivateProviderModel(
        ClientTimeouts(
            gateway.fallback_model_for(route_id) if at_fallback else gateway.model_for(route_id)
        )
    )
    if bound := price.get("max_input_tokens") or price.get("context_tokens"):
        model = InputBoundModel(model, bound, image_rule(prices, route_id))
    return SimpleNamespace(
        route_id=route_id,
        selected=selected,
        at_fallback=at_fallback,
        prompt=prompt,
        timeout=timeout,
        image=image,
        model=model,
        output_cap=price.get("max_output_tokens"),
    )


def _agent(prepared, name: str, output_type, request_options=None):
    """The call's agent. `request_options` replace the route's own request options of the same
    name for this call's requests (model_gateway, request_options)."""
    settings = {"max_tokens": prepared.output_cap} if prepared.output_cap else {}
    if request_options:
        settings["extra_body"] = {
            **dict(prepared.selected.request_options),
            **request_options,
        }
    # No instrumentation override: the lane's global setting applies (HARNESS.md 3).
    return Agent(
        prepared.model,
        name=name + prepared.route_id.replace("-", "_"),
        output_type=output_type,
        instructions=prepared.prompt.text,
        model_settings=settings or None,
    )


def _called(agent, prepared, request: str):
    """The agent's run on the request and the crop: its result (None when it stopped at its
    caps), usage, wall time, the provider responses and the last one."""
    from .reliability import run_agent_bounded

    started = time.monotonic()
    try:
        result = run_agent_bounded(
            agent,
            [request, BinaryContent(data=prepared.image, media_type="image/png")],
            timeout_seconds=prepared.timeout,
            usage_limits=UsageLimits(request_limit=2, total_tokens_limit=16000),
        )
        history, usage = result.all_messages(), result.usage
    except UsageLimitExceeded as stop:
        # No answer within its caps: no reading (G19); the call keeps its usage.
        result, history, usage = None, stop.run_messages, stop.run_usage
    latency_seconds = time.monotonic() - started
    # Every provider response, retries included; the image-bearing request is not.
    responses = [m for m in history if m.kind == "response"]
    raw = ModelMessagesTypeAdapter.dump_json(responses)
    return result, usage, latency_seconds, raw, responses[-1] if responses else None


def _call_record(adapter, specimen, region, prepared, agent, request, called) -> Observation:
    """The first pass's own call, as an observation with no text (HARNESS.md section 4)."""
    result, usage, latency_seconds, raw, last = called
    return Observation(
        latency_seconds=latency_seconds,
        latency_basis="validated_agent_call_wall_seconds",
        finish_state=getattr(last, "finish_reason", None),
        completion_state="validated_output" if result is not None else "usage_limit",
        # The settings every request carried: the route's own (its request
        # options, model_gateway) under the agent's.
        parameters={**(prepared.model.settings or {}), **(agent.model_settings or {})}
        or None,
        provider_model_id=getattr(last, "model_name", None),
        input_asset_id=specimen.asset.id,
        input_crop_ref=adapter.blobs.put(prepared.image),
        region_id=region.id,
        route_id=prepared.route_id,
        model_id=prepared.selected.model_id,
        provider=prepared.selected.provider,
        prompt_version=hashlib.sha256(prepared.prompt.text.encode()).hexdigest(),
        # The crop's digest, as for every observation; the request's apart.
        input_sha256=hashlib.sha256(prepared.image).hexdigest(),
        request_sha256=hashlib.sha256(request.encode()).hexdigest(),
        literal_text="",
        raw_ref=adapter.blobs.put(raw),
        raw_sha256=hashlib.sha256(raw).hexdigest(),
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
    )


def _agreed(texts, starts, ends) -> list[list[tuple[int, int]]]:
    """The agreed stretch between two differences, cut at the white space every reading has."""
    marks = [
        [i for i in range(start, end) if not text[i].isspace()]
        for text, start, end in zip(texts, starts, ends)
    ]
    shown = {"".join(text[i] for i in mark) for text, mark in zip(texts, marks)}
    if not any(marks):
        return []
    if len(shown) > 1:
        # The readings' texts here differ: one piece.
        return [
            [(mark[0], mark[-1] + 1) if mark else (start, start) for mark, start in zip(marks, starts)]
        ]
    cuts = [
        k for k in range(1, len(marks[0]))
        if all(mark[k] - mark[k - 1] > 1 for mark in marks)
    ]
    bounds = [0, *cuts, len(marks[0])]
    return [
        [(mark[low], mark[high - 1] + 1) for mark in marks]
        for low, high in zip(bounds, bounds[1:])
    ]


def _apart(texts, before, after) -> bool:
    """Whether a segment may end between two pieces: every reading that wrote text on both
    sides has white space between them, and no reading has a range across the gap."""
    for text, (low, end), (start, stop) in zip(texts, before, after):
        if splits_a_range(text, end, start) or (low < end and start < stop and end == start):
            return False
    return True


def _joined(text: str, spans) -> ReadingSpan:
    """One reading's span over consecutive pieces: from its first text to its last, or empty
    where its first piece is when it wrote nothing in any."""
    written = [(low, high) for low, high in spans if high > low]
    low, high = (written[0][0], written[-1][1]) if written else (spans[0][0], spans[0][0])
    return ReadingSpan(start=low, end=high, text=text[low:high])


def reading_segments(texts) -> list[tuple[ReadingSpan, ...]]:
    """The readings cut into consecutive segments, one span per reading each. The pieces are
    reading_differences_among's differences and, between them, _agreed's cuts at the white
    space the readings share; _apart joins two pieces when a reading with text on both sides
    has no white space between them or a range spans the gap. A reading with no text at a
    difference has an empty span there. Readings with no text give no segment."""
    texts = list(texts)
    differences = reading_differences_among(texts) if len(texts) > 1 else []
    pieces: list[list[tuple[int, int]]] = []
    cursor = [0] * len(texts)
    for difference in [*differences, None]:
        ends = [len(t) for t in texts] if difference is None else [s.start for s in difference]
        if any(end < start for start, end in zip(cursor, ends)):
            raise ValueError("The alignment's differences are out of reading order")
        pieces += _agreed(texts, cursor, ends)
        if difference is not None:
            pieces.append([(s.start, s.end) for s in difference])
            cursor = [s.end for s in difference]
    # Each group: each reading's pieces of one segment.
    groups: list[list[list[tuple[int, int]]]] = []
    for spans in pieces:
        if groups:
            before = [_joined(text, own) for text, own in zip(texts, groups[-1])]
            if not _apart(texts, [(span.start, span.end) for span in before], spans):
                for own, span in zip(groups[-1], spans):
                    own.append(span)
                continue
        groups.append([[span] for span in spans])
    return [
        tuple(_joined(text, own) for text, own in zip(texts, group)) for group in groups
    ]


# The line boundaries str.splitlines recognises: "\r\n" is one, as are "\r", "\n", the vertical
# tab, the form feed, the file, group and record separators, NEL, U+2028 and U+2029.
LINE_BREAK = re.compile("\r\n|[\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]")


def _line_number(text: str, offset: int) -> int:
    """The line, from 1, that the character at `offset` of `text` is on."""
    return 1 + len(LINE_BREAK.findall(text, 0, offset))


def _lines(readings, spans) -> tuple[int, int]:
    """The lines of a unit's first and last character (at `end - 1`), in the first reading
    with text there."""
    for reading, span in zip(readings, spans):
        if span.text:
            text = reading.literal_text
            return _line_number(text, span.start), _line_number(text, span.end - 1)
    return 1, 1


def _unit(region_id: str, number: int, readings, spans, **judged) -> ReadingUnit:
    return ReadingUnit(
        id=f"{region_id}:{number}",
        label=region_id,
        lines=_lines(readings, spans),
        readers={
            reading.id: UnitText(text=span.text, start=span.start, end=span.end)
            for reading, span in zip(readings, spans)
        },
        **judged,
    )


def alignment_units(region_id: str, readings) -> ReadingUnits | None:
    """A label's units from reading_segments alone, a unit per segment, its image uncertain.
    None when no reading holds text."""
    segments = reading_segments([r.literal_text for r in readings])
    if not segments:
        return None
    return ReadingUnits(
        label=region_id,
        units=[
            _unit(region_id, number, readings, spans, image=UNCERTAIN)
            for number, spans in enumerate(segments, 1)
        ],
    )


def person_decided(transcript) -> bool:
    """Whether a person decided the label's text: a person's transcription decision
    (Transcript.actor) left it resolved with text."""
    return bool(getattr(transcript, "actor", None) and transcript.resolved and transcript.text)


def source_units(run, region_id: str) -> ReadingUnits | None:
    """A label's units from its current text source, by alignment_units (each image
    uncertain): a person's transcript (person_decided), keyed PERSON, else the region's
    readings. None when that source holds no text."""
    transcript = next((t for t in run.transcripts if t.region_id == region_id), None)
    if transcript is not None and person_decided(transcript):
        return alignment_units(region_id, [SimpleNamespace(id=PERSON, literal_text=transcript.text)])
    return alignment_units(region_id, [o for o in run.observations if o.region_id == region_id])


_UNITS_TASK = (
    "Group segments 1 to {count} into reading units: each unit is one segment or several "
    "consecutive ones, and every segment belongs to exactly one unit, in order. Give each unit's "
    "first and last segment and what the image shows there; give means, role, fields and note "
    "only where they apply, and leave out a key that does not."
)


def build_units_request(readings, segments) -> tuple[str, dict[str, Observation]]:
    """The units path's user message: the readers by letter, then the numbered segments grouped
    by the line _lines gives each, a segment's text once when the readers' texts are equal,
    else each reader's."""
    letters = dict(zip(string.ascii_uppercase, readings))
    names = list(letters)
    readers = ", ".join(names[:-1]) + f" and {names[-1]}" if len(names) > 1 else names[0]
    lines = [
        f"Independent readers {readers} transcribed the attached label image. Their texts, "
        "unchanged, cut at spaces or line breaks they share, a range kept whole, in numbered "
        'segments line by line; where the readers differ, each reader\'s text ("" where it '
        "wrote nothing):"
    ]
    row, line = [], None
    for number, spans in enumerate(segments, 1):
        texts = [span.text for span in spans]
        shown = (
            json.dumps(texts[0], ensure_ascii=False)
            if len(set(texts)) == 1
            else "{"
            + ", ".join(f"{letter} {json.dumps(text, ensure_ascii=False)}" for letter, text in zip(names, texts))
            + "}"
        )
        first = _lines(readings, spans)[0]
        if row and first != line:
            lines.append(f"Line {line}: " + " ".join(row))
            row = []
        row.append(f"[{number}] {shown}")
        line = first
    if row:
        lines.append(f"Line {line}: " + " ".join(row))
    return "\n".join([*lines, "", _UNITS_TASK.format(count=len(segments))]), letters


class UnitAnswer(BaseModel):
    first: int
    # A unit of one segment may give its first alone.
    last: int | None = None
    image: str
    means: str = ""
    role: Literal["", "genus", "species", "author", "day", "month", "year"] = ""
    fields: list[str] = Field(default_factory=list)
    note: str = ""


class UnitsOutput(BaseModel):
    units: list[UnitAnswer] = Field(min_length=1)


def _last(unit: UnitAnswer) -> int:
    return unit.first if unit.last is None else unit.last


def units_output_problems(output: UnitsOutput, letters, segments, *, profile=None) -> list[str]:
    """Why a units answer cannot be used, phrased for the model's one output retry.

    A declared run passes its pinned CollectionProfile to limit fields. A part role its
    profile does not carry is no problem: units_from_output does not store it (carried_role).
    """
    found = []
    declared = profile is not None and profile.declares_fields
    keys = tuple(field.key for field in profile.fields) if declared else MANDATORY
    expected = 1
    for number, unit in enumerate(output.units, 1):
        if unit.first != expected or _last(unit) < unit.first:
            found.append(
                f"the units must cover segments 1 to {len(segments)}, each once and in order: "
                f"unit {number} should start at segment {expected} and end at or after it"
            )
            break
        expected = _last(unit) + 1
    else:
        if expected != len(segments) + 1:
            found.append(f"the units must end at segment {len(segments)}, the last")
    ids = {letter: index for index, letter in enumerate(letters)}
    for number, unit in enumerate(output.units, 1):
        if unit.image in ids:
            if not 1 <= unit.first <= _last(unit) <= len(segments) or not "".join(
                segments[n - 1][ids[unit.image]].text for n in range(unit.first, _last(unit) + 1)
            ):
                found.append(f"unit {number}: reader {unit.image} wrote nothing there")
        elif unit.image not in (UNCERTAIN, NOT_VISIBLE):
            found.append(
                f"unit {number}: image must be one of {sorted(ids)}, {UNCERTAIN!r} or {NOT_VISIBLE!r}"
            )
        if unknown := [key for key in unit.fields if key not in keys]:
            found.append(f"unit {number}: {', '.join(unknown)} is not a field key")
        if len(set(unit.fields)) != len(unit.fields):
            found.append(f"unit {number} names a field twice")
    return found


def _plain(text: str) -> str:
    """A text compared without case, white space or punctuation."""
    return "".join(character for character in text.casefold() if character.isalnum())


def _capitals_and_spacing(text: str) -> str:
    """A text without its capital letters and spacing: NFC, every space and line break
    removed, str.lower(). Unlike casefold, str.lower() leaves "\u00df", "\u017f" and "\u03c2" as
    they are, so two texts equal here differ in capital letters and spacing alone."""
    return "".join(unicodedata.normalize("NFC", text).split()).lower()


# What a unit's image says when it names no reader's text; never a text to substitute.
_MARKERS = frozenset({UNCERTAIN, NOT_VISIBLE})


def first_readers_spelling(named: str, spans) -> str:
    """The text a unit's image stores where the model names the text `named`.

    The first reader's text here, in reader order, replaces it when both hold: its
    agreement key equals the named text's (field_research/agreement.py: NFC, casefolded,
    white space removed, the key the settlement compares texts by), and the two are equal
    after NFC, removing white space and str.lower() (_capitals_and_spacing), that is, they
    differ in capital letters and spacing alone. The stored text's capitals and spaces are
    then the first reader's, not the named reader's. Texts that differ in a character stay
    apart although casefold folds them to one key: "Weissenburg" and "Wei\u00dfenburg"
    ("\u00df" casefolds to "ss"), "Preussen" and "Preu\u017f\u017fen". A text that is exactly
    UNCERTAIN or NOT_VISIBLE takes no part, as the named text or as the first reader's.
    In every other case the named text is returned as it is."""
    # Imported where used, as application/api.py and location_reassessment_authorization.py
    # import field_research.
    from ..field_research.agreement import agreement_key

    key, plain = agreement_key(named), _capitals_and_spacing(named)
    first = next(
        (
            span.text
            for span in spans
            if agreement_key(span.text) == key and _capitals_and_spacing(span.text) == plain
        ),
        named,
    )
    return named if named in _MARKERS or first in _MARKERS else first


def carried_role(answer: UnitAnswer, profile=None) -> str:
    """The part role a unit stores. An insect run's is the answer's. A declared profile's is
    the answer's only where it is a part role of a field the unit names, or of any of the
    profile's fields when the unit names none (reading_units.part_roles: the collecting dates'
    day, month and year); any other is left out. The answer tool offers every role to every
    run, a role is advice no value rests on, and no declared field has name parts: refusing
    the answer for one cost a second request with the image, and in the paid sample of
    2026-12-03 five of 24 first answers gave one (two of those calls then passed the call's
    token limit and lost the label's units)."""
    if not answer.role or profile is None or not profile.declares_fields:
        return answer.role
    roles = part_roles(profile)
    keys = answer.fields or [field.key for field in profile.fields]
    return answer.role if any(answer.role in roles.get(key, ()) for key in keys) else ""


def units_from_output(region_id: str, output: UnitsOutput, letters, segments, *, profile=None) -> ReadingUnits:
    """The label's units from an answer units_output_problems accepted. Where a unit's
    image names a reader, the unit's image is first_readers_spelling of that reader's text:
    the first reader's text where the two differ in capitals and spacing alone and neither
    is exactly UNCERTAIN or NOT_VISIBLE, else the named reader's. A declared run passes its
    pinned CollectionProfile: a unit stores only a part role the profile carries (carried_role)."""
    readings = list(letters.values())
    units = []
    for number, answer in enumerate(output.units, 1):
        group = segments[answer.first - 1 : _last(answer)]
        spans = [
            _joined(reading.literal_text, [(s[i].start, s[i].end) for s in group])
            for i, reading in enumerate(readings)
        ]
        image = answer.image
        if image in letters:
            image = first_readers_spelling(spans[list(letters).index(image)].text, spans)
        means = answer.means.strip()
        if _plain(means) in {_plain(span.text) for span in spans}:
            # A meaning equal to a reader's text here (_plain) is left empty.
            means = ""
        units.append(
            _unit(
                region_id, number, readings, spans,
                image=image, means=means, role=carried_role(answer, profile),
                fields=answer.fields, note=answer.note.strip(),
            )
        )
    return ReadingUnits(label=region_id, units=units)


# Request options first_pass_units_direct's agent sends over the route's own (_agent):
# reasoning_effort low, and temperature 0, which the field experts' model settings send too
# (field_research/experts.py, MODEL_SETTINGS; they send no reasoning effort, except for a profile
# that declares its own fields: experts.model_settings).
UNITS_REQUEST_OPTIONS = {"reasoning_effort": "low", "temperature": 0}


# _unpicked's decision selects no reading and gives each difference the verdict uncertain.
UNITS_RATIONALE = "The first pass cut the label into reading units; it names no reading."


def _unpicked(region_id: str, readings, rationale: str, call: Observation) -> FirstPassDecision:
    differences = reading_differences_among([r.literal_text for r in readings])
    return FirstPassDecision(
        region_id=region_id,
        selected_observation_id=None,
        rationale=rationale,
        notes={},
        differences=[
            FirstPassDifference(
                number=number,
                spans={reading.id: span for reading, span in zip(readings, group)},
                verdict="uncertain",
                material=is_material(group),
            )
            for number, group in enumerate(differences, 1)
        ],
        call=call,
    )


def first_pass_units_direct(adapter, specimen, region, readings):
    """The units path's call for one region, in the isolated model child: the label's units and
    the _unpicked decision."""
    from .reliability import AdapterFailure
    from .workflow import OperationalBlock

    prepared = _prepared(adapter, specimen, region, readings)
    segments = reading_segments([r.literal_text for r in readings])
    if not segments:
        # No segment: no reading holds text.
        raise OperationalBlock("first_pass_contract_invalid")
    request, letters = build_units_request(readings, segments)
    texts = {reading.id: reading.literal_text for reading in readings}
    agent = _agent(prepared, "first_pass_units_", UnitsOutput, UNITS_REQUEST_OPTIONS)

    profile = declared_profile_for_run(specimen.run)

    @agent.output_validator
    def complete(output: UnitsOutput) -> UnitsOutput:
        found = units_output_problems(output, letters, segments, profile=profile)
        if not found:
            try:
                found = unit_problems(
                    units_from_output(region.id, output, letters, segments, profile=profile), texts,
                    profile=profile,
                )
            except ValidationError as error:
                found = [str(item["msg"]) for item in error.errors()]
        if found:
            raise ModelRetry("; ".join(found))
        return output

    try:
        called = _called(agent, prepared, request)
    except AdapterFailure as failure:
        renamed = fallback_failure(failure) if prepared.at_fallback else None
        if renamed is None:
            raise
        raise renamed from failure
    result = called[0]
    call = _call_record(adapter, specimen, region, prepared, agent, request, called)
    if result is None:
        # No answer within its caps: alignment_units.
        return _unpicked(region.id, readings, CAP_RATIONALE, call), alignment_units(
            region.id, readings
        )
    units = units_from_output(region.id, result.output, letters, segments, profile=profile)
    return _unpicked(region.id, readings, UNITS_RATIONALE, call), units


def synthetic_units(blobs, region, readings):
    """Deterministic fixture of the units path: synthetic_decision and alignment_units."""
    return synthetic_decision(blobs, region, readings), alignment_units(region.id, readings)


def synthetic_decision(blobs, region, readings) -> FirstPassDecision:
    """Deterministic fixture: without visual evidence no reading is selected."""
    differences = reading_differences_among([r.literal_text for r in readings])
    summary = {"region_id": region.id, "selected_observation_id": None}
    detail = dict(summary, differences=len(differences), rationale=SYNTHETIC_RATIONALE)
    raw = b"SYNTHETIC FIXTURE\n" + json.dumps(detail).encode()
    return FirstPassDecision(
        **summary,
        rationale=SYNTHETIC_RATIONALE,
        notes={reading.id: "Synthetic fixture reading." for reading in readings},
        differences=[
            FirstPassDifference(
                number=number,
                spans={reading.id: span for reading, span in zip(readings, group)},
                verdict="uncertain",
                material=is_material(group),
            )
            for number, group in enumerate(differences, 1)
        ],
        call=Observation(
            region_id=region.id,
            route_id="synthetic-first-pass",
            model_id="synthetic-first-pass",
            provider="synthetic",
            prompt_version="fixture-v1",
            # The input the readers saw, as for their observations.
            input_sha256=readings[0].input_sha256,
            literal_text="",
            raw_ref=blobs.put(raw),
            raw_sha256=hashlib.sha256(raw).hexdigest(),
        ),
    )


# A run's pinned first-pass route moved to another provider of the same model
# (HARNESS.md section 3, Failures): `run.dependencies[ROUTE_REPINS]` keeps each move.
ROUTE_REPINS = "route_repins"
ROUTE_REPIN_RULES = "first-pass-same-model-provider-repin-v1"


# A first-pass route's second provider (model_gateway, fallback_provider), pinned
# beside the route when the run is first pinned: `run.dependencies[FALLBACK_PIN]`,
# None for a route that names none (production.pin_dependencies).
# The run's route pin moves between the two (turn_provider), each move kept in
# `run.dependencies[ROUTE_REPINS]` (HARNESS.md section 3, Failures).
FALLBACK_PIN = "first_pass_fallback"
FALLBACK_RULES = "first-pass-rate-limit-fallback-v1"
# The code of a failed attempt at the fallback whose HTTP status would block the
# run at the route's own provider, or is 402: this prefix and the status.
FALLBACK_FAILURE = "first_pass_fallback_http_"


def fallback_failure(failure):
    """A failure of an attempt sent to the fallback, under the code that names
    it there (``first_pass_fallback_http_<status>``); None for a failure that
    keeps its own code.

    - A request the provider refuses as invalid (an option it does not take, a
      model it no longer serves), an HTTP 401 and an HTTP 403 block a run at
      the route's own provider and name their cause. At the fallback each is a
      failed attempt, retried as a provider error is, after which the pin
      returns to the route's provider (turn_provider): a run with a fallback
      is never blocked where one without it would have asked again.
    - An HTTP 402 is retried as before. It gets its own code because it is how
      a token that may not use the fallback has shown (2026-10-18, HARNESS.md
      section 5): the worker's log line then says so.

    A rate limit, a server error and a failure with no HTTP status keep their
    codes. Only the code and the status change; what the failure says about
    cost (refused, usage, an unknown outcome) is kept. The HTTP status is read
    here, in the model child, because it does not cross to the worker.
    """
    from .reliability import REJECTED_HTTP_STATUSES, AdapterFailure

    status = getattr(failure.__cause__, "status_code", None)
    if type(status) is not int or status not in {401, 402, 403, *REJECTED_HTTP_STATUSES}:
        return None
    return AdapterFailure(
        f"{FALLBACK_FAILURE}{status}",
        LookupStatus.PROVIDER,
        retry_after_seconds=failure.retry_after_seconds,
        outcome_unknown=failure.outcome_unknown,
        refused=failure.refused,
        usage=failure.usage,
    )


def waiting_blocker(code: str) -> str:
    """The blocker a run shows while a failed attempt waits for its retry.

    The app tells a wait from a failure by a fixed set of retry causes
    (processing_wait.dart), and it is released apart from the API. The
    fallback's own failure codes are provider errors to it; the code itself
    stays on the worker's log line and on a given-up finding.
    """
    return "model_provider_error" if code.startswith(FALLBACK_FAILURE) else code


def fallback_pin(route) -> dict | None:
    """What a run pins for a first-pass route's fallback; None when it names none."""
    fallback = route.fallback
    if fallback is None:
        return None
    return {
        "route_id": route.route_id,
        "model_id": fallback.model_id,
        "provider": fallback.provider,
    }


def _registered(run, route=None):
    """The run's first-pass route as registered (or `route`, the caller's copy
    of it), when it serves the first pass with images; else None."""
    from ..model_gateway import HUGGINGFACE_ROUTES

    route_id = run.profile.first_pass_route
    current = HUGGINGFACE_ROUTES.get(route_id) if route is None else route
    if (
        route_id is None
        or current is None
        or current.route_id != route_id
        or not current.serves_with_images("transcription_first_pass")
    ):
        return None
    return current


def pinned_fallback(run, route=None):
    """The run's first-pass route at its fallback provider, when the run pinned
    exactly the fallback the route names today; else None.

    A run pinned before the route had a fallback, a route that has dropped or
    changed it, or a malformed pin has none: its first pass stays with the
    route's own provider.
    """
    current = _registered(run, route)
    if current is None:
        return None
    pin = fallback_pin(current)
    if pin is None or run.dependencies.get(FALLBACK_PIN) != pin:
        return None
    return current.fallback


def serving_route(run, route=None):
    """The first-pass route at the provider the run's pin names: the registered
    route, or its pinned fallback (pinned_fallback); None for any other pin."""
    current = _registered(run, route)
    pins = run.dependencies.get("routes")
    if current is None or not isinstance(pins, dict):
        return None
    pinned = pins.get(current.route_id)
    for candidate in (current, pinned_fallback(run, current)):
        if candidate is not None and pinned == {
            "model_id": candidate.model_id,
            "provider": candidate.provider,
        }:
            return candidate
    return None


def sent_to_provider(run) -> str | None:
    """The provider the run's next first-pass attempt is sent to, for a run that
    pinned a fallback; None for any other run, whose route has one provider."""
    if not run.dependencies.get(FALLBACK_PIN):
        return None
    serving = serving_route(run)
    return None if serving is None else serving.provider


def stored_pin_provider(run) -> str | None:
    """The provider the run's first-pass pin names as stored, for a run that
    pinned a fallback; None for any other run.

    Where an attempt already sent went, whatever the registry says today: read
    before a stale pin is moved (repin_first_pass_route), for an attempt whose
    worker stopped before saving it (Workflow._settle_lost_reading).
    """
    if not run.dependencies.get(FALLBACK_PIN):
        return None
    pins = run.dependencies.get("routes")
    pinned = pins.get(run.profile.first_pass_route) if isinstance(pins, dict) else None
    provider = pinned.get("provider") if isinstance(pinned, dict) else None
    return provider if isinstance(provider, str) and provider else None


def turn_provider(run, at, *, rate_limited: bool) -> str | None:
    """After a failed attempt of an ordinary first pass, move the run's pin
    between the route's provider and its pinned fallback; "fallback" or
    "primary" for the side it moved to, None when it stays.

    - At the route's provider, only a rate limit moves it: the next attempt
      goes to the fallback. A timeout or a provider error stays, as before.
    - At the fallback, any failed attempt moves it back: the fallback serves
      the run only while it answers.

    The move is the pin itself, so it holds for the run's later labels too, and
    the provider circuit, keyed by the pin's provider, is the new provider's
    own. No attempt is added: the step's next attempt, within `max_attempts`,
    is the one that goes there. The price list is keyed by route, so the
    reservation and the run's cap are unchanged. Each move is recorded in
    ``ROUTE_REPINS``. A run without a pinned fallback never moves.
    """
    current = _registered(run)
    fallback, serving = pinned_fallback(run, current), serving_route(run, current)
    if fallback is None or serving is None:
        return None
    if serving.provider == fallback.provider:
        target, side = current, "primary"
    elif rate_limited:
        target, side = fallback, "fallback"
    else:
        return None
    run.dependencies["routes"][current.route_id] = {
        "model_id": target.model_id,
        "provider": target.provider,
    }
    run.dependencies.setdefault(ROUTE_REPINS, []).append(
        {
            "route_id": current.route_id,
            "model_id": current.model_id,
            "from_provider": serving.provider,
            "to_provider": target.provider,
            "at": at.isoformat(),
            "rule": FALLBACK_RULES,
        }
    )
    return side


def repinnable_first_pass_route(run):
    """The current registered first-pass route when the run's pin names the same
    model at another provider; else None.

    Only the provider may differ: a pin of another model, a malformed pin, a
    route that is no longer registered or no longer serves the first pass with
    images is never moved, so its step still blocks as
    ``pinned_model_route_unavailable``. The price list is keyed by route, so the
    step's reservation and the run's cap are unchanged. A pin at the run's
    pinned fallback (pinned_fallback) is not a stale pin and is not moved here.
    """
    from ..model_gateway import HUGGINGFACE_ROUTES

    route_id = run.profile.first_pass_route
    pins = run.dependencies.get("routes")
    if route_id is None or not isinstance(pins, dict):
        return None
    pinned, current = pins.get(route_id), HUGGINGFACE_ROUTES.get(route_id)
    if (
        current is None
        or not current.serves_with_images("transcription_first_pass")
        or not isinstance(pinned, dict)
        or set(pinned) != {"model_id", "provider"}
        or pinned["model_id"] != current.model_id
        or pinned["provider"] == current.provider
    ):
        return None
    fallback = pinned_fallback(run, current)
    if fallback is not None and pinned["provider"] == fallback.provider:
        return None
    return current


def repin_first_pass_route(run, at) -> bool:
    """Move the run's first-pass pin to the registered provider of the same model,
    recording the move (old and new provider, when) in ``ROUTE_REPINS``."""
    current = repinnable_first_pass_route(run)
    if current is None:
        return False
    pins = run.dependencies["routes"]
    previous = pins[current.route_id]["provider"]
    pins[current.route_id] = {"model_id": current.model_id, "provider": current.provider}
    run.dependencies.setdefault(ROUTE_REPINS, []).append(
        {
            "route_id": current.route_id,
            "model_id": current.model_id,
            "from_provider": previous,
            "to_provider": current.provider,
            "at": at.isoformat(),
            "rule": ROUTE_REPIN_RULES,
        }
    )
    return True


def give_up(run, region_id: str, code: str) -> None:
    """Record that the run gave up on a label's first pass, and the code its last
    attempt failed with: one warning finding per label. A finding never routes
    the record by itself; the label's transcript stays unresolved, which does."""
    run.findings = [
        f for f in run.findings if not (f.rule_id == GIVEN_UP and _region(f) == region_id)
    ] + [
        RunFinding(
            rule_id=GIVEN_UP,
            rule_version=GIVEN_UP_RULES,
            severity="warning",
            reason_code=f"{GIVEN_UP}:{region_id}:{code}",
        )
    ]


def given_up_regions(run) -> frozenset[str]:
    """The labels whose first pass the run gave up on (``give_up``) and holds no
    decision for."""
    decided = {d.region_id for d in run.first_pass_decisions}
    return frozenset(
        _region(f) for f in run.findings if f.rule_id == GIVEN_UP
    ) - decided


def _region(finding) -> str:
    return finding.reason_code.split(":")[1]


def adjudication_record(readings, texts, resolved, decision):
    """The region's transcript text, whether it is resolved, and its first-pass
    fields: identical readings keep the existing rule, and record the call of a
    decision they have; differing readings take the decision's selected reading
    verbatim (a first pass's names none, _unpicked), or no text."""
    if len(readings) > 1 and len(texts) == 1:
        selected, notes = readings[0].id if resolved else None, {}
        record = {"decision_kind": "identical_readings"}
        if decision is not None:
            record["first_pass_call"] = decision.call
    elif len(texts) > 1 and decision is not None:
        selected, notes = decision.selected_observation_id, decision.notes
        record = {
            "decision_kind": "first_pass",
            "first_pass_call": decision.call,
            "differences": decision.differences,
            "reason": decision.rationale,
        }
    else:
        return None, False, {}
    record["selected_observation_id"] = selected
    record["handoffs"] = [
        ReaderHandoff(
            observation_id=reading.id,
            role="decided_transcript" if reading.id == selected else "raw_reading",
            handed_text=reading.literal_text,
            note=notes.get(reading.id),
        )
        for reading in readings
    ]
    text = next((r.literal_text for r in readings if r.id == selected), None)
    return text, text is not None, record
