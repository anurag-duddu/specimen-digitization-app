"""One expert per field (FIELD_RESEARCH.md steps 3 to 5), driven by scripted models.

Each test scripts the model with a pydantic_ai FunctionModel and answers lookups
from a fake SourceTools, so nothing leaves the process and nothing is paid for.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from contextlib import contextmanager
from types import SimpleNamespace

import httpx
import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic_ai import ModelRetry
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.instrumented import InstrumentationSettings
from pydantic_ai.usage import RequestUsage

from specimen_digitization.application.domain import Evidence, FieldValue, LookupStatus, ValueState
from specimen_digitization.field_research import agreement, experts
from specimen_digitization.field_research.checks import collapse
from specimen_digitization.field_research.budget import CostMeter
from specimen_digitization.field_research.contracts import (
    FIELD_TOOLS,
    Candidate,
    FieldAnswer,
    FieldTask,
    PlaceRef,
    Reading,
    SourceAnswer,
    SourceCandidate,
)
from specimen_digitization.field_research.experts import EXHAUSTED, INPUT_PREFIX, make_resolver
from test_first_pass_advice import with_units

# The readings below carry their label's units as the workflow gives them (with_units: the
# alignment's, the image naming the text where every reader of the label wrote the same).

PILOT_DATES = {
    "version": "date-rules-v1", "two_digit_year_century": 1900, "roman_numeral_months": True,
}
READINGS = with_units((
    Reading("1A", "region-1", "obs-1a", "decided_transcript",
            "Epipsocus sp. 1\nP.I. Mindanao, Davao\n4-5-48 coll. F. G. Werner"),
    Reading("1B", "region-1", "obs-1b", "raw_reading",
            "Epipsocus sp. 1\nP.I. Mindanao Davao\n4-5-48 coll. F.G. Werner"),
    Reading("2A", "region-2", "obs-2a", "raw_reading", "alt. 1500 ft\nca. 1200 m"),
))
CONTEXT = {
    "country": FieldValue(state=ValueState.SUPPORTED, literal="P.I."),
    "city": FieldValue(state=ValueState.AMBIGUOUS,
                       verbatim_by_observation={"obs-1a": "Davao", "obs-1b": "Davao"}),
    "habitat": FieldValue(),
}
# As sources.py stores a success: the locator is the candidate GBIF decided.
GBIF_EVIDENCE = Evidence(id="ev-gbif-1", kind="authority", source="gbif", locator="gbif:1234",
                         excerpt="Epipsocus Hagen, 1866")
GBIF_SUCCESS = SourceAnswer(
    source_id="gbif",
    query="Epipsocus",
    status=LookupStatus.SUCCESS,
    candidates=(SourceCandidate("Epipsocus Hagen, 1866", "gbif:1234", "GENUS", "Psocodea"),),
    evidence=GBIF_EVIDENCE,
    note="GBIF: exact accepted match at genus rank",
    taxonomy_lookup={"lookup": "gbif-1"},
)


# The organiser's candidates for READINGS: a resolved literal is one of them (B2).
OFFERED = {
    "taxon": [("1A", "Epipsocus sp. 1"), ("1B", "Epipsocus sp. 1")],
    "country": [("1A", "P.I."), ("1B", "P.I.")],
    "city": [("1A", "Davao"), ("1B", "Davao")],
    "precise_location": [("1A", "Mindanao, Davao")],
    "date_visited_from": [("1A", "4-5-48"), ("1B", "4-5-48")],
    "elevation_from_ft": [("2A", "1500")],
    "collectors": [("1A", "F. G. Werner"), ("1B", "F.G. Werner")],
}


def offered(*pairs) -> list[Candidate]:
    """Organiser candidates ((reading, literal)), each quoting its literal."""
    return [Candidate(name, literal, literal, f"ev-{name}-{literal}") for name, literal in pairs]


def task(key: str, *, current: FieldValue | None = None, candidates=None) -> FieldTask:
    """The field's task with `candidates`, by default the organiser's for READINGS."""
    found = offered(*OFFERED.get(key, ())) if candidates is None else candidates
    return FieldTask(key=key, mandatory=True, current=current or FieldValue(),
                     candidates=tuple(found), tools=FIELD_TOOLS[key])


def meter(cap: int = 1_000_000) -> CostMeter:
    return CostMeter(cap, input_micros_per_million=200_000, output_micros_per_million=600_000)


class FakeTools:
    """A record's approved sources, answering from a table."""

    def __init__(self, answers=None, sources=("gbif", "geolocate", "tgn", "wikidata", "nga")):
        self.answers = dict(answers or {})
        self.sources = tuple(sources)
        self.calls: list[tuple[str, str, str]] = []

    async def lookup(self, source_id: str, query: str, *, field_key: str) -> SourceAnswer:
        self.calls.append((source_id, query, field_key))
        answer = self.answers[(source_id, query)]
        if isinstance(answer, BaseException):
            raise answer
        return answer


Step = Callable[[list[ModelMessage], AgentInfo], ModelResponse]


class Script:
    """A model that plays its steps in order and records what each request saw."""

    def __init__(self, *steps: Step | dict) -> None:
        self.steps = list(steps)
        self.seen: list[tuple[list[ModelMessage], AgentInfo]] = []

    def __call__(self, messages, info):
        self.seen.append((list(messages), info))
        step = self.steps.pop(0)
        return step(messages, info) if callable(step) else final(**step)(messages, info)

    def model(self):
        return FunctionModel(self)


def final(**answer) -> Step:
    answer.setdefault("explanation", "Scripted answer.")
    return lambda messages, info: ModelResponse(
        parts=[ToolCallPart(info.output_tools[0].name, answer)])


def call(tool: str, **args) -> Step:
    return lambda messages, info: ModelResponse(parts=[ToolCallPart(tool, args)])


def retries(messages: list[ModelMessage]) -> list[str]:
    return [part.model_response() for m in messages if isinstance(m, ModelRequest)
            for part in m.parts if isinstance(part, RetryPromptPart)]


def tool_returns(messages: list[ModelMessage]) -> list[object]:
    return [part.content for m in messages if isinstance(m, ModelRequest)
            for part in m.parts if isinstance(part, ToolReturnPart)]


def resolve(script: Script, field: FieldTask, tools=None, *, cost: CostMeter | None = None, **kw):
    resolver = make_resolver(model_factory=script.model, meter=cost or meter(),
                             date_rules=PILOT_DATES, **kw)
    return asyncio.run(resolver(field, READINGS, CONTEXT, tools=tools or FakeTools()))


GBIF_ANSWER = dict(
    outcome="resolved", literal="Epipsocus sp. 1", reading_names=["1A", "1b"],
    value="Epipsocus Hagen, 1866", authority_id="gbif:1234", source_evidence_ids=["ev-gbif-1"],
    explanation="GBIF matches the genus Epipsocus exactly; sp. 1 is genus-level (G25).",
)


def test_a_taxon_resolves_on_a_cited_gbif_success():
    tools = FakeTools({("gbif", "Epipsocus"): GBIF_SUCCESS})
    script = Script(call("lookup", source="gbif", query="Epipsocus"), GBIF_ANSWER)
    cost = meter()

    outcome = resolve(script, task("taxon"), tools, cost=cost)

    assert outcome.failure is None
    assert outcome.answer.outcome == "resolved"
    assert outcome.answer.reading_names == ["1A", "1B"]  # named as the readings name themselves
    assert outcome.answer.value == "Epipsocus Hagen, 1866"
    assert outcome.evidence == [GBIF_EVIDENCE]
    assert outcome.lookups == [{"lookup": "gbif-1"}]
    assert tools.calls == [("gbif", "Epipsocus", "taxon")]
    assert outcome.model_calls == 2 and outcome.cost_micros == cost.spent_micros > 0
    # The model saw the source's answer compactly, with the id to cite.
    shown = tool_returns(script.seen[1][0])[0]
    assert shown["evidence_id"] == "ev-gbif-1" and shown["status"] == "success"
    assert shown["candidates"] == [{"name": "Epipsocus Hagen, 1866", "authority_id": "gbif:1234",
                                    "kind": "GENUS", "detail": "Psocodea"}]


def test_the_expert_gets_its_brief_its_tools_and_every_reading_as_evidence():
    script = Script(dict(outcome="sources_cannot_resolve", explanation="No lookup made."))

    resolve(script, task("taxon", current=FieldValue(
        state=ValueState.AMBIGUOUS, verbatim_by_observation={"obs-1a": "Epipsocus sp. 1"}),
        candidates=[Candidate("1A", "Epipsocus sp. 1", "Epipsocus sp. 1", "ev-1")]))

    messages, info = script.seen[0]
    assert "You are the expert for ONE field" in info.instructions
    assert "Field: Taxon (taxon)" in info.instructions
    assert "Field: Country (country)" not in info.instructions
    assert [tool.name for tool in info.function_tools] == ["lookup"]
    lookup = info.function_tools[0]
    assert "gbif: the whole scientific name" in lookup.description and "geolocate" not in lookup.description
    assert lookup.parameters_json_schema["properties"]["source"]["enum"] == ["gbif"]
    assert info.model_settings["max_tokens"] == 2048 and info.model_settings["temperature"] == 0
    [request] = messages
    [prompt] = [p.content for p in request.parts if isinstance(p, UserPromptPart)]
    assert prompt.startswith(INPUT_PREFIX)
    document = json.loads(prompt.removeprefix(INPUT_PREFIX))
    assert document["field"] == {"key": "taxon", "label": "Taxon"}
    assert [r["name"] for r in document["readings"]] == ["1A", "1B", "2A"]
    assert document["readings"][0]["text"] == READINGS[0].text
    assert document["organiser_value"]["verbatim_by_observation"] == {"1A": "Epipsocus sp. 1"}
    assert document["organiser_candidates"] == [
        {"reading": "1A", "quote": "Epipsocus sp. 1", "literal": "Epipsocus sp. 1"}]
    assert document["other_fields"] == {"country": "P.I.", "city": ["Davao"]}


@pytest.mark.parametrize(
    ("key", "tools"),
    [("date_visited_from", ["parse_date"]), ("elevation_from_ft", ["parse_elevation"]),
     ("fmnh_ins_number", ["check_catalog_number"]), ("collectors", [])],
)
def test_each_field_gets_only_its_own_tools(key, tools):
    script = Script(dict(outcome="label_lacks_value"))

    resolve(script, task(key))

    assert [tool.name for tool in script.seen[0][1].function_tools] == tools


def test_every_call_starts_with_fresh_context():
    script = Script(dict(outcome="label_lacks_value"), dict(outcome="label_lacks_value"))
    resolver = make_resolver(model_factory=script.model, meter=meter())

    async def twice():
        await resolver(task("habitat"), READINGS, CONTEXT, tools=FakeTools())
        await resolver(task("habitat"), READINGS, CONTEXT, tools=FakeTools())

    asyncio.run(twice())

    assert [len(messages) for messages, _ in script.seen] == [1, 1]


def test_a_literal_not_in_the_reading_is_sent_back_then_accepted_when_corrected():
    script = Script(
        dict(outcome="resolved", literal="F.G. Werner", reading_names=["1A"]),
        dict(outcome="resolved", literal="F. G. Werner", reading_names=["1A"]),
    )

    outcome = resolve(script, task("collectors"))

    assert outcome.failure is None
    assert (outcome.answer.literal, outcome.answer.reading_names) == ("F. G. Werner", ["1A"])
    [message] = retries(script.seen[1][0])
    assert "does not contain the literal 'F.G. Werner' exactly" in message
    assert outcome.model_calls == 2


def test_a_value_from_no_received_candidate_is_refused():
    tools = FakeTools({("gbif", "Epipsocus"): GBIF_SUCCESS})
    invented = {**GBIF_ANSWER, "value": "Epipsocus Banks, 1920", "authority_id": None}
    script = Script(call("lookup", source="gbif", query="Epipsocus"), invented, GBIF_ANSWER)

    outcome = resolve(script, task("taxon"), tools)

    assert outcome.answer.value == "Epipsocus Hagen, 1866"
    [message] = retries(script.seen[2][0])
    assert "'Epipsocus Banks, 1920' differs from the literal" in message


def test_an_expert_that_keeps_inventing_a_value_goes_to_review():
    tools = FakeTools({("gbif", "Epipsocus"): GBIF_SUCCESS})
    invented = {**GBIF_ANSWER, "value": "Epipsocus Banks, 1920", "authority_id": None}
    script = Script(call("lookup", source="gbif", query="Epipsocus"), invented, invented, invented)

    outcome = resolve(script, task("taxon"), tools)

    # Not an outage, so never a retry: a person reads the field.
    assert outcome.failure is None
    assert outcome.answer == FieldAnswer(outcome="sources_cannot_resolve", explanation=experts.UNCHECKED)
    assert experts.UNCHECKED == "None of the expert's answers passed the checks against the readings and the sources' answers."
    assert outcome.evidence == [GBIF_EVIDENCE]  # what it gathered is still reported
    assert outcome.model_calls == 4
    # The resolver's answer, not the expert's (owner decision B never clears on it).
    assert outcome.fallback


GBIF_TWO = SourceAnswer(
    source_id="gbif", query="Epipsocus", status=LookupStatus.SUCCESS,
    candidates=(SourceCandidate("Epipsocus Hagen, 1866", "gbif:1234", "GENUS"),
                SourceCandidate("Episcopus Other, 1900", "gbif:2", "GENUS", "alternative, fuzzy match")),
    evidence=GBIF_EVIDENCE, note="success",
)
GBIF_UNRELATED = SourceAnswer(
    source_id="gbif", query="Bombus impatiens", status=LookupStatus.SUCCESS,
    candidates=(SourceCandidate("Bombus impatiens Cresson, 1863", "gbif:999", "SPECIES"),),
    evidence=Evidence(id="ev-gbif-9", kind="authority", source="gbif", locator="gbif:999",
                      excerpt="Bombus impatiens Cresson, 1863"),
    note="success",
)


@pytest.mark.parametrize(("received", "given", "says"), [
    # GBIF was asked about a name no reading writes (the reviewer's first probe).
    (GBIF_UNRELATED, dict(literal="Epipsocus sp. 1", value="Bombus impatiens Cresson, 1863",
                          authority_id="gbif:999", source_evidence_ids=["ev-gbif-9"]),
     "query must be that whole scientific name"),
    # The alternative GBIF listed, not the candidate it decided (the second probe).
    (GBIF_TWO, dict(literal="Epipsocus sp. 1", value="Episcopus Other, 1900", authority_id="gbif:2",
                    source_evidence_ids=["ev-gbif-1"]), "the candidate GBIF decided"),
    # The decided candidate's id with another candidate's name.
    (GBIF_TWO, dict(literal="Epipsocus sp. 1", value="Episcopus Other, 1900", authority_id="gbif:1234",
                    source_evidence_ids=["ev-gbif-1"]), "differs from the literal"),
    # G25: a genus-level identification is settled on its genus alone.
    (GBIF_SUCCESS, dict(literal="Epipsocus sp. 1", value="Epipsocus Hagen, 1866",
                        authority_id="gbif:1234", source_evidence_ids=["ev-gbif-1"]), None),
])
def test_a_taxon_resolves_only_on_the_candidate_gbif_decided_for_its_literal(received, given, says):
    made = expert("taxon", [received])
    given_answer = answer(outcome="resolved", reading_names=["1A"], **given)

    if says is None:
        assert made.validate(given_answer).value == given["value"]
        return
    with pytest.raises(ModelRetry, match=says):
        made.validate(given_answer)


@pytest.mark.parametrize(("literal", "query", "says"), [
    # GBIF's answer for part of the name the label writes (the review's B2).
    ("Danaus plexippus megalippe", "Danaus plexippus", "whole scientific name"),
    ("Bombus impatiens on Solidago canadensis", "Solidago canadensis", "whole scientific name"),
    ("Danaus plexippus megalippe", "Danaus plexippus megalippe", None),
    ("Epipsocus sp.", "Epipsocus", None),  # G25: a genus-level identification, at genus rank
])
def test_a_taxon_resolves_only_on_gbifs_answer_for_the_whole_name_its_literal_writes(literal, query, says):
    readings = with_units((Reading("1A", "region-1", "obs-1a", "decided_transcript", literal + "\nleg. F. G. Werner"),))
    found = SourceAnswer("gbif", query, LookupStatus.SUCCESS, (SourceCandidate("Decided name", "gbif:7"),),
                         Evidence(id="ev-gbif-7", kind="authority", source="gbif", locator="gbif:7",
                                  excerpt="Decided name"), note="success")
    made = experts._Expert(task("taxon", candidates=offered(("1A", literal))), readings, FakeTools(), PILOT_DATES)
    made.calls.append(experts._Call("gbif", query, LookupStatus.SUCCESS, found))
    given = answer(outcome="resolved", literal=literal, reading_names=["1A"], value="Decided name",
                   authority_id="gbif:7", source_evidence_ids=["ev-gbif-7"])

    if says is None:
        assert made.validate(given).value == "Decided name"
        return
    with pytest.raises(ModelRetry, match=says):
        made.validate(given)


# A resolved literal is a whole organiser candidate (the second review's B2).

DANAUS = SourceAnswer("gbif", "Danaus plexippus", LookupStatus.SUCCESS,
                      (SourceCandidate("Danaus plexippus (Linnaeus, 1758)", "5133088", "SPECIES"),),
                      Evidence(id="ev-species", kind="authority", source="gbif", locator="5133088",
                               excerpt="Danaus plexippus (Linnaeus, 1758) | 5133088 | SPECIES | "), note="exact")
GENUS = SourceAnswer("gbif", "Danaus", LookupStatus.SUCCESS,
                     (SourceCandidate("Danaus Kluk, 1780", "5133074", "GENUS"),),
                     Evidence(id="ev-genus", kind="authority", source="gbif", locator="5133074",
                              excerpt="Danaus Kluk, 1780 | 5133074 | GENUS | "), note="exact")
SAN_PEDRO = SourceAnswer("geolocate", "San Pedro, Guatemala", LookupStatus.SUCCESS,
                         (SourceCandidate("San Pedro", "geolocate:1"),),
                         Evidence(id="ev-town", kind="authority", source="geolocate", locator="geolocate:1",
                                  excerpt="San Pedro"), note="match")


@pytest.mark.parametrize(("key", "written", "piece", "received", "rest"), [
    # Both readers write the trinomial; the answer is the binomial GBIF was asked.
    ("taxon", "Danaus plexippus megalippe", "Danaus plexippus", DANAUS,
     dict(value="Danaus plexippus (Linnaeus, 1758)", authority_id="5133088", source_evidence_ids=["ev-species"])),
    # A species label answered at its genus.
    ("taxon", "Danaus plexippus", "Danaus", GENUS,
     dict(value="Danaus Kluk, 1780", authority_id="5133074", source_evidence_ids=["ev-genus"])),
    # The day dropped from a date, which then parses at month precision.
    ("date_visited_from", "3 Sept. '46", "Sept. '46", None, dict(value="1946-09")),
    # A town cut out of its whole name, which GEOLocate then finds.
    ("city", "San Pedro Sacatepequez", "San Pedro", SAN_PEDRO,
     dict(authority_id="geolocate:1", source_evidence_ids=["ev-town"])),
])
def test_a_resolved_literal_is_a_whole_candidate_never_a_piece_of_a_reading(key, written, piece, received, rest):
    readings = with_units(tuple(Reading(name, "region-1", f"obs-{name}", "raw_reading", f"{written}\nleg. F. G. Werner")
                     for name in ("1A", "1B")))
    made = experts._Expert(task(key, candidates=offered(("1A", written), ("1B", written))), readings,
                           FakeTools(), PILOT_DATES)
    if received is not None:
        made.calls.append(experts._Call(received.source_id, received.query, received.status, received))
    if key == "date_visited_from":
        assert asyncio.run(made.parse_date(piece))["status"] == "success"
    given = answer(outcome="resolved", literal=piece, reading_names=["1A", "1B"], **rest)

    with pytest.raises(ModelRetry, match="whole and exactly as the candidate gives it") as refused:
        made.validate(given)
    assert f"1A: {written!r}" in str(refused.value) and "Never shorten" in str(refused.value)
    assert agreement.literal_refusal(made.task, readings, literal=written, named=readings) is None


def test_an_expert_that_shortens_the_name_after_the_whole_name_retry_goes_to_review():
    """The review's B2 at the real expert: GBIF was asked part of the name the
    label writes; the retry asks for the whole name, and an answer that
    shortens the literal to that part instead is sent back too."""
    tri = "Danaus plexippus megalippe"
    readings = with_units((Reading("1A", "r1", "o1a", "decided_transcript", tri + "\nleg. F. G. Werner"),
                Reading("1B", "r1", "o1b", "raw_reading", tri + "\nleg. F. G. Werner")))
    field = task("taxon", current=FieldValue(state=ValueState.SUPPORTED, literal=tri),
                 candidates=offered(("1A", tri), ("1B", tri)))
    first = dict(outcome="resolved", literal=tri, reading_names=["1A"], value="Danaus plexippus (Linnaeus, 1758)",
                 authority_id="5133088", source_evidence_ids=["ev-species"], explanation="GBIF")
    shortened = dict(first, literal="Danaus plexippus")
    script = Script(call("lookup", source="gbif", query="Danaus plexippus"), first, shortened, shortened)
    resolver = make_resolver(model_factory=script.model, meter=meter(), date_rules=PILOT_DATES)

    outcome = asyncio.run(resolver(field, readings, {}, tools=FakeTools({("gbif", "Danaus plexippus"): DANAUS})))

    assert outcome.failure is None
    assert outcome.answer == FieldAnswer(outcome="sources_cannot_resolve", explanation=experts.UNCHECKED)
    whole, piece = retries(script.seen[-1][0])
    assert f"the whole name {tri!r} writes" in whole and "Keep the literal whole" in whole
    assert "whole and exactly as the candidate gives it" in piece


def test_a_taxon_candidate_whose_quote_writes_a_longer_name_is_sent_back():
    """The third review's N3 at the expert: both readers' candidate is the
    binomial, quoting the trinomial line, and GBIF was asked the binomial."""
    tri = "Danaus plexippus megalippe"
    readings = with_units(tuple(Reading(name, "r1", f"o{name}", "raw_reading", tri + "\nleg. F. G. Werner")
                     for name in ("1A", "1B")))
    cut = task("taxon", candidates=[Candidate(name, tri, "Danaus plexippus", f"ev-{name}") for name in ("1A", "1B")])
    made = experts._Expert(cut, readings, FakeTools(), PILOT_DATES)
    made.calls.append(experts._Call("gbif", DANAUS.query, DANAUS.status, DANAUS))
    given = answer(outcome="resolved", literal="Danaus plexippus", reading_names=["1A", "1B"],
                   value="Danaus plexippus (Linnaeus, 1758)", authority_id="5133088",
                   source_evidence_ids=["ev-species"])

    with pytest.raises(ModelRetry, match="writes the longer name 'Danaus plexippus megalippe'"):
        made.validate(given)
    refused = agreement.literal_refusal(cut, readings, literal="Danaus plexippus", named=readings)
    assert refused.reason == agreement.PART_OF_NAME
    # A keyed line's candidate quotes its key and the same name: it settles.
    keyed = task("taxon", candidates=[Candidate(name, "taxon: Danaus plexippus", "Danaus plexippus", f"ev-{name}")
                                      for name in ("1A", "1B")])
    plain = with_units(tuple(Reading(name, "r1", f"o{name}", "raw_reading", "taxon: Danaus plexippus") for name in ("1A", "1B")))
    assert agreement.literal_refusal(keyed, plain, literal="Danaus plexippus", named=plain) is None


def test_a_code_candidate_whose_quote_writes_a_genus_before_it_is_a_piece_of_the_name():
    """B1 of #289's review: a candidate "sp. 1" quoting "Epipsocus sp. 1", or
    "Epipsocus" with "sp. 1" on the next line, cuts the genus off its name."""
    code = "sp. 1 \N{FEMALE SIGN}"
    for written in ("Epipsocus " + code, "Epipsocus\n" + code):
        readings = with_units(tuple(Reading(name, "r1", f"o{name}", "raw_reading", written) for name in ("1A", "1B")))
        cut = task("taxon", candidates=[Candidate(name, written, code, f"ev-{name}") for name in ("1A", "1B")])
        refused = agreement.literal_refusal(cut, readings, literal=code, named=readings)
        assert refused is not None and refused.reason == agreement.PART_OF_NAME
        assert "writes the longer name 'Epipsocus'" in refused.retry
    # The code on a line of its own, below a line with no genus at its end, settles.
    alone = "Mossy forest 6400'\n" + code
    readings = with_units(tuple(Reading(name, "r1", f"o{name}", "raw_reading", alone) for name in ("1A", "1B")))
    own = task("taxon", candidates=[Candidate(name, alone, code, f"ev-{name}") for name in ("1A", "1B")])
    assert agreement.literal_refusal(own, readings, literal=code, named=readings) is None


def test_the_reviewers_taxon_probes_end_in_review_not_resolved():
    for received, value, authority in ((GBIF_UNRELATED, "Bombus impatiens Cresson, 1863", "gbif:999"),
                                       (GBIF_TWO, "Episcopus Other, 1900", "gbif:2")):
        tools = FakeTools({("gbif", received.query): received})
        given = dict(outcome="resolved", literal="Epipsocus sp. 1", reading_names=["1A"], value=value,
                     authority_id=authority, source_evidence_ids=[received.evidence.id])
        script = Script(call("lookup", source="gbif", query=received.query), given, given, given)

        outcome = resolve(script, task("taxon"), tools)

        assert outcome.answer.outcome == "sources_cannot_resolve" and outcome.failure is None


def test_label_lacks_value_carries_no_value():
    script = Script(
        dict(outcome="label_lacks_value", literal="Davao"),
        dict(outcome="label_lacks_value", explanation="No reading names a county."),
    )

    outcome = resolve(script, task("county"))

    assert outcome.failure is None and outcome.answer.outcome == "label_lacks_value"
    assert outcome.answer.literal is None
    assert "leave literal, value and authority_id empty" in retries(script.seen[1][0])[0]


def test_several_possibilities_from_a_date_check():
    script = Script(
        call("parse_date", literal="4-5-48"),
        dict(outcome="several_possibilities", options=["1948-04-05", "1948-06-04"]),
        dict(outcome="several_possibilities", options=["1948-04-05", "1948-05-04"],
             literal="4-5-48", reading_names=["1A", "1B"]),
    )

    outcome = resolve(script, task("date_visited_from"))

    assert outcome.failure is None
    assert outcome.answer.options == ["1948-04-05", "1948-05-04"]
    assert tool_returns(script.seen[1][0])[0]["status"] == "ambiguous"
    assert "'1948-06-04' is not text a reading contains" in retries(script.seen[2][0])[0]


def test_one_reading_of_an_ambiguous_date_is_sent_back_and_both_go_to_review():
    script = Script(
        call("parse_date", literal="4-5-48"),
        dict(outcome="resolved", literal="4-5-48", reading_names=["1A"], value="1948-04-05",
             explanation="Another label writes the month by name."),
        dict(outcome="several_possibilities", options=["1948-04-05", "1948-05-04"],
             literal="4-5-48", reading_names=["1A"], explanation="Day and month can be read either way."),
    )

    outcome = resolve(script, task("date_visited_from"))

    assert tool_returns(script.seen[1][0])[0]["status"] == "ambiguous"
    assert "'1948-04-05' differs from the literal" in retries(script.seen[2][0])[0]
    assert outcome.failure is None and outcome.answer.outcome == "several_possibilities"
    assert outcome.answer.options == ["1948-04-05", "1948-05-04"]


# READINGS with label 2 read by two readers who agree: a label one reader read backs nothing (the
# rule's point 3), so the checks on a value below are made where readers agree.
AGREED_LABEL_2 = with_units((*READINGS[:2],
    Reading("2A", "region-2", "obs-2a", "raw_reading", "alt. 1500 ft\nca. 1200 m"),
    Reading("2B", "region-2", "obs-2b", "raw_reading", "alt. 1500 ft\nca. 1200 m")))


def test_a_resolved_value_comes_from_a_check_that_settles_the_literal():
    script = Script(
        call("parse_elevation", literal="1500 ft"),
        dict(outcome="resolved", literal="1500 ft", reading_names=["2A"], value="1500"),
    )

    outcome = resolve_on(AGREED_LABEL_2, script, task("elevation_from_ft", candidates=offered(("2A", "1500 ft"))))

    assert tool_returns(script.seen[1][0])[0]["status"] == "success"
    assert outcome.failure is None and outcome.answer.value == "1500"


@pytest.mark.parametrize("failure", [
    SourceAnswer("gbif", "Epipsocus", LookupStatus.TIMEOUT, (), None, "GBIF timed out"),
    RuntimeError("socket closed"),
])
def test_a_source_outage_leaves_the_field_for_retry(failure):
    tools = FakeTools({("gbif", "Epipsocus"): failure})
    script = Script(
        call("lookup", source="gbif", query="Epipsocus"),
        dict(outcome="sources_cannot_resolve", explanation="GBIF did not answer."),
    )

    outcome = resolve(script, task("taxon"), tools)

    assert outcome.failure == "source_unavailable"
    assert outcome.answer.outcome == "sources_cannot_resolve"  # kept for the retry
    assert tool_returns(script.seen[1][0])[0]["status"] in {"timeout", "provider_error"}


TGN_DOWN = SourceAnswer("tgn", "Davao", LookupStatus.AUTHORIZATION, (), None,
                        "Getty TGN refused the request with HTTP 403")
WIKIDATA_NONE = SourceAnswer("wikidata", "Davao", LookupStatus.NO_MATCH, (),
                             Evidence(id="ev-wd-1", kind="lookup", source="wikidata", locator=None,
                                      excerpt="Wikidata has no place for 'Davao'"),
                             "Wikidata has no place for 'Davao'")


@pytest.mark.parametrize("answer", [
    dict(outcome="sources_cannot_resolve", literal="Davao", reading_names=["1A"],
         explanation="Getty TGN did not answer; Wikidata has no town Davao."),
    dict(outcome="label_lacks_value", explanation="No reading names a town."),
    dict(outcome="several_possibilities", options=["Davao", "Mindanao"],
         explanation="The town may be either."),
])
def test_one_source_down_among_several_leaves_the_experts_own_answer(answer):
    """One dead source does not void the field: Wikidata answered, so the
    expert's unresolved answer stands for review, naming Getty TGN."""
    tools = FakeTools({("tgn", "Davao"): TGN_DOWN, ("wikidata", "Davao"): WIKIDATA_NONE})
    script = Script(
        lambda messages, info: ModelResponse(parts=[
            ToolCallPart("lookup", {"source": "tgn", "query": "Davao"}),
            ToolCallPart("lookup", {"source": "wikidata", "query": "Davao"})]),
        answer,
    )

    outcome = resolve(script, task("city"), tools)

    assert outcome.failure is None and outcome.answer.outcome == answer["outcome"]
    assert outcome.unreachable == ("tgn",)
    assert outcome.evidence == [WIKIDATA_NONE.evidence]


@pytest.mark.parametrize("others", [
    # Every lookup failed operationally: Wikidata timed out too.
    {("wikidata", "Davao"): SourceAnswer("wikidata", "Davao", LookupStatus.TIMEOUT, (), None)},
    # A refused query is no answer either.
    {("geolocate", "Davao"): SourceAnswer("geolocate", "Davao", LookupStatus.POLICY, (), None)},
])
def test_an_expert_none_of_whose_lookups_answered_waits_for_a_retry(others):
    tools = FakeTools({("tgn", "Davao"): TGN_DOWN, **others})
    [(source, query)] = others
    script = Script(
        lambda messages, info: ModelResponse(parts=[
            ToolCallPart("lookup", {"source": "tgn", "query": "Davao"}),
            ToolCallPart("lookup", {"source": source, "query": query})]),
        dict(outcome="sources_cannot_resolve", explanation="No source answered."),
    )

    outcome = resolve(script, task("city"), tools)

    assert outcome.failure == "source_unavailable"
    unreachable = ("tgn", "wikidata") if source == "wikidata" else ("tgn",)
    assert outcome.unreachable == unreachable


def test_a_query_that_later_succeeds_clears_its_outage():
    tools = FakeTools({("gbif", "Epipsocus"): GBIF_SUCCESS})
    script = Script(
        call("lookup", source="gbif", query="Epipsocus"),
        dict(outcome="sources_cannot_resolve", explanation="GBIF answered; not settled."),
    )
    flaky = iter([SourceAnswer("gbif", "Epipsocus", LookupStatus.RATE_LIMITED, (), None)])

    async def lookup(source_id, query, *, field_key):
        return next(flaky, GBIF_SUCCESS)

    tools.lookup = lookup  # type: ignore[method-assign]
    script.steps.insert(1, call("lookup", source="gbif", query="Epipsocus"))

    outcome = resolve(script, task("taxon"), tools)

    assert outcome.failure is None and outcome.answer.outcome == "sources_cannot_resolve"


def test_an_unapproved_source_is_refused_without_a_call():
    tools = FakeTools(sources=("geolocate",))
    script = Script(call("lookup", source="tgn", query="Davao"),
                    dict(outcome="sources_cannot_resolve", explanation="No source settled it."))

    outcome = resolve(script, task("city"), tools)

    assert tools.calls == []
    refused = tool_returns(script.seen[1][0])[0]
    assert refused["status"] == "policy_blocked" and "geolocate" in refused["note"]
    assert outcome.failure is None  # a refusal is not an outage


def test_a_budget_that_cannot_fit_a_call_fails_the_field():
    script = Script(dict(outcome="label_lacks_value"))

    outcome = resolve(script, task("habitat"), cost=meter(cap=100))

    assert outcome.failure == "budget_exhausted" and outcome.answer is None
    assert script.seen == [] and outcome.model_calls == 0


def test_a_request_over_the_input_bound_fails_the_field_as_too_large_not_as_the_cost_limit():
    script = Script(dict(outcome="label_lacks_value"))
    huge = with_units((Reading("9A", "region-9", "obs-9a", "raw_reading", "x" * 200_000),))
    resolver = make_resolver(model_factory=script.model, meter=meter(), date_rules=PILOT_DATES)

    outcome = asyncio.run(resolver(task("habitat"), READINGS + huge, CONTEXT, tools=FakeTools()))

    assert (outcome.answer, outcome.failure) == (None, "input_too_large")
    assert script.seen == [] and outcome.model_calls == 0


class _Client:
    def __init__(self):
        self.closed = 0

    async def close(self):
        self.closed += 1


def test_each_experts_inference_client_is_closed():
    clients = []

    def factory():
        model = Script(dict(outcome="label_lacks_value")).model()
        model.client = _Client()  # As model_gateway.model_for's AsyncInferenceClient.
        clients.append(model.client)
        return model

    resolver = make_resolver(model_factory=factory, meter=meter())

    async def two():
        await resolver(task("habitat"), READINGS, CONTEXT, tools=FakeTools())
        await resolver(task("collectors"), READINGS, CONTEXT, tools=FakeTools())

    asyncio.run(two())

    assert [client.closed for client in clients] == [1, 1]


@pytest.fixture
def field_clock(monkeypatch):
    """Hold only this loop's time; production owns scheduling and cancellation."""
    @contextmanager
    def controlled():
        loop = asyncio.get_running_loop()
        clock = SimpleNamespace(origin=loop.time())
        clock.now = clock.origin
        with monkeypatch.context() as patch:
            patch.setattr(loop, "time", lambda: clock.now)
            yield clock

    return controlled


def test_the_field_deadline_is_a_timeout(field_clock):
    cost = meter()
    cancelled = False

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow(messages, info):
            nonlocal cancelled
            entered.set()
            assert cost.outstanding_micros > 0, "model entry must follow a real reservation"
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled = True
                raise
            return final(outcome="label_lacks_value")(messages, info)

        resolver = make_resolver(model_factory=lambda: FunctionModel(slow), meter=cost,
                                 field_timeout_seconds=0.05)
        with field_clock() as clock:
            pending = asyncio.create_task(resolver(task("habitat"), READINGS, CONTEXT, tools=FakeTools()))
            await entered.wait()
            clock.now = clock.origin + 0.06
            # First let the loop notice the due timer, then run its callback.
            # Only production's asyncio.timeout may cancel the resolver/model.
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            if not pending.cancelling():
                # Missing/disabled cancellation must fail normally, not hang.
                release.set()
            result = await pending
            # Observe production cancellation before asyncio.run() cleanup can
            # cancel a model request that survived the field deadline.
            assert cancelled, "the production field deadline must cancel the model request"
            return result

    outcome = asyncio.run(run())

    assert outcome.failure == "timeout" and outcome.answer is None
    assert outcome.model_calls == 1
    # The cancelled request keeps its worst case: it may have been billed.
    assert cost.outstanding_micros == 0 and cost.spent_micros == outcome.cost_micros > 0


@pytest.mark.parametrize(("factory_seconds", "agent_seconds"), [
    (0.06, 0.0), (0.0, 0.06), (0.03, 0.03),
], ids=["model_factory", "Agent", "combined"])
def test_field_initialization_uses_the_original_deadline(
        monkeypatch, field_clock, factory_seconds, agent_seconds):
    cost = meter()
    phases = []
    agent_type = experts.Agent

    async def respond(messages, info):
        # With a renewed/missing deadline this finite model returns an answer.
        # No fixture raises TimeoutError or cancels the resolver.
        for _ in range(4):
            await asyncio.sleep(0)
        return final(outcome="label_lacks_value")(messages, info)

    def factory():
        phases.append(("factory", clock.now - clock.origin))
        clock.now += factory_seconds
        return FunctionModel(respond)

    def construct_agent(*args, **kwargs):
        phases.append(("Agent", clock.now - clock.origin))
        made = agent_type(*args, **kwargs)
        clock.now += agent_seconds
        return made

    monkeypatch.setattr(experts, "Agent", construct_agent)
    resolver = make_resolver(model_factory=factory, meter=cost, field_timeout_seconds=0.05)

    async def run():
        nonlocal clock
        with field_clock() as clock:
            result = await resolver(task("habitat"), READINGS, CONTEXT, tools=FakeTools())
            assert clock.now - clock.origin == pytest.approx(0.06)
            return result

    clock = None
    outcome = asyncio.run(run())

    assert phases == [("factory", 0.0), ("Agent", pytest.approx(factory_seconds))]
    assert outcome.failure == "timeout" and outcome.answer is None, (
        "model_factory and Agent construction must share the original 0.05 s budget; "
        "expiry must be delivered when initialization next yields to the loop"
    )
    assert cost.outstanding_micros == 0


# An expert's budget: the real run of 2026-10-09 (twelve fields on seven
# specimens ran out of tool calls or requests, and the resolver's fallback
# replaced the expert's own answer).

# 105526321's labels as its readers wrote them in that run (sex sign left out).
MCKINLEY = with_units((
    Reading("1A", "region-1", "obs-1a", "decided_transcript", "FMNHINS\n4486784"),
    Reading("1B", "region-1", "obs-1b", "raw_reading", "FMNHINS\n4486784"),
    Reading("2A", "region-2", "obs-2a", "decided_transcript",
            "10-6-78-la\nE. slope Mt. McKinley\nDavao Prov.\nMindanao, P.I.\nF.G. Werner\n"
            "3 sept. '46\nMossy forest 6400'\nsp. 30"),
    Reading("2B", "region-2", "obs-2b", "raw_reading",
            "10-6-78-1a\nE.slope Mt. McKinley\nDavao Prov.\nMindanao, P.I.\nF.G. Wermer\n"
            "3 Sept. '46\nMossy forest 6400'\nSp.30"),
))
# The organiser's city for 105526321: the mountain.
MCKINLEY_CITY = FieldTask(
    key="city", mandatory=True, current=FieldValue(state=ValueState.SUPPORTED, literal="Mt. McKinley"),
    candidates=tuple(offered(("2A", "Mt. McKinley"), ("2B", "Mt. McKinley"))), tools=FIELD_TOOLS["city"])
# Its city expert's lookups in that run, turn by turn: twelve, then a thirteenth
# that the tool-call limit stopped.
MCKINLEY_TURNS = (
    (("tgn", "Mount McKinley, Davao, Philippines"), ("wikidata", "Mount McKinley, Davao, Philippines"),
     ("geolocate", "Mt. McKinley, Davao, Philippines"), ("nga", "Mount McKinley, Davao, Philippines")),
    (("geolocate", "McKinley, Davao, Philippines"), ("tgn", "McKinley, Davao, Philippines"),
     ("wikidata", "McKinley, Davao, Philippines"), ("nga", "McKinley, Davao, Philippines")),
    (("geolocate", "Mount McKinley, Davao, Philippines"), ("nga", "Mount McKinley, Mindanao, Philippines"),
     ("wikidata", "Mount McKinley, Mindanao, Philippines"), ("tgn", "Mount McKinley, Mindanao, Philippines")),
    (("geolocate", "McKinley, Mindanao, Philippines"),),
)


def no_place(source: str, query: str) -> SourceAnswer:
    return SourceAnswer(source, query, LookupStatus.NO_MATCH, (),
                        Evidence(id=f"ev-{source}-{query}", kind="lookup", source=source, locator=None,
                                 excerpt="no place"), "no place")


def lookups(*pairs) -> Step:
    """One turn that asks each (source, query) at once."""
    return lambda messages, info: ModelResponse(parts=[
        ToolCallPart("lookup", {"source": source, "query": query}) for source, query in pairs])


def resolve_on(readings, script: Script, field: FieldTask, tools=None, *, cost=None, **kw):
    resolver = make_resolver(model_factory=script.model, meter=cost or meter(), date_rules=PILOT_DATES, **kw)
    return asyncio.run(resolver(field, readings, CONTEXT, tools=tools or FakeTools()))


def mckinley(*after: Step | dict):
    """105526321's city expert: its four turns of lookups, then `after`."""
    tools = FakeTools({pair: no_place(*pair) for turn in MCKINLEY_TURNS for pair in turn})
    return tools, Script(*(lookups(*turn) for turn in MCKINLEY_TURNS), *after)


def test_an_expert_out_of_tool_calls_answers_from_what_it_has():
    """The thirteenth lookup is over the limit: the expert is asked once more,
    its tools withheld, and its own answer stands (no fallback), so the
    not-on-the-label rule can read it."""
    tools, script = mckinley(dict(outcome="label_lacks_value",
                                  explanation="Mt. McKinley is a mountain; no reading names a town."))
    cost = meter()

    outcome = resolve_on(MCKINLEY, script, MCKINLEY_CITY, tools, cost=cost)

    assert (outcome.failure, outcome.fallback, outcome.answer.outcome) == (None, False, "label_lacks_value")
    assert len(tools.calls) == 12  # the thirteenth never ran
    assert outcome.model_calls == 5 and outcome.cost_micros == cost.spent_micros
    messages, info = script.seen[-1]
    assert info.function_tools == []  # its tools are withheld
    last = messages[-1]
    assert [p.content for p in last.parts if isinstance(p, ToolReturnPart)] == [experts.NOT_RUN]
    assert isinstance(last.parts[-1], UserPromptPart) and last.parts[-1].content == experts.ANSWER_NOW_PROMPT


def test_an_expert_out_of_requests_answers_from_what_it_has():
    tools = FakeTools({("gbif", q): SourceAnswer("gbif", q, LookupStatus.NO_MATCH, (), None)
                       for q in ("Epipsocus", "Epipsocvs")})
    script = Script(call("lookup", source="gbif", query="Epipsocus"),
                    call("lookup", source="gbif", query="Epipsocvs"),
                    dict(outcome="sources_cannot_resolve", literal="Epipsocus sp. 1", reading_names=["1A"],
                         explanation="GBIF has no match for either spelling."))
    cost = meter()

    outcome = resolve(script, task("taxon"), tools, cost=cost, request_limit=2)

    assert (outcome.failure, outcome.fallback) == (None, False)
    assert (outcome.answer.outcome, outcome.answer.literal) == ("sources_cannot_resolve", "Epipsocus sp. 1")
    assert outcome.model_calls == 3 and outcome.cost_micros == cost.spent_micros
    messages, info = script.seen[2]
    assert info.function_tools == []
    # The last lookup's result, which the request limit kept from being sent, is in it.
    assert [r["query"] for r in tool_returns(messages)] == ["Epipsocus", "Epipsocvs"]
    assert messages[-1].parts[-1].content == experts.ANSWER_NOW_PROMPT


def test_an_answer_now_that_breaks_its_checks_leaves_the_fallback():
    tools = FakeTools({("gbif", "Epipsocus"): SourceAnswer("gbif", "Epipsocus", LookupStatus.NO_MATCH, (), None)})
    # A taxon resolved with no GBIF success is sent back, and no request is left.
    script = Script(call("lookup", source="gbif", query="Epipsocus"),
                    dict(outcome="resolved", literal="Epipsocus sp. 1", reading_names=["1A"]))

    outcome = resolve(script, task("taxon"), tools, request_limit=1)

    assert outcome.answer == FieldAnswer(outcome="sources_cannot_resolve", explanation=EXHAUSTED)
    assert outcome.fallback and outcome.failure is None and outcome.model_calls == 2


class Refusing(CostMeter):
    """A run ceiling that pays for `allowed` requests and refuses the next."""

    def __init__(self, allowed: int):
        super().__init__(1_000_000, input_micros_per_million=200_000, output_micros_per_million=600_000)
        self.allowed = allowed

    async def reserve(self, input_tokens, output_tokens):
        if self.allowed == 0:
            raise experts.BudgetExhausted("run_cost_ceiling")
        self.allowed -= 1
        return await super().reserve(input_tokens, output_tokens)


def test_an_answer_now_the_run_ceiling_cannot_pay_for_is_never_sent():
    tools = FakeTools({("gbif", "Epipsocus"): SourceAnswer("gbif", "Epipsocus", LookupStatus.NO_MATCH, (), None)})
    script = Script(call("lookup", source="gbif", query="Epipsocus"),
                    dict(outcome="sources_cannot_resolve", explanation="Never sent."))
    cost = Refusing(allowed=1)

    outcome = resolve(script, task("taxon"), tools, cost=cost, request_limit=1)

    # The field reports why (the review of #299): the ceiling refused it.
    assert (outcome.answer, outcome.failure, outcome.fallback) == (None, "budget_exhausted", False)
    assert len(script.seen) == 1 and outcome.model_calls == 1
    assert cost.outstanding_micros == 0 and cost.spent_micros == outcome.cost_micros


def test_many_experts_at_once_under_a_small_ceiling_all_answer_when_their_spend_fits():
    """In this branch's real runs 105526321's experts were refused under a
    cap of USD 0.08 that their real spend (about USD 0.035) fitted: the worst
    cases of every expert's first request, held at once, did not. A request
    that does not fit now waits for held ones to settle; the ceiling holds."""
    keys = ("habitat", "collectors", "collection_code", "collection_method", "verbatim_dts", "elevation_to_m",
            "elevation_to_ft", "date_identified")
    held: list[int] = []
    probe = meter()

    async def answer(messages, info):
        held.append(probe.outstanding_micros)
        return final(outcome="label_lacks_value")(messages, info)

    resolver = make_resolver(model_factory=lambda: FunctionModel(answer), meter=probe)
    for key in keys:  # each expert's one request, alone: its worst case
        asyncio.run(resolver(task(key), READINGS, CONTEXT, tools=FakeTools()))
    worst = max(held)
    cost = meter(worst + worst // 2)  # room for one request's worst case at a time

    async def slow(messages, info):
        await asyncio.sleep(0.01)
        return final(outcome="label_lacks_value")(messages, info)

    resolver = make_resolver(model_factory=lambda: FunctionModel(slow), meter=cost)

    async def eight():
        return await asyncio.gather(*(resolver(task(key), READINGS, CONTEXT, tools=FakeTools()) for key in keys))

    outcomes = asyncio.run(eight())

    assert [o.failure for o in outcomes] == [None] * 8
    assert all(o.answer.outcome == "label_lacks_value" for o in outcomes)
    assert cost.outstanding_micros == 0 and cost.spent_micros <= cost.cap_micros
    assert cost.spent_micros == sum(o.cost_micros for o in outcomes)


def test_tool_results_tell_an_expert_near_its_limits_to_answer_now():
    tools, script = mckinley(dict(outcome="label_lacks_value", explanation="No town."))

    resolve_on(MCKINLEY, script, MCKINLEY_CITY, tools)

    first, second = (tool_returns(script.seen[turn][0])[-4:] for turn in (1, 2))
    assert not any("budget" in result for result in first)  # eight of twelve left
    assert all(result["budget"].startswith("Answer now") for result in second)  # four left
    assert "(tool calls left: 4 of 12; turns left: 4 of 6)" in second[0]["budget"]
    # The last turn: one lookup a turn, five turns made, one left.
    tools = FakeTools({("gbif", q): SourceAnswer("gbif", q, LookupStatus.NO_MATCH, (), None)
                       for q in ("A", "B", "C", "D", "E")})
    script = Script(*(call("lookup", source="gbif", query=q) for q in "ABCDE"),
                    dict(outcome="sources_cannot_resolve", explanation="No match."))
    resolve(script, task("taxon"), tools)
    budgets = [result.get("budget") for result in tool_returns(script.seen[-1][0])]
    assert budgets[:4] == [None] * 4 and "turns left: 1 of 6" in budgets[4]


# 105526330's label 2 (decided reading) as its reader wrote it in that run.
LABEL_330 = with_units((Reading("2A", "region-2", "obs-2a", "decided_transcript",
                     "IV-29-68-2\nYepocapa,4800 ft.\nChimaltenago\nGuatemala,IV-25\n1948, R.D. Mitchell"),))


def test_a_repeated_check_is_answered_from_its_first_call(monkeypatch):
    """105526330's date expert asked parse_date the same thing three times."""
    from specimen_digitization.field_research import checks

    runs = []
    parse = checks.parse_date
    monkeypatch.setattr(checks, "parse_date", lambda *args, **kw: runs.append(args) or parse(*args, **kw))
    same = {"literal": "IV-25\n1948", "year_literal": "1948"}
    script = Script(
        lambda messages, info: ModelResponse(parts=[
            ToolCallPart("parse_date", same), ToolCallPart("parse_date", {**same, "literal": "IV-25 1948"})]),
        call("parse_date", **same),
        dict(outcome="sources_cannot_resolve", explanation="parse_date reads no date there."),
    )
    field = FieldTask(key="date_visited_from", mandatory=True,
                      current=FieldValue(state=ValueState.SUPPORTED, literal="IV-25\n1948"),
                      candidates=tuple(offered(("2A", "IV-25\n1948"))), tools=FIELD_TOOLS["date_visited_from"])

    resolve_on(LABEL_330, script, field)

    assert runs == [("IV-25\n1948",), ("IV-25 1948",)]  # the repeat ran nothing
    first, _, again = tool_returns(script.seen[2][0])
    assert again["repeat"] == experts.REPEAT_NOTE
    assert {key: value for key, value in again.items() if key != "repeat"} == first


def test_a_repeated_lookup_is_sent_once():
    found = no_place("tgn", "Mount McKinley, Davao, Philippines")
    tools = FakeTools({("tgn", found.query): found})
    script = Script(lookups(("tgn", found.query), ("tgn", found.query)), lookups(("tgn", found.query)),
                    dict(outcome="label_lacks_value", explanation="No town."))

    outcome = resolve_on(MCKINLEY, script, MCKINLEY_CITY, tools)

    assert tools.calls == [("tgn", found.query, "city")]
    assert outcome.evidence == [found.evidence]
    shown = tool_returns(script.seen[2][0])
    assert ["repeat" in result for result in shown] == [False, True, True]


@pytest.mark.parametrize("key", ["country", "county"])
def test_the_country_and_county_experts_have_no_geolocate(key):
    """In the real runs of 2026-10-09 every county GEOLocate lookup was refused
    before it was sent (105526329's "Yepocapa, Chimaltenango, Guatemala"
    among them), and GEOLocate settles no country: their experts ask the
    gazetteers only."""
    from specimen_digitization.field_research.prompts import FIELD_LABELS, instructions

    assert FIELD_TOOLS[key] == ("tgn", "wikidata", "nga")
    brief = instructions(key).split(f"Field: {FIELD_LABELS[key]} ({key})", 1)[1]
    assert "geolocate" not in brief.lower()
    query = "Yepocapa, Chimaltenango, Guatemala"
    tools = FakeTools()
    script = Script(call("lookup", source="geolocate", query=query),
                    dict(outcome="sources_cannot_resolve", explanation="No source settled it."))

    outcome = resolve(script, task(key), tools)

    lookup = script.seen[0][1].function_tools[0]
    assert lookup.parameters_json_schema["properties"]["source"]["enum"] == ["tgn", "wikidata", "nga"]
    assert "geolocate" not in lookup.description
    assert tools.calls == [] and outcome.failure is None


def test_the_briefs_answer_label_lacks_value_for_a_value_the_label_does_not_write():
    """In the real run of 2026-10-09, 105526326's city expert (labels naming
    only "Davao, Prov.") and 105526329's date-identified expert (only a
    collecting date, "IV-23-48" with "R.D.mitchell") answered
    sources_cannot_resolve, so the not-on-the-label rule could not read them."""
    from specimen_digitization.field_research.prompts import instructions

    common = instructions("habitat")
    [lacks] = [line for line in common.splitlines() if line.startswith("- label_lacks_value:")]
    assert "A value you could only infer or look up is not on the label" in lacks
    [cannot] = [line for line in common.splitlines() if line.startswith("- sources_cannot_resolve:")]
    assert cannot.endswith("A value the labels do not write is label_lacks_value, never sources_cannot_resolve.")
    assert '"<Name> Prov." names the province, never the town <Name>' in instructions("city")
    date = instructions("date_identified")
    assert 'with no "det." are the collector and the collecting date' in date
    assert "answer label_lacks_value, even when the labels write a collecting date" in date


@pytest.mark.parametrize("key", ["collectors", "collection_code", "habitat", "collection_method", "verbatim_dts"])
def test_the_briefs_of_fields_no_source_checks_answer_the_text_the_units_support(key):
    """In this branch's real run of 105526321, its verbatim D/T/S expert answered
    several_possibilities between 2A's "3 sept. '46" and 2B's "3 Sept. '46". The brief of each
    field no source checks has its expert answer the reader's text the units support, naming the
    readings that hold it, and answer several_possibilities only where it finds no text to
    answer (rule 4; WP 1.3's rework of the five briefs). No brief names the first pass's
    preferred reader or calls another reader's text "evidence only"."""
    from specimen_digitization.field_research.prompts import FIELD_LABELS, instructions

    brief = instructions(key).split(f"Field: {FIELD_LABELS[key]} ({key})", 1)[1]
    assert len([line for line in brief.splitlines() if " the units support, naming the readings that hold " in line]) == 1
    [neither] = [line for line in brief.splitlines() if "several_possibilities, with each reader's text" in line]
    assert "only where you find no " in neither
    assert "first pass" not in brief and "preferred" not in brief and "evidence only" not in instructions(key)


# Real names and words the briefs once gave as examples. In this branch's
# third real run of 105526321, its taxon expert looked up "Epipsocus", the
# taxon brief's example genus, which no label of that specimen writes.
REAL_EXAMPLES = (
    "Epipsocus", "Bombus", "Danaus", "plexippus", "impatiens", "megalippe", "Hagen", "Davao", "Mindanao",
    "Philippine", "Philippines", "Guatemala", "Chimaltenango", "Yepocapa", "San Pedro", "Sacatepequez",
    "Cook", "Illinois", "Evanston", "McKinley", "Apo", "Werner", "Mockford", "Mitchell",
)


def test_no_brief_gives_an_example_a_model_could_take_for_label_text():
    """Examples are patterns (<Genus>, <Place>, <n>): no real taxon, place,
    person, year or slide code, in any brief or in the lookup tool's
    description. The rule G29 states for place abbreviations, which replaced
    the notation table (#295: the letter rule's line under Label notations
    and the place rule's line that names the expansions its letters fit),
    is a rule, not an example, and keeps its names, as the table's line did."""
    import re

    from specimen_digitization.field_research.prompts import instructions

    def letter_rule(line: str) -> bool:
        return line.startswith("- A place abbreviation") or "whose words its letters fit in order" in line

    from specimen_digitization.ontology import render, render_instructions

    for key in FIELD_TOOLS:
        # The ontology's text and its rules hold the label notations from their sources
        # (ontology/specimen.yaml), which name real places by design; the shared rules and the
        # briefs give patterns.
        written = instructions(key).replace(render(brief=True).strip(), "").replace(
            render_instructions("expert", key).strip(), "")
        text = "\n".join(line for line in written.splitlines() if not letter_rule(line))
        assert [name for name in REAL_EXAMPLES if re.search(rf"\b{name}\b", text)] == [], key
        assert not re.search(r"\b(18|19|20)\d\d\b", text), key  # a year
        assert not re.search(r"\b[IVX]+-\d+-\d+-\d+", text), key  # a slide code
    assert ("Examples in these instructions are patterns, never text to look up or copy"
            in instructions("taxon"))
    script = Script(dict(outcome="label_lacks_value"))
    resolve(script, task("city"))
    description = script.seen[0][1].function_tools[0].description
    assert [name for name in REAL_EXAMPLES if name in description] == []


def test_the_habitat_brief_never_takes_a_collecting_method_for_the_habitat():
    """105526328's habitat expert confirmed the organiser's "trap", the end
    of its collecting line "lot #2 cut branch / trap", in this branch's real
    run of 529f8033c."""
    from specimen_digitization.field_research.prompts import FIELD_LABELS, instructions

    brief = instructions("habitat").split(f"Field: {FIELD_LABELS['habitat']} (habitat)", 1)[1]
    [line] = [line for line in brief.splitlines() if line.startswith("- A collecting method or device")]
    assert all(word in line for word in ("a trap", "beating", "Berlese", "pitfall", "cut branch"))
    assert "is the collection method, never the habitat" in line
    assert line.endswith("the label lacks a habitat: answer label_lacks_value.")


def test_the_shared_brief_has_the_expert_stop_when_the_sources_have_answered():
    from specimen_digitization.field_research.prompts import instructions

    text = instructions("city")
    assert "Keep going until" not in text
    assert 'try its abbreviations written out ("<Name> Province" for "<Name> Prov.")' in text
    assert 'about the unit written out ("<Name> Province, <Country>")' in instructions("province_state")
    assert "the state line is this field's literal" in instructions("province_state")
    assert "Then stop and answer: when the sources have answered what they can" in text
    assert "the same name with other larger units after it is the same lookup" in text
    assert "when a tool result says to answer now, answer" in text


def test_an_experts_own_sources_cannot_resolve_is_no_fallback():
    script = Script(dict(outcome="sources_cannot_resolve", literal="Epipsocus sp. 1", reading_names=["1A"],
                         explanation="GBIF cannot settle the genus."))

    outcome = resolve(script, task("taxon"))

    assert outcome.answer.outcome == "sources_cannot_resolve" and outcome.answer.literal == "Epipsocus sp. 1"
    assert not outcome.fallback


def _cut_off(messages, info):
    """An answer the provider cut off at its token limit, in the middle of its arguments."""
    return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, '{"outcome": "resolved", "literal": "Epips')],
        finish_reason="length")


UNCHECKED_RUNS = {
    # Three answers this module's checks refuse (the last one's retry is never sent).
    "refused": ([{**GBIF_ANSWER, "value": "Epipsocus Banks, 1920", "authority_id": None}] * 3,
        "cause=output_retries retries=check=2"),
    "not-the-answer-tool": ([{"outcome": "nonsense"}] * 3, "cause=output_retries retries=schema=2"),
    "no-tool-call": ([lambda messages, info: ModelResponse(parts=[])] * 3, "cause=output_retries retries=no_answer=2"),
    "a-tool-it-does-not-have": ([call("search_web", query="Epipsocus")] * 2, "cause=tool_retries retries=unknown_tool=1"),
    "cut-off": ([_cut_off] * 3, "error=IncompleteToolCall cause=token_limit_in_call retries=schema=2"),
}


@pytest.mark.parametrize("name", UNCHECKED_RUNS)
def test_an_unchecked_run_logs_why_by_kind_and_never_its_text(name, caplog):
    """The paid sample of 2026-12-03 ended 72 fields of 27 records here, 60 of them with no
    answer the checks had refused, and its log said only "UnexpectedModelBehavior"."""
    steps, logged = UNCHECKED_RUNS[name]
    with caplog.at_level(logging.WARNING, logger="specimen_digitization.field_research.experts"):
        outcome = resolve(Script(*steps), task("taxon"), FakeTools({("gbif", "Epipsocus"): GBIF_SUCCESS}))
    assert outcome.answer == FieldAnswer(outcome="sources_cannot_resolve", explanation=experts.UNCHECKED)
    assert "answer unchecked: field=taxon error=" in caplog.text and logged in caplog.text
    assert "Epipsocus" not in caplog.text and "nonsense" not in caplog.text
    assert bool(outcome.rejected) is (name == "refused")


def test_a_provider_error_is_a_model_error_logged_by_class_only(caplog):
    def broken(messages, info):
        raise ModelHTTPError(503, "deepseek", body="label text Epipsocus sp. 1")

    script = Script(broken)
    with caplog.at_level(logging.WARNING, logger="specimen_digitization.field_research.experts"):
        outcome = resolve(script, task("taxon"))

    assert outcome.failure == "model_error" and outcome.answer is None
    assert "ModelHTTPError" in caplog.text and "Epipsocus" not in caplog.text


def production_resolver(monkeypatch, answer, cost):
    """Field research's production resolver (step._production_resolver: the
    harness route through the Hugging Face gateway, wrapped as production
    wraps it) on `cost`, every request it sends to the provider answered by
    `answer(request)` (httpx.MockTransport): nothing leaves the process. With
    it, the timeout each request carried, in order."""
    from huggingface_hub.hf_api import InferenceProviderMapping
    from huggingface_hub.inference._providers._common import HARDCODED_MODEL_INFERENCE_MAPPING
    from huggingface_hub.utils import _http as hf_http

    from specimen_digitization.field_research import step as field_step
    from specimen_digitization.model_gateway import HUGGINGFACE_ROUTES

    route = HUGGINGFACE_ROUTES["harness-deepseek"]
    monkeypatch.setenv("SPECIMEN_APPROVED_INFERENCE", "true")
    monkeypatch.setenv("HF_TOKEN", "hf_synthetic_offline")
    monkeypatch.setitem(HARDCODED_MODEL_INFERENCE_MAPPING, route.provider, {
        route.model_id: InferenceProviderMapping(provider=route.provider, hf_model_id=route.model_id,
                                                 providerId=route.model_id, status="live", task="conversational")})
    timeouts = []

    def handler(request):
        timeouts.append(request.extensions["timeout"])
        return answer(request)

    monkeypatch.setattr(hf_http, "_GLOBAL_ASYNC_CLIENT_FACTORY",
                        lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    profile = SimpleNamespace(harness_route=route.route_id, date_rules=PILOT_DATES)
    return field_step._production_resolver(None, profile, cost), timeouts


def raising(error):
    """A provider answer: the client raises `error` (an httpx error class, or TimeoutError)."""
    def answer(request):
        if issubclass(error, httpx.HTTPError):
            raise error("synthetic: Epipsocus sp. 1", request=request)
        raise error("synthetic: Epipsocus sp. 1")
    answer.__name__ = error.__name__
    return answer


def status(code):
    """A provider answer with HTTP status `code` and a body quoting label text."""
    def answer(request):
        return httpx.Response(code, json={"error": "synthetic: Epipsocus sp. 1"})
    answer.__name__ = str(code)
    return answer


def malformed(request):
    """A provider answer with HTTP 200 and a body that is no completion."""
    return httpx.Response(200, text="<html>synthetic: Epipsocus sp. 1</html>")


# A model request that ran out of time (experts.timed_out): the inference
# client's own timeout (httpx's four classes, asyncio's TimeoutError), and a
# provider's 504 or 408.
TIMED_OUT = [raising(httpx.ReadTimeout), raising(httpx.ConnectTimeout), raising(httpx.WriteTimeout),
             raising(httpx.PoolTimeout), raising(TimeoutError), status(504), status(408)]
# Every other provider failure: a server error, an auth error, a refusal, a
# rate limit, a connection that failed at once, an answer that is no completion.
NOT_TIMED_OUT = [status(500), status(502), status(503), status(401), status(403), status(400),
                 status(422), status(429), status(402), raising(httpx.ConnectError), malformed]


@pytest.mark.parametrize("answer", TIMED_OUT, ids=lambda answer: answer.__name__)
def test_a_model_request_that_ran_out_of_time_is_the_fields_timeout(monkeypatch, caplog, answer):
    """The gateway's own bound on one request (step.MODEL_TIMEOUT_SECONDS),
    and a provider that says the request ran out of time, are the field's
    timeout, which the step retries and, on its last attempt, sends to
    review. Before this, each was a model error, which blocks the run."""
    from specimen_digitization.field_research import step as field_step

    cost = meter()
    resolver, timeouts = production_resolver(monkeypatch, answer, cost)
    with caplog.at_level(logging.WARNING, logger="specimen_digitization.field_research.experts"):
        outcome = asyncio.run(resolver(task("taxon"), READINGS, CONTEXT, tools=FakeTools()))

    assert outcome.failure == "timeout" and outcome.answer is None
    # One request, sent with the gateway's own bound on each of its phases.
    bound = field_step.MODEL_TIMEOUT_SECONDS
    assert timeouts == [{"connect": bound, "read": bound, "write": bound, "pool": bound}]
    # Logged by class only, never the provider's text.
    assert "ran out of time: field=taxon" in caplog.text and "Epipsocus" not in caplog.text
    # The request may have been billed: it keeps its worst case.
    assert cost.outstanding_micros == 0 and cost.spent_micros == outcome.cost_micros > 0


class ToLocalServer(httpx.AsyncBaseTransport):
    """A real HTTP transport that sends every request to a local server instead."""

    def __init__(self, port: int) -> None:
        self.port, self.inner = port, httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request):
        request.url = request.url.copy_with(scheme="http", host="127.0.0.1", port=self.port)
        return await self.inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self.inner.aclose()


def test_a_provider_that_never_answers_is_the_fields_timeout_at_the_gateways_bound(monkeypatch):
    """A real socket to a server that takes the request and never answers: the
    gateway's own bound (step.MODEL_TIMEOUT_SECONDS, made 0.2 s here) runs out
    in the inference client, which raises httpx.ReadTimeout, and the field is
    a timeout well inside the expert's own deadline."""
    from huggingface_hub.utils import _http as hf_http
    from pydantic_ai import Agent

    from specimen_digitization.field_research import step as field_step
    from specimen_digitization.model_gateway import HuggingFaceModelGateway

    monkeypatch.setattr(field_step, "MODEL_TIMEOUT_SECONDS", 0.2)
    cost = meter()
    resolver, _ = production_resolver(monkeypatch, malformed, cost)
    received = []

    async def scenario():
        async def never_answers(reader, writer):
            received.append(await reader.read(65536))
            await asyncio.sleep(30)

        server = await asyncio.start_server(never_answers, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setattr(hf_http, "_GLOBAL_ASYNC_CLIENT_FACTORY",
                            lambda: httpx.AsyncClient(transport=ToLocalServer(port)))
        try:
            # The gateway's model alone: its client raises httpx's own class,
            # no TimeoutError (experts.ClientTimeouts).
            raw = HuggingFaceModelGateway(timeout_seconds=field_step.MODEL_TIMEOUT_SECONDS)
            with pytest.raises(httpx.ReadTimeout) as raised:
                await Agent(raw.model_for("harness-deepseek")).run("synthetic")
            assert not isinstance(raised.value, TimeoutError)
            return await resolver(task("taxon"), READINGS, CONTEXT, tools=FakeTools())
        finally:
            server.close()

    outcome = asyncio.run(scenario())

    assert outcome.failure == "timeout" and outcome.answer is None
    assert len(received) == 2 and all(request.startswith(b"POST ") for request in received)


@pytest.mark.parametrize("answer", NOT_TIMED_OUT, ids=lambda answer: answer.__name__)
def test_any_other_provider_failure_is_still_a_model_error(monkeypatch, caplog, answer):
    cost = meter()
    resolver, timeouts = production_resolver(monkeypatch, answer, cost)
    with caplog.at_level(logging.WARNING, logger="specimen_digitization.field_research.experts"):
        outcome = asyncio.run(resolver(task("taxon"), READINGS, CONTEXT, tools=FakeTools()))

    assert outcome.failure == "model_error" and outcome.answer is None
    assert len(timeouts) == 1
    assert "expert failed: field=taxon" in caplog.text and "ran out of time" not in caplog.text
    assert "Epipsocus" not in caplog.text


@pytest.mark.parametrize("status, refused", [(429, True), (402, True), (503, False), (409, False)])
def test_a_request_refused_with_429_or_402_costs_the_meter_nothing(status, refused):
    # An HTTP 429 or, by the change of 2026-12-19, an HTTP 402 refuses the request before
    # any work, so it settles at zero (reliability.REFUSAL_HTTP_STATUSES); any
    # other provider error keeps the request's worst case (MeteredModel).
    # The model is wrapped as field research wraps the harness route's.
    from specimen_digitization.provider_privacy import PrivateProviderModel

    cost, held = meter(), []

    def provider(messages, info):
        held.append(cost.outstanding_micros)
        raise ModelHTTPError(status, "deepseek", body="provider_request_failed")

    resolver = make_resolver(
        model_factory=lambda: PrivateProviderModel(FunctionModel(provider)), meter=cost,
        date_rules=PILOT_DATES,
    )
    outcome = asyncio.run(resolver(task("taxon"), READINGS, CONTEXT, tools=FakeTools()))

    assert outcome.failure == "model_error" and outcome.answer is None
    [worst] = held
    assert worst > 0 and cost.outstanding_micros == 0
    assert cost.spent_micros == (0 if refused else worst)


@pytest.mark.parametrize("status, refused", [(429, True), (402, True), (503, False)])
def test_a_refusal_after_an_answer_keeps_what_the_answer_cost(status, refused):
    # Each request has its own reservation (MeteredModel): an answer the
    # provider gave and billed stays settled at its reported tokens when the
    # expert's next request is refused, and only that refused request is free.
    from specimen_digitization.provider_privacy import PrivateProviderModel

    cost, seen = meter(), []

    def provider(messages, info):
        seen.append((cost.spent_micros, cost.outstanding_micros))
        if len(seen) == 1:
            # An answer, with usage, that the output tool refuses: asked again.
            return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"unexpected": 5})],
                                 usage=RequestUsage(input_tokens=1_000, output_tokens=40))
        raise ModelHTTPError(status, "deepseek", body="provider_request_failed")

    resolver = make_resolver(
        model_factory=lambda: PrivateProviderModel(FunctionModel(provider)), meter=cost,
        date_rules=PILOT_DATES,
    )
    outcome = asyncio.run(resolver(task("taxon"), READINGS, CONTEXT, tools=FakeTools()))

    assert outcome.failure == "model_error" and outcome.answer is None
    (nothing, _), (answer, worst) = seen
    # 1,000 tokens in and 40 out at the meter's 0.20 and 0.60 per million.
    assert (nothing, answer) == (0, 224) and worst > 0 and cost.outstanding_micros == 0
    assert cost.spent_micros == answer + (0 if refused else worst)


@pytest.mark.parametrize("code", [402, 429])
def test_the_production_client_sends_a_refused_request_once_and_it_costs_nothing(monkeypatch, code):
    # The zero cost reads one HTTP error as one request (budget.MeteredModel):
    # through the gateway's real inference client, wrapped as production wraps
    # it, a 402 or a 429 reaches the transport once and nothing is sent again.
    cost = meter()
    resolver, timeouts = production_resolver(monkeypatch, status(code), cost)
    outcome = asyncio.run(resolver(task("taxon"), READINGS, CONTEXT, tools=FakeTools()))

    assert outcome.failure == "model_error" and outcome.answer is None
    assert len(timeouts) == 1
    assert (cost.spent_micros, cost.outstanding_micros, outcome.cost_micros) == (0, 0, 0)


def test_logfire_shows_each_expert_as_its_own_agent(monkeypatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(experts, "agent_instrumentation", lambda: InstrumentationSettings(
        tracer_provider=provider, include_content=False, version=5))
    script = Script(dict(outcome="label_lacks_value"), dict(outcome="label_lacks_value"))
    resolver = make_resolver(model_factory=script.model, meter=meter())

    async def both():
        await resolver(task("taxon"), READINGS, CONTEXT, tools=FakeTools())
        await resolver(task("precise_location"), READINGS, CONTEXT, tools=FakeTools())

    asyncio.run(both())

    agents = {span.attributes["gen_ai.agent.name"]: span for span in exporter.get_finished_spans()
              if span.attributes and "gen_ai.agent.name" in span.attributes}
    assert {"field_taxon", "field_precise_location"} <= set(agents)
    assert agents["field_taxon"].attributes["gen_ai.agent.description"] == (
        "Expert for Taxon. Settles it from the label readings and its approved sources.")


def test_the_briefs_have_a_place_abbreviation_looked_up_by_its_expansion():
    """No table of notations: every brief has a place abbreviation the label
    writes looked up by its expansion and named in the explanation, and the
    place rule's examples are what the letter rule decides: the expansions it
    names fit their abbreviations, the names it calls context only do not."""
    import re

    from specimen_digitization.field_research.abbreviations import fits
    from specimen_digitization.field_research.prompts import _ROOT, instructions

    assert "PLACE_NOTATIONS" not in (_ROOT / "common.txt").read_text(encoding="utf-8")
    for key in FIELD_TOOLS:
        [line] = [line for line in instructions(key).splitlines() if line.startswith("- A place abbreviation")]
        assert "look up its expansion with each abbreviated word written out" in line
        assert '"Davao Province"' in line and "name in your explanation the abbreviation you expanded" in line
    # The unit word written out, where the label abbreviates it (105526326's "Davao, Prov."),
    # its examples patterns as #299's briefs give them.
    province = instructions("province_state")
    assert 'about the unit written out ("<Name> Province, <Country>")' in province
    assert "the bare name may find only the town or several units" in province
    assert 'search with the unit word written out ("<County> County")' in instructions("county")
    [rule] = [line for line in instructions("country").splitlines() if "whose words its letters fit in order" in line]
    accepted, context = rule.split("when the literal is an abbreviation", 1)[1].split("A lookup of any other name", 1)
    expansions = re.findall(r'"([^"]+)" for "([^"]+)"', accepted)
    assert expansions == [("Philippine Islands", "P.I."), ("New South Wales", "N.S.W."),
                          ("Davao Province", "Davao, Prov.")]
    assert all(fits(abbreviation, expansion) for expansion, abbreviation in expansions)
    others = re.findall(r'"([^"]+)" for "([^"]+)"', context)
    assert ("Philippines", "P.I.") in others
    assert not any(fits(written, name) for name, written in others)


UNREACHABLE_LINE = (
    "- If a source cannot be reached (an error status and no evidence_id), decide with the sources that "
    "answered when they settle the field under these rules, and say in the explanation which source did "
    "not answer.")


def test_every_place_brief_has_its_expert_decide_with_the_sources_that_answered():
    """One unreachable source does not void a field (experts.make_resolver):
    every brief whose expert may ask Getty TGN says so, once."""
    from specimen_digitization.field_research.prompts import instructions

    places = [key for key, tools in FIELD_TOOLS.items() if "tgn" in tools]
    assert places == ["country", "province_state", "county", "city", "precise_location"]
    for key in FIELD_TOOLS:
        lines = instructions(key).splitlines()
        assert lines.count(UNREACHABLE_LINE) == (1 if key in places else 0), key


def test_the_briefs_range_and_unit_lines_are_the_tables():
    """The shared brief's range and elevation-unit lines are rendered from the
    tables the range and unit rules read (written.RANGE_WORDS, RANGE_SIGNS,
    ELEVATION_UNITS), in ASCII: every range word of every language, folded,
    and every unit spelling shown is one the rule reads."""
    from specimen_digitization.field_research import written
    from specimen_digitization.field_research.prompts import _ROOT, instructions

    common = (_ROOT / "common.txt").read_text(encoding="utf-8")
    assert common.count(written.RANGE_MARKER) == 1 and common.count(written.UNIT_MARKER) == 1
    for key in FIELD_TOOLS:
        lines = instructions(key).splitlines()
        assert written.range_line() in lines and written.unit_line() in lines
        assert written.RANGE_MARKER not in lines and written.UNIT_MARKER not in lines
    line = written.range_line()
    assert all(f'"{written.fold(word)}"' in line for words in written.RANGE_WORDS.values() for word in words)
    assert all(f'"{sign}"' in line for sign in written.RANGE_SIGNS)
    for unit, shown in written.SHOWN_UNITS.items():
        for spelling in shown:
            assert written.UNIT_OF[written._bare(spelling.replace(" ", ""))] == unit, spelling
            assert f'"{spelling}"' in written.unit_line()


def test_the_taxon_brief_has_a_doubtful_or_distant_genus_looked_up_alone():
    """B4 of #289's fifth review: the brief no longer withholds the lookup
    for a genus in doubt, whatever its qualifier's spelling, and has every
    genus a label writes looked up before a morphocode stands alone, so that
    the GBIF guard (step._gbif_asked_another_name) sees it."""
    from specimen_digitization.field_research.prompts import instructions

    lines = instructions("taxon").splitlines()
    assert not [line for line in lines if "make no lookup" in line]
    [doubt] = [line for line in lines if "is in doubt" in line]
    assert "any spelling" in doubt and '"?"' in doubt
    assert all(f'"{qualifier}"' in doubt for qualifier in ("cf.", "cfr.", "c.f.", "aff.", "nr.", "conf.", "poss."))
    [alone] = [line for line in lines if line.startswith("- Still look up a doubtful genus alone")]
    assert "no qualifier and no epithet" in alone and "sources_cannot_resolve, whatever GBIF says" in alone
    [morphocode] = [line for line in lines if line.startswith("- Before you answer for a morphocode")]
    assert "look up alone any genus that any label writes anywhere" in morphocode
    assert "another label, with a qualifier or without" in morphocode
    assert "Only when no label writes a genus does the morphocode stand alone" in morphocode


def test_every_field_has_a_brief():
    from specimen_digitization.field_research.prompts import FIELD_LABELS, instructions

    assert set(FIELD_LABELS) == set(FIELD_TOOLS)
    from specimen_digitization.ontology import render

    for key, label in FIELD_LABELS.items():
        text = instructions(key)
        assert f"Field: {label} ({key})" in text
        # The shared rules and the brief are ASCII; the ontology's text writes the sex marks.
        assert text.replace(render(brief=True).strip(), "").isascii()
        brief = text.split(f"Field: {label} ({key})", 1)[1]
        assert len(brief.splitlines()) <= 25


# The checks on an answer, one rule at a time.

def expert(key: str, answers=()) -> experts._Expert:
    tools = FakeTools()
    made = experts._Expert(task(key), READINGS, tools, PILOT_DATES)
    for answer in answers:
        made.calls.append(experts._Call(answer.source_id, answer.query, answer.status, answer))
    return made


def answer(**fields) -> FieldAnswer:
    fields.setdefault("explanation", "Because.")
    return FieldAnswer(**fields)


@pytest.mark.parametrize(("key", "given", "says"), [
    ("identified_by_irn", dict(outcome="resolved"), "can never be resolved"),
    ("identified_by_irn", dict(outcome="sources_cannot_resolve", literal="F. G. Werner"),
     "Leave literal, value and authority_id empty"),
    ("precise_location", dict(outcome="resolved", literal="Mindanao, Davao", reading_names=["1A"],
                              authority_id="gbif:1234", source_evidence_ids=["ev-gbif-1"]),
     "verbatim locality text"),
    ("precise_location", dict(outcome="resolved", literal="Mindanao, Davao", reading_names=["1A"],
                              value="Davao City"), "verbatim locality text"),
    ("taxon", dict(outcome="resolved", literal="Epipsocus sp. 1", reading_names=["1A"]),
     "GBIF answer with status success"),
    ("elevation_from_m", dict(outcome="resolved", literal="1500", reading_names=["2A"]),
     "elevation_unit_conflict"),
    ("collectors", dict(outcome="resolved", literal="F. G. Werner", reading_names=["3A"]),
     "no reading named '3A'"),
    ("collectors", dict(outcome="resolved", literal="F. G. Werner", reading_names=[]),
     "reading_names"),
    ("collectors", dict(outcome="sources_cannot_resolve", source_evidence_ids=["ev-made-up"]),
     "'ev-made-up' is not the evidence_id"),
    ("collectors", dict(outcome="sources_cannot_resolve", explanation="x" * 601), "600"),
    ("collectors", dict(outcome="sources_cannot_resolve", explanation="  "), "explanation"),
    ("collectors", dict(outcome="several_possibilities", options=["F. G. Werner"]), "two"),
    ("taxon", dict(outcome="resolved", literal="Epipsocus sp. 1", reading_names=["1A"],
                   authority_id="gbif:9999", source_evidence_ids=["ev-gbif-1"]), "authority_id"),
])
def test_answers_that_break_a_rule_are_sent_back(key, given, says):
    made = expert(key, [GBIF_SUCCESS])

    with pytest.raises(ModelRetry, match=says.replace("(", r"\(")):
        made.validate(answer(**given))


# Readers that disagree (G19, G20, G27; the review's B1).

DISAGREEING = with_units((
    Reading("1A", "region-1", "obs-1a", "raw_reading", "Chimaltenago, Guat.\nleg. J. Smith"),
    Reading("1B", "region-1", "obs-1b", "raw_reading", "Chimaltenango, Guat.\nleg. J. Smyth"),
))


def disagreeing(key: str, literals, answers=()) -> experts._Expert:
    """An expert whose organiser left the field ambiguous between two raw readers."""
    field = FieldTask(key=key, mandatory=True, current=FieldValue(state=ValueState.AMBIGUOUS),
                      candidates=tuple(Candidate(name, literal, literal, f"ev-{name}")
                                       for name, literal in literals), tools=FIELD_TOOLS[key])
    made = experts._Expert(field, DISAGREEING, FakeTools(), PILOT_DATES)
    for found in answers:
        made.calls.append(experts._Call(found.source_id, found.query, found.status, found))
    return made


def place(name: str, evidence_id: str) -> SourceAnswer:
    """Getty TGN's answer for `name`: one department of Guatemala of that name."""
    department = "departments (political divisions), first level subdivisions (political entities)"
    return SourceAnswer("tgn", name, LookupStatus.SUCCESS,
                        (SourceCandidate(name, f"tgn:{name}", department, "in Guatemala",
                                         (PlaceRef("Guatemala", "tgn:7005493"),)),),
                        Evidence(id=evidence_id, kind="authority", source="tgn",
                                 locator=f"tgn:{name}", excerpt=name), note="match")


def town(name: str, evidence_id: str) -> SourceAnswer:
    """GEOLocate's answer for a city `name` in Guatemala."""
    return SourceAnswer("geolocate", f"{name}, Guatemala", LookupStatus.SUCCESS,
                        (SourceCandidate(name, f"geolocate:{name}", None, "GEOLocate matched in Guatemala",
                                         (PlaceRef("Guatemala"),)),),
                        Evidence(id=evidence_id, kind="authority", source="geolocate",
                                 locator=f"geolocate:{name}", excerpt=name), note="match")


def test_a_pick_between_readers_with_no_source_is_sent_back():
    made = disagreeing("collectors", [("1A", "J. Smith"), ("1B", "J. Smyth")])

    with pytest.raises(ModelRetry, match="does not settle one reader.s text"):
        made.validate(answer(outcome="resolved", literal="J. Smith", reading_names=["1A"]))


def nothing(name: str, evidence_id: str, status=LookupStatus.NO_MATCH) -> SourceAnswer:
    """Getty TGN asked about `name`: no match, captured (or, with another
    status and no evidence, not captured)."""
    stored = None if status != LookupStatus.NO_MATCH else Evidence(
        id=evidence_id, kind="lookup", source="tgn", locator=None, excerpt="Getty TGN: no match")
    return SourceAnswer("tgn", name, status, (), stored, note=str(status))


@pytest.mark.parametrize(("answers", "cited", "says"), [
    # G27's example with no lookup at all.
    ((), [], "does not settle one reader.s text"),
    # Getty TGN confirms 1B's text, and finds nothing for 1A's (G20).
    ((place("Chimaltenango", "ev-b"), nothing("Chimaltenago", "ev-a")), ["ev-b"], None),
    # 1A's text was never asked about: a missing lookup is not a no-match (the second review's B1).
    ((place("Chimaltenango", "ev-b"),), ["ev-b"], "does not settle one reader.s text"),
    # A timeout is not a no-match either.
    ((place("Chimaltenango", "ev-b"), nothing("Chimaltenago", "ev-a", LookupStatus.TIMEOUT)), ["ev-b"],
     "does not settle one reader.s text"),
    # A success answer about 1A's text, whatever it names, is not "found nothing".
    ((place("Chimaltenango", "ev-b"), nothing("Chimaltenago", "ev-a"),
      SourceAnswer("geolocate", "Chimaltenago, Guatemala", LookupStatus.SUCCESS,
                   (SourceCandidate("Chimaltenango", "geolocate:Chimaltenango"),),
                   Evidence(id="ev-c", kind="authority", source="geolocate", locator="geolocate:Chimaltenango",
                            excerpt="Chimaltenango"))), ["ev-b"], "does not settle one reader.s text"),
    # A source confirms each reader's text: nothing decides between them.
    ((place("Chimaltenango", "ev-b"), place("Chimaltenago", "ev-a")), ["ev-b"],
     "does not settle one reader.s text"),
    # The confirming answer must be cited.
    ((place("Chimaltenango", "ev-b"), nothing("Chimaltenago", "ev-a")), [], "Cite the evidence_id"),
])
def test_a_place_the_readers_disagree_on_settles_only_on_a_source_confirming_one_reader(answers, cited, says):
    made = disagreeing("province_state", [("1A", "Chimaltenago"), ("1B", "Chimaltenango")], answers)
    given = answer(outcome="resolved", literal="Chimaltenango", reading_names=["1B"],
                   source_evidence_ids=cited, authority_id="tgn:Chimaltenango" if cited else None)

    if says is None:
        assert made.validate(given).literal == "Chimaltenango"
        return
    with pytest.raises(ModelRetry, match=says):
        made.validate(given)


def test_readers_that_differ_disagree_whatever_state_the_organiser_gave_the_field():
    """The organiser left the city supported on 1A's text, yet 1B writes
    another: only GEOLocate's answer for 1A's text is not enough (B1)."""
    readings = with_units((Reading("1A", "region-1", "obs-1a", "raw_reading", "San Pedro, Guat."),
                Reading("1B", "region-1", "obs-1b", "raw_reading", "San Pablo, Guat.")))
    field = task("city", current=FieldValue(state=ValueState.SUPPORTED, literal="San Pedro"),
                 candidates=offered(("1A", "San Pedro"), ("1B", "San Pablo")))
    made = experts._Expert(field, readings, FakeTools(), PILOT_DATES)
    made.calls.append(experts._Call("geolocate", SAN_PEDRO.query, SAN_PEDRO.status, SAN_PEDRO))
    given = answer(outcome="resolved", literal="San Pedro", reading_names=["1A"], authority_id="geolocate:1",
                   source_evidence_ids=["ev-town"])

    with pytest.raises(ModelRetry, match="does not settle one reader.s text"):
        made.validate(given)
    # Once TGN finds nothing for 1B's text, GEOLocate's answer settles it (G20).
    missing = nothing("San Pablo", "ev-none")
    made.calls.append(experts._Call("tgn", missing.query, missing.status, missing))
    assert made.validate(given).literal == "San Pedro"


YEPOCAPA = SourceAnswer("geolocate", "Yepocapa, Chimaltenango, Guatemala", LookupStatus.SUCCESS,
                        (SourceCandidate("Yepocapa", "geolocate:76853dedbc6ff5ce"),),
                        Evidence(id="ev-yepocapa", kind="authority", source="geolocate",
                                 locator="geolocate:76853dedbc6ff5ce", excerpt="Yepocapa"), note="match")


def test_a_place_text_was_looked_up_whatever_punctuation_the_label_writes_after_it():
    """The literal stays "Yepocapa," as written; the lookup of "Yepocapa" is
    about it. A near spelling is not."""
    literal = collapse("Yepocapa,")
    assert agreement.about(YEPOCAPA, literal) and agreement.about(nothing("Yepocapa", "ev-n"), literal)
    assert agreement.about(nothing("Yepocapa;", "ev-n"), collapse("Yepocapa"))
    assert not agreement.about(nothing("Yepocapo", "ev-n"), literal)
    assert not agreement.about(nothing("Yepocapa", "ev-n"), collapse("Yepocapa, Guat."))
    # Only the name before the first comma is searched (the third review's N2).
    assert agreement.about(nothing("San Pedro, Sacatepequez", "ev-n"), "San Pedro")
    assert not agreement.about(nothing("San Pedro, Sacatepequez", "ev-n"), "San Pedro Sacatepequez")


def test_readers_that_differ_on_a_town_written_with_a_comma_settle_on_its_lookup():
    """1A writes "Yepocapa," and 1B "Yepocapo,": GEOLocate confirms Yepocapa
    and Getty TGN finds nothing for Yepocapo (G20), so 1A's text settles,
    with GEOLocate's name as the value."""
    readings = with_units((Reading("1A", "region-1", "obs-1a", "raw_reading", "Mun. Yepocapa, Chimaltenango"),
                Reading("1B", "region-1", "obs-1b", "raw_reading", "Mun. Yepocapo, Chimaltenango")))
    field = task("city", current=FieldValue(state=ValueState.AMBIGUOUS),
                 candidates=offered(("1A", "Yepocapa,"), ("1B", "Yepocapo,")))
    made = experts._Expert(field, readings, FakeTools(), PILOT_DATES)
    for found in (YEPOCAPA, nothing("Yepocapo", "ev-none")):
        made.calls.append(experts._Call(found.source_id, found.query, found.status, found))
    given = answer(outcome="resolved", literal="Yepocapa,", reading_names=["1A"], value="Yepocapa",
                   authority_id="geolocate:76853dedbc6ff5ce", source_evidence_ids=["ev-yepocapa"])

    accepted = made.validate(given)

    assert (accepted.literal, accepted.value) == ("Yepocapa,", "Yepocapa")


@pytest.mark.parametrize(("key", "authority", "says"), [
    # The third review's N4: one GEOLocate answer confirms both readers' texts as one town.
    ("city", "geolocate:76853dedbc6ff5ce", None),
    # Another candidate than the town both texts are confirmed as: a municipality TGN gives.
    ("city", "tgn:yepocapa-municipality", "which a source confirms as the same place"),
    # Only a place: the same lookup settles no collectors between readers that differ.
    ("collectors", None, "does not settle one reader.s text"),
])
def test_readers_whose_texts_match_the_place_confirming_both_by_its_comparison_key_settle_on_it(key, authority, says):
    readings = with_units((Reading("1A", "region-1", "obs-1a", "raw_reading", "Mun. Yepocapa, Chimaltenango"),
                Reading("1B", "region-1", "obs-1b", "raw_reading", "Mun. Yepocapa Chimaltenango")))
    field = task(key, current=FieldValue(state=ValueState.AMBIGUOUS),
                 candidates=offered(("1A", "Yepocapa,"), ("1B", "Yepocapa")))
    made = experts._Expert(field, readings, FakeTools(), PILOT_DATES)
    municipality = tgn("Yepocapa", "ev-municipality", ("Yepocapa", "tgn:yepocapa-municipality",
                                                       "second level subdivisions (political entities)"))
    if key == "city":
        for found in (YEPOCAPA, municipality):
            made.calls.append(experts._Call(found.source_id, found.query, found.status, found))
    cited = {"geolocate:76853dedbc6ff5ce": ["ev-yepocapa"], "tgn:yepocapa-municipality": ["ev-municipality"]}
    given = answer(outcome="resolved", literal="Yepocapa", reading_names=["1B"], authority_id=authority,
                   source_evidence_ids=cited.get(authority, []))

    if says is None:
        assert made.validate(given).literal == "Yepocapa"
        found = agreement.labels(field, readings, [YEPOCAPA])
        assert [label.settled for label in found.values()] == [frozenset({"Yepocapa,", "Yepocapa"})]
        return
    with pytest.raises(ModelRetry, match=says):
        made.validate(given)


def test_a_taxons_readers_are_never_one_candidate_through_one_gbif_usage():
    """Only a place's texts that a source confirms as one place are one candidate (the rule's
    point 1): GBIF confirming both readers' taxon texts as one usage does not merge them. The
    text both readers write (1B inside its longer name) is backed by readers agreeing alone, so
    it settles marked; 1B's longer name has no backing (the rule's points 3 and 4)."""
    readings = with_units((Reading("1A", "region-1", "obs-1a", "raw_reading", "Danaus plexippus"),
                Reading("1B", "region-1", "obs-1b", "raw_reading", "Danaus plexippus (Linnaeus, 1758)")))
    field = task("taxon", current=FieldValue(state=ValueState.AMBIGUOUS), candidates=offered(
        ("1A", "Danaus plexippus"), ("1B", "Danaus plexippus (Linnaeus, 1758)")))
    with_author = SourceAnswer("gbif", "Danaus plexippus (Linnaeus, 1758)", LookupStatus.SUCCESS,
                               DANAUS.candidates, DANAUS.evidence.model_copy(update={"id": "ev-author"}))
    [label] = agreement.labels(field, readings, [DANAUS, with_author]).values()
    assert (label.settled, label.cleared, label.why) == (frozenset({"Danaus plexippus"}), False, agreement.TEXT_ONLY)
    assert sorted((sorted(c.texts), sorted(c.backings)) for c in label.candidates) == [
        (["Danaus plexippus"], [agreement.TEXT]), (["Danaus plexippus (Linnaeus, 1758)"], [])]


SACATEPEQUEZ = "Sacatep" + chr(0xE9) + "quez"  # As GEOLocate writes it.
TWO_LABELS = with_units((
    Reading("1A", "region-1", "obs-1a", "raw_reading", "Chimaltenango, Guat."),
    Reading("1B", "region-1", "obs-1b", "raw_reading", "Chimaltenango, Guat."),
    Reading("2A", "region-2", "obs-2a", "raw_reading", "Sacatepequez"),
    Reading("2B", "region-2", "obs-2b", "raw_reading", "Sacatepequez"),
))


@pytest.mark.parametrize("second", [
    # Label 2 was never asked about.
    None,
    # Label 2 was asked about, and GEOLocate found only another spelling.
    SourceAnswer("geolocate", "Sacatepequez, Guatemala", LookupStatus.SUCCESS,
                 (SourceCandidate(SACATEPEQUEZ, "geolocate:" + SACATEPEQUEZ),),
                 Evidence(id="ev-2", kind="authority", source="geolocate", locator="geolocate:" + SACATEPEQUEZ,
                          excerpt=SACATEPEQUEZ), note="match"),
    # Label 2's own text confirmed, as another place.
    place("Sacatepequez", "ev-2"),
])
def test_a_field_on_two_labels_settles_only_when_both_settle_to_one_value(second):
    """G32 with the second review's B1: label 1 writes Chimaltenango, label 2
    Sacatepequez, each in both its readings."""
    field = task("province_state", current=FieldValue(state=ValueState.AMBIGUOUS),
                 candidates=offered(("1A", "Chimaltenango"), ("1B", "Chimaltenango"),
                                    ("2A", "Sacatepequez"), ("2B", "Sacatepequez")))
    first = place("Chimaltenango", "ev-1")
    received = [first] if second is None else [first, second]
    made = experts._Expert(field, TWO_LABELS, FakeTools(), PILOT_DATES)
    for found in received:
        made.calls.append(experts._Call(found.source_id, found.query, found.status, found))
    given = answer(outcome="resolved", literal="Chimaltenango", reading_names=["1A", "1B"],
                   authority_id="tgn:Chimaltenango", source_evidence_ids=["ev-1"])

    with pytest.raises(ModelRetry, match="labels write different text"):
        made.validate(given)
    refused = agreement.refusal(field, TWO_LABELS, literal="Chimaltenango", named=TWO_LABELS[:2], value=None,
                                authority_id="tgn:Chimaltenango", cited=[first], received=received)
    assert refused is not None and refused.differ and refused.reason == agreement.LABELS_DIFFER


def test_labels_that_write_one_name_differently_settle_on_one_gbif_usage():
    """G32's "same GBIF usage": label 1 writes the name, label 2 the name with
    its author; GBIF's decision for the name is the same usage for both."""
    readings = with_units((Reading("1A", "region-1", "obs-1a", "raw_reading", "Danaus plexippus"),
                Reading("1B", "region-1", "obs-1b", "raw_reading", "Danaus plexippus"),
                Reading("2A", "region-2", "obs-2a", "raw_reading", "Danaus plexippus (Linnaeus, 1758)"),
                Reading("2B", "region-2", "obs-2b", "raw_reading", "Danaus plexippus (Linnaeus, 1758)")))
    field = task("taxon", current=FieldValue(state=ValueState.AMBIGUOUS), candidates=offered(
        ("1A", "Danaus plexippus"), ("1B", "Danaus plexippus"),
        ("2A", "Danaus plexippus (Linnaeus, 1758)"), ("2B", "Danaus plexippus (Linnaeus, 1758)")))
    settles = dict(literal="Danaus plexippus", named=readings[:2], value="Danaus plexippus (Linnaeus, 1758)",
                   cited=[DANAUS], received=[DANAUS])

    assert agreement.refusal(field, readings, authority_id="5133088", **settles) is None
    # Another usage than GBIF's decision for both labels does not settle them.
    assert agreement.refusal(field, readings, authority_id="5133099", **settles).differ



@pytest.mark.parametrize(("key", "first", "second", "settles"), [
    # Two labels write different collecting dates: a conflict.
    ("date_visited_from", "3 Sept. 1946", "4 Sept. 1946", False),
    # Two labels write different countries: a conflict.
    ("country", "Mexico", "Guat.", False),
    # Two labels write one country differently, and the source confirms both texts as it.
    ("country", "Guatemala", "Guat.", True),
])
def test_two_labels_writing_one_field_differently_settle_only_through_a_source_confirming_both(
        key, first, second, settles):
    """WP 2.1's rule one_collecting_event (ontology/specimen.yaml), G32: an answer that settles the
    field on label 1's text is refused (LABELS_DIFFER) unless a source confirms each label's text as
    the same place or name. Getty TGN knows Guatemala and Mexico, each a nation."""
    readings = with_units((Reading("1A", "region-1", "obs-1a", "raw_reading", first),
                Reading("1B", "region-1", "obs-1b", "raw_reading", first),
                Reading("2A", "region-2", "obs-2a", "raw_reading", second),
                Reading("2B", "region-2", "obs-2b", "raw_reading", second)))
    field = task(key, current=FieldValue(state=ValueState.AMBIGUOUS), candidates=offered(
        ("1A", first), ("1B", first), ("2A", second), ("2B", second)))
    guatemala = tgn("Guatemala", "ev-gt", ("Guatemala", "tgn:7005493", NATION))
    mexico = tgn("Mexico", "ev-mx", ("Mexico", "tgn:7005560", NATION))
    cited = {"Guatemala": [guatemala], "Mexico": [mexico]}.get(first, [])
    refused = agreement.refusal(field, readings, literal=first, named=readings[:2], value=None,
        authority_id=cited[0].candidates[0].authority_id if cited else None, cited=cited,
        received=[guatemala, mexico] if cited else [])
    assert (refused is None) is settles
    if not settles:
        assert refused.reason == agreement.LABELS_DIFFER

# A place value settles on the one candidate at its field's level (P1). The
# kinds are as the recorded pilot answers give them.

def tgn(query: str, evidence_id: str, *places: tuple) -> SourceAnswer:
    """Getty TGN's answer: success for one place, ambiguous for several. Each
    place is (name, authority_id, kind), and its parents as (name, authority_id)
    pairs when the recording gives them."""
    status = LookupStatus.SUCCESS if len(places) == 1 else LookupStatus.AMBIGUOUS
    return SourceAnswer("tgn", query, status,
                        tuple(SourceCandidate(name, authority, kind, None,
                                              tuple(PlaceRef(*parent) for parent in (rest[0] if rest else ())))
                              for name, authority, kind, *rest in places),
                        Evidence(id=evidence_id, kind="authority", source="tgn", locator=None, excerpt=query),
                        note=str(status))


NATION, FIRST, TOWN = ("nations, commonwealths, controlled regions",
                       "departments (political divisions), agricultural land, first level subdivisions "
                       "(political entities)", "inhabited places, cities, department capitals")
PHILIPPINES = tgn("P.I.", "ev-ph", ("Philippines", "tgn:1000135", NATION),
                  ("Philippine", "tgn:7268540", "inhabited places"), ("Philippine Sea", "tgn:7016773", "seas"))
IN_GUATEMALA = (("Guatemala", "tgn:7005493"),)
CHIMALTENANGO = tgn("Chimaltenango", "ev-chim",
                    ("Chimaltenango", "tgn:1016636", TOWN, (("Chimaltenango", "tgn:1000565"), *IN_GUATEMALA)),
                    ("Chimaltenango", "tgn:1000565", FIRST, IN_GUATEMALA))
DAVAO = tgn("Davao", "ev-davao-tgn",
            ("Davao del Norte", "tgn:1001216", "provinces, first level subdivisions (political entities)"),
            ("Davao", "tgn:7668798", "special cities, first level subdivisions (political entities)"),
            ("Davao", "tgn:1084177", "inhabited places, administrative centers, cities"))


@pytest.mark.parametrize(("key", "literal", "received", "value", "authority", "settles"), [
    # "P.I.": TGN's answer is ambiguous only because it also holds places that are no nation.
    ("country", "P.I.", PHILIPPINES, "Philippines", "tgn:1000135", True),
    # The department, not the town of the same name, is the province.
    ("province_state", "Chimaltenango", CHIMALTENANGO, "Chimaltenango", "tgn:1000565", True),
    ("province_state", "Chimaltenango", CHIMALTENANGO, "Chimaltenango", "tgn:1016636", False),
    # The town, never the department, is the city.
    ("city", "Chimaltenango", CHIMALTENANGO, "Chimaltenango", "tgn:1000565", False),
    ("city", "Chimaltenango", CHIMALTENANGO, "Chimaltenango", "tgn:1016636", True),
    # Two first level subdivisions: nothing tells them apart.
    ("province_state", "Davao", DAVAO, "Davao", "tgn:7668798", False),
    ("province_state", "Davao", DAVAO, "Davao del Norte", "tgn:1001216", False),
])
def test_a_place_settles_on_the_one_candidate_at_its_fields_level(key, literal, received, value, authority,
                                                                  settles):
    readings = with_units((Reading("1A", "region-1", "obs-1a", "raw_reading", f"{literal}\nleg. J. Smith"),
                Reading("1B", "region-1", "obs-1b", "raw_reading", f"{literal}\nleg. J. Smith")))
    made = experts._Expert(task(key, candidates=offered(("1A", literal), ("1B", literal))), readings,
                           FakeTools(), PILOT_DATES)
    made.calls.append(experts._Call(received.source_id, received.query, received.status, received))
    given = answer(outcome="resolved", literal=literal, reading_names=["1A", "1B"],
                   value=None if value == literal else value, authority_id=authority,
                   source_evidence_ids=[received.evidence.id])

    if settles:
        assert made.validate(given).authority_id == authority
        return
    with pytest.raises(ModelRetry, match="exactly one candidate at this field's level"):
        made.validate(given)


@pytest.mark.parametrize(("source", "kind", "level"), [
    ("tgn", "nations, colonies, independent political entities", "country"),
    ("tgn", "provinces, first level subdivisions (political entities)", "province_state"),
    ("tgn", "inhabited places", "city"),
    ("tgn", "rivers", None),
    ("wikidata", "sovereign state, archipelagic state, country", "country"),
    ("wikidata", "former province of the Philippines, province of the Philippines", "province_state"),
    ("wikidata", "municipality of Guatemala", "city"),
    ("wikidata", "human settlement", "city"),
    ("wikidata", "government agency, historical society", None),
    ("nga", "A.PCLI", "country"),
    ("nga", "A.ADM1", "province_state"),
    ("nga", "A.ADM2", "county"),
    ("nga", "P.PPLA", "city"),
    ("nga", "H.STM", None),
])
def test_each_sources_kind_names_one_level(source, kind, level):
    found = SourceAnswer(source, "x", LookupStatus.SUCCESS, (SourceCandidate("X", f"{source}:1", kind),),
                         None)
    assert [key for key in sorted(agreement.PLACE_VALUE_FIELDS) if agreement.at_level(key, found)] == (
        [level] if level else [])


def test_readers_that_differ_settle_on_an_ambiguous_answer_with_one_candidate_at_the_level():
    """105526329's province: 2A writes Chimaltenango, 2B Chimaltenago. TGN's
    answer for Chimaltenango is ambiguous between the department and its
    town, and has nothing for Chimaltenago: the department settles it (G20)."""
    readings = with_units((Reading("2A", "region-2", "obs-2a", "raw_reading", "Chimaltenango, Guatemala"),
                Reading("2B", "region-2", "obs-2b", "raw_reading", "Chimaltenago, Guatemala")))
    field = task("province_state", current=FieldValue(state=ValueState.AMBIGUOUS),
                 candidates=offered(("2A", "Chimaltenango"), ("2B", "Chimaltenago")))
    made = experts._Expert(field, readings, FakeTools(), PILOT_DATES)
    for found in (CHIMALTENANGO, nothing("Chimaltenago", "ev-none")):
        made.calls.append(experts._Call(found.source_id, found.query, found.status, found))
    given = answer(outcome="resolved", literal="Chimaltenango", reading_names=["2A"], authority_id="tgn:1000565",
                   source_evidence_ids=["ev-chim"])

    assert made.validate(given).authority_id == "tgn:1000565"
    # As a city, the same answer's one inhabited place is the town.
    assert agreement.identities([CHIMALTENANGO], "Chimaltenango", "city") == {"tgn:1016636"}


ESCUINTLA = tgn("Escuintla", "ev-esc", ("Escuintla", "tgn:1000566", FIRST, IN_GUATEMALA))
PHILIPPINES_BY_NAME = tgn("Philippines", "ev-ph-name", ("Philippines", "tgn:1000135", NATION),
                          ("Philippine", "tgn:7268540", "inhabited places"))
PHILIPPINE_ISLANDS = tgn("Philippine Islands", "ev-pi", ("Philippine Islands", "tgn:2578581", "ridges (landforms)"),
                         ("Philippines", "tgn:1000135", NATION), ("Philippine Sea", "tgn:7016773", "seas"))


@pytest.mark.parametrize(("key", "literal", "received", "value", "authority", "settles"), [
    # The lookup was asked the label's text, case and punctuation aside.
    ("province_state", "chimaltenango,", CHIMALTENANGO, "Chimaltenango", "tgn:1000565", True),
    ("country", "P.I.", PHILIPPINES, "Philippines", "tgn:1000135", True),
    # The candidate's own name, one letter from the label's text: the one-letter half of
    # G34, which the expert accepts; the step settles it only on the rest of G34
    # (test_a_place_fits_the_other_place_fields_its_reading_writes).
    ("province_state", "Chimaltenago", CHIMALTENANGO, "Chimaltenango", "tgn:1000565", True),
    # Two letters from it.
    ("province_state", "Chimaltango", CHIMALTENANGO, "Chimaltenango", "tgn:1000565", False),
    # A lookup that has nothing to do with what the label writes.
    ("province_state", "Chimaltenago", ESCUINTLA, "Escuintla", "tgn:1000566", False),
    # "P.I." read as the Philippines: the query is neither the label's text, nor a name its
    # letters spell ("P" and "I" are two groups, "Philippines" one word), nor one letter from it.
    ("country", "P.I.", PHILIPPINES_BY_NAME, "Philippines", "tgn:1000135", False),
    # An expansion of "P.I." by the letter rule (P4): "P" Philippine, "I" Islands.
    ("country", "P.I.", PHILIPPINE_ISLANDS, "Philippines", "tgn:1000135", True),
    # Another abbreviation of it, which the fixed table never held.
    ("country", "Phil. Is.", PHILIPPINE_ISLANDS, "Philippines", "tgn:1000135", True),
    # Not written as an abbreviation: "Philippine" is a word, not "P.I." shortened.
    ("country", "Philippine", PHILIPPINE_ISLANDS, "Philippines", "tgn:1000135", False),
])
def test_a_place_settles_only_on_a_lookup_of_the_labels_own_text(key, literal, received, value, authority,
                                                                  settles):
    # A province is written beside its country, which its department lies in.
    text = f"{literal}, Guatemala\nleg. J. Smith" if key == "province_state" else f"{literal}\nleg. J. Smith"
    readings = with_units((Reading("1A", "region-1", "obs-1a", "decided_transcript", text),
                Reading("1B", "region-1", "obs-1b", "raw_reading", text)))
    made = experts._Expert(task(key, candidates=offered(("1A", literal), ("1B", literal))), readings,
                           FakeTools(), PILOT_DATES)
    made.calls.append(experts._Call(received.source_id, received.query, received.status, received))
    given = answer(outcome="resolved", literal=literal, reading_names=["1A"], value=value,
                   authority_id=authority, source_evidence_ids=[received.evidence.id])

    if settles:
        assert made.validate(given).literal == literal
        return
    with pytest.raises(ModelRetry, match="asked the label's own text"):
        made.validate(given)


# Abbreviations from anywhere, looked up by an expansion (P4). The answers are
# constructed in the sources' shapes (sources._place, sources._geolocate); the
# authority ids are made up.
STATE = "states (political divisions), first level subdivisions (political entities)"


def answered(source: str, query: str, evidence_id: str, name: str, kind: str | None) -> SourceAnswer:
    """`source`'s success answer for `query`: one place, `name`, of that kind."""
    authority = f"{source}:{name.casefold().replace(' ', '-')}"
    return SourceAnswer(source, query, LookupStatus.SUCCESS, (SourceCandidate(name, authority, kind),),
                        Evidence(id=evidence_id, kind="authority", source=source, locator=authority,
                                 excerpt=name), note="match")


@pytest.mark.parametrize(("key", "literal", "received", "settles"), [
    ("country", "Guat.", answered("tgn", "Guatemala", "ev-1", "Guatemala", NATION), True),
    ("province_state", "N.S.W.", answered("tgn", "New South Wales", "ev-1", "New South Wales", STATE), True),
    ("province_state", "Qld.", answered("tgn", "Queensland", "ev-1", "Queensland", STATE), True),
    ("province_state", "Edo. M\u00e9x.", answered("wikidata", "Estado de M\u00e9xico", "ev-1", "State of Mexico",
                                                  "state of Mexico"), True),
    ("province_state", "B.C.", answered("nga", "British Columbia", "ev-1", "British Columbia", "A.ADM1"), True),
    ("city", "Ft. Lauderdale", answered("geolocate", "Fort Lauderdale, Florida, United States", "ev-1",
                                        "Fort Lauderdale", None), True),
    ("city", "Sta. Cruz", answered("geolocate", "Santa Cruz, Bolivia", "ev-1", "Santa Cruz", None), True),
    # A unit word written out. Wikidata's answer for "Davao Province" is the real one
    # (2026-10-09); a search for "Davao" alone has several units at a province's level.
    ("province_state", "Davao, Prov.", answered("wikidata", "Davao Province, Philippines", "ev-1", "Davao",
                                                "former province of the Philippines, province of the Philippines"), True),
    ("province_state", "Davao\nProv.", answered("wikidata", "Davao Province, Philippines", "ev-1", "Davao",
                                                "former province of the Philippines, province of the Philippines"), True),
    ("county", "Cook Co.", answered("tgn", "Cook County", "ev-1", "Cook",
                                    "counties, second level subdivisions (political entities)"), True),
    ("province_state", "Edo. de M\u00e9xico", answered("wikidata", "Estado de M\u00e9xico", "ev-1", "State of Mexico",
                                                       "state of Mexico"), True),
    ("province_state", "Dpto. Cusco", answered("tgn", "Departamento Cusco", "ev-1", "Cusco", FIRST), True),
    # Names the letters do not spell: two groups never fit one word, and Iowa has no "l".
    ("country", "P.I.", answered("tgn", "Peru", "ev-1", "Peru", NATION), False),
    ("province_state", "Ill.", answered("tgn", "Iowa", "ev-1", "Iowa", STATE), False),
    # Not written as an abbreviation.
    ("city", "Lima", answered("geolocate", "Limassol, Cyprus", "ev-1", "Limassol", None), False),
    # Capitals with no period are initials only (the review of #295's LIMIT cases): "UK" is
    # "United Kingdom" (the step still needs another place inside it), never "Ukraine";
    # "MALI" and "IRAN" spell no country.
    ("country", "UK", answered("tgn", "United Kingdom", "ev-1", "United Kingdom", NATION), True),
    ("country", "UK", answered("tgn", "Ukraine", "ev-1", "Ukraine", NATION), False),
    ("country", "MALI", answered("tgn", "Malawi", "ev-1", "Malawi", NATION), False),
    ("country", "IRAN", answered("tgn", "Ireland", "ev-1", "Ireland", NATION), False),
])
def test_a_place_abbreviation_settles_on_a_lookup_of_an_expansion_its_letters_fit(key, literal, received, settles):
    readings = with_units((Reading("1A", "region-1", "obs-1a", "raw_reading", f"{literal}\nleg. J. Smith"),
                Reading("1B", "region-1", "obs-1b", "raw_reading", f"{literal}\nleg. J. Smith")))
    made = experts._Expert(task(key, candidates=offered(("1A", literal), ("1B", literal))), readings,
                           FakeTools(), PILOT_DATES)
    made.calls.append(experts._Call(received.source_id, received.query, received.status, received))
    [place] = received.candidates
    given = answer(outcome="resolved", literal=literal, reading_names=["1A", "1B"], value=place.name,
                   authority_id=place.authority_id, source_evidence_ids=["ev-1"])

    if settles:
        assert made.validate(given).value == place.name
        assert agreement.place_basis(made.task, literal, place.name, place.authority_id,
                                     [received]) == agreement.ABBREVIATION
        return
    with pytest.raises(ModelRetry, match="asked the label's own text"):
        made.validate(given)


@pytest.mark.parametrize(("literal", "query", "name", "kind", "basis"), [
    # A letter dropped, a period after: a near spelling (G34's one-letter half), never
    # an abbreviation (the review of #295, H1 and H3).
    ("Chimaltenago.", "Chimaltenango", "Chimaltenango", FIRST, "near_spelling"),
    ("Guatmala.", "Guatemala", "Guatemala", NATION, "near_spelling"),
    # Two letters dropped: nothing (H2).
    ("Chimaltango.", "Chimaltenango", "Chimaltenango", FIRST, None),
])
def test_a_name_with_letters_dropped_is_no_abbreviation(literal, query, name, kind, basis):
    found = answered("tgn", query, "ev-1", name, kind)
    key = "country" if kind == NATION else "province_state"
    field = task(key, candidates=offered(("1A", literal)))
    assert agreement.place_basis(field, literal, name, found.candidates[0].authority_id, [found]) == basis


@pytest.mark.parametrize(("query", "basis"), [
    # The unit word written out: an expansion (agreement.ABBREVIATION), though its
    # comparison key is the literal's.
    ("Davao Province, Philippines", "abbreviation"),
    # The label's own text (agreement.ASKED): the name before the comma, or the
    # literal with no more letters.
    ("Davao, Philippines", "asked"),
    ("Davao Prov., Philippines", "asked"),
])
def test_a_unit_word_written_out_is_an_expansion_and_the_labels_own_text_is_not(query, basis):
    found = answered("wikidata", query, "ev-1", "Davao", "former province of the Philippines")
    province = task("province_state", candidates=offered(("1A", "Davao, Prov.")))
    assert agreement.place_basis(province, "Davao, Prov.", "Davao", "wikidata:davao", [found]) == basis


SOUTH_AFRICA = answered("tgn", "South Africa", "ev-za", "South Africa", NATION)
# Constructed: another nation whose name "P.I." spells.
PACIFIC_ISLANDS = answered("tgn", "Pacific Islands", "ev-pac", "Pacific Islands", NATION)


@pytest.mark.parametrize(("literal", "settling", "other", "rival"), [
    # "S.A." spells both; Getty TGN finds each as a nation.
    ("S.A.", SOUTH_AFRICA, answered("tgn", "Saudi Arabia", "ev-sa", "Saudi Arabia", NATION), "Saudi Arabia"),
    # The fixed table's own "P.I.", beside another nation its letters spell.
    ("P.I.", PHILIPPINE_ISLANDS, PACIFIC_ISLANDS, "Pacific Islands"),
    # South Australia is a state: at the country's level only South Africa is found.
    ("S.A.", SOUTH_AFRICA, answered("tgn", "South Australia", "ev-sau", "South Australia", STATE), None),
    # Two expansions that find the same nation agree: the same record, or the same
    # name under another source's record (Wikidata's Philippines beside TGN's).
    ("P.I.", PHILIPPINE_ISLANDS, tgn("Philippine Is", "ev-pis", ("Philippines", "tgn:1000135", NATION)), None),
    ("P.I.", PHILIPPINE_ISLANDS, answered("wikidata", "Philippine Is.", "ev-wd", "Philippines", "country"), None),
    # A name the letters do not spell is no expansion of it.
    ("P.I.", PHILIPPINE_ISLANDS, answered("tgn", "Peru", "ev-pe", "Peru", NATION), None),
    # Nor is a lookup with nothing at the country's level, or nothing stored.
    ("P.I.", PHILIPPINE_ISLANDS, nothing("Pacific Islands", "ev-none"), None),
    ("P.I.", PHILIPPINE_ISLANDS, nothing("Pacific Islands", "", LookupStatus.PROVIDER), None),
])
def test_an_abbreviation_two_of_whose_expansions_are_found_as_different_places_settles_nothing(
        literal, settling, other, rival):
    readings = with_units((Reading("1A", "region-1", "obs-1a", "raw_reading", f"{literal}\nleg. J. Smith"),
                Reading("1B", "region-1", "obs-1b", "raw_reading", f"{literal}\nleg. J. Smith")))
    made = experts._Expert(task("country", candidates=offered(("1A", literal), ("1B", literal))), readings,
                           FakeTools(), PILOT_DATES)
    for found in (settling, other):
        made.calls.append(experts._Call(found.source_id, found.query, found.status, found))
    place = agreement.placed("country", settling)
    given = answer(outcome="resolved", literal=literal, reading_names=["1A"], value=place.name,
                   authority_id=place.authority_id, source_evidence_ids=[settling.evidence.id])

    if rival is None:
        assert made.validate(given).authority_id == place.authority_id
        return
    with pytest.raises(ModelRetry, match=f"fits both '{settling.query}' and '{rival}'"):
        made.validate(given)
    # The step's check is the same: the field is ambiguous, for a person to choose.
    refused = agreement.refusal(made.task, readings, literal=literal, named=readings[:1], value=place.name,
                                authority_id=place.authority_id, cited=[settling], received=made.received)
    assert (refused.reason, refused.differ) == (agreement.EXPANSIONS_DIFFER, True)


GEORGIA = answered("tgn", "Georgia", "ev-ge", "Georgia", NATION)


@pytest.mark.parametrize(("own", "rival"), [
    # Constructed: the source finds the label's own text "Ga." as one nation, Gabon,
    # while its expansion "Georgia" names another: the letters do not decide.
    (answered("tgn", "Ga.", "ev-ga", "Gabon", NATION), "Ga."),
    # The own text found as the same nation (by name, under another record) agrees.
    (answered("wikidata", "Ga.", "ev-ga", "Georgia", "sovereign state"), None),
    # Several nations, or none, at the level for the own text: it named no one place.
    (tgn("Ga.", "ev-ga", ("Gabon", "tgn:gabon", NATION), ("Gambia", "tgn:gambia", NATION)), None),
    (answered("tgn", "Ga.", "ev-ga", "Ga River", "rivers"), None),
])
def test_the_labels_own_text_found_as_another_place_is_a_rival(own, rival):
    """The review of #295: rival_expansion no longer leaves the label's own
    text out. Its answer counts when it has exactly one candidate at the
    field's level, another place than the expansion's."""
    readings = with_units((Reading("1A", "region-1", "obs-1a", "raw_reading", "Ga.\nleg. J. Smith"),))
    made = experts._Expert(task("country", candidates=offered(("1A", "Ga."))), readings, FakeTools(), PILOT_DATES)
    for found in (GEORGIA, own):
        made.calls.append(experts._Call(found.source_id, found.query, found.status, found))
    [place] = GEORGIA.candidates
    given = answer(outcome="resolved", literal="Ga.", reading_names=["1A"], value=place.name,
                   authority_id=place.authority_id, source_evidence_ids=["ev-ge"])

    if rival is None:
        assert made.validate(given).authority_id == place.authority_id
        return
    with pytest.raises(ModelRetry, match="found the label's own text 'Ga.' as another place"):
        made.validate(given)
    refused = agreement.refusal(made.task, readings, literal="Ga.", named=readings, value=place.name,
                                authority_id=place.authority_id, cited=[GEORGIA], received=made.received)
    assert (refused.reason, refused.differ) == (agreement.EXPANSIONS_DIFFER, True)


GUATEMALA = agreement.PlaceField(("Guatemala",), "tgn:7005493")
PHILIPPINES_SETTLED = agreement.PlaceField(("P.I.", "Philippines"), "tgn:1000135")


@pytest.mark.parametrize(("key", "candidate", "basis", "written", "settled", "reason"), [
    # The department, asked or one letter off, on a reading whose one other place field is
    # its country (G34's whole condition).
    ("province_state", CHIMALTENANGO.candidates[1], agreement.ASKED, {"country": GUATEMALA},
     {"country": GUATEMALA}, None),
    ("province_state", CHIMALTENANGO.candidates[1], agreement.NEAR_SPELLING, {"country": GUATEMALA},
     {"country": GUATEMALA}, None),
    # The reading also writes a city, below the province: a place's parents are only larger
    # places, so the city is not checked (105526330's province).
    ("province_state", CHIMALTENANGO.candidates[1], agreement.NEAR_SPELLING,
     {"country": GUATEMALA, "city": agreement.PlaceField(("Yepocapa",))}, {"country": GUATEMALA},
     None),
    # No other place field at all (this file's earlier case): no country settled for it.
    ("province_state", CHIMALTENANGO.candidates[1], agreement.NEAR_SPELLING, {}, {}, agreement.NO_COUNTRY),
    # A country one letter off has no larger place field to confirm it.
    ("country", tgn("Guatemala", "ev-gt", ("Guatemala", "tgn:7005493", NATION, IN_GUATEMALA)).candidates[0],
     agreement.NEAR_SPELLING, {}, {}, agreement.NEAR_UNFIT),
    # A Philippine label's country.
    ("province_state", CHIMALTENANGO.candidates[1], agreement.ASKED, {"country": PHILIPPINES_SETTLED},
     {"country": PHILIPPINES_SETTLED}, agreement.NOT_IN_COUNTRY),
    # TGN names a Philippine place's country "Pilipinas", by the record of the nation it
    # calls "Philippines" when searched.
    ("province_state", tgn("Davao", "ev-dv", ("Davao", "tgn:7668798", FIRST, (("Pilipinas", "tgn:1000135"),)))
     .candidates[0], agreement.ASKED, {"country": PHILIPPINES_SETTLED}, {"country": PHILIPPINES_SETTLED}, None),
    # The town lies in its department: a city settled inside the province settled for it.
    ("city", CHIMALTENANGO.candidates[0], agreement.ASKED, {"country": GUATEMALA},
     {"country": GUATEMALA, "province_state": agreement.PlaceField(("Chimaltenango",), "tgn:1000565")}, None),
    ("city", CHIMALTENANGO.candidates[0], agreement.ASKED, {"country": GUATEMALA},
     {"country": GUATEMALA, "province_state": agreement.PlaceField(("Escuintla",), "tgn:1000566")},
     agreement.NOT_IN_PROVINCE),
    # No parents, no settling.
    ("city", SourceCandidate("Yepocapa", "geolocate:1"), agreement.ASKED, {"country": GUATEMALA},
     {"country": GUATEMALA}, agreement.NO_PARENTS),
], ids=["asked", "near-spelling", "near-spelling-with-a-city", "near-spelling-alone", "country-near-spelling",
        "another-country", "by-record", "town-in-province", "town-in-another-province", "no-parents"])
def test_a_place_fits_the_other_place_fields_its_reading_writes(key, candidate, basis, written, settled, reason):
    refused = agreement.parents_refusal(key, candidate, basis, written=written, settled=settled)
    assert (refused.reason if refused else None) == reason


def test_readers_that_differ_in_lower_case_settle_on_the_lookup_of_their_name():
    """105526328's province: 3A writes "chimaltenango,", 3B "chimaltenago,",
    no reading decided. TGN, asked "Chimaltenango", has the department and its
    town, and nothing for "Chimaltenago": 3A's text settles (G20), case and
    the comma aside."""
    readings = with_units((Reading("3A", "region-3", "obs-3a", "raw_reading", "Mun. Yepocapa, chimaltenango,"),
                Reading("3B", "region-3", "obs-3b", "raw_reading", "Mun. Yepocapa, chimaltenago,")))
    field = task("province_state", current=FieldValue(state=ValueState.AMBIGUOUS),
                 candidates=offered(("3A", "chimaltenango,"), ("3B", "chimaltenago,")))
    made = experts._Expert(field, readings, FakeTools(), PILOT_DATES)
    for found in (CHIMALTENANGO, nothing("Chimaltenago", "ev-none")):
        made.calls.append(experts._Call(found.source_id, found.query, found.status, found))
    given = answer(outcome="resolved", literal="chimaltenango,", reading_names=["3A"], value="Chimaltenango",
                   authority_id="tgn:1000565", source_evidence_ids=["ev-chim"])

    assert made.validate(given).value == "Chimaltenango"


def test_a_source_that_confirms_one_reader_exactly_settles_on_its_text_where_the_image_names_neither():
    """105526330's province: 2A writes "Chimaltenago", its other reader "Chimaltenango", and TGN
    knows only the second and has nothing for the first. The two texts one letter apart are one
    candidate (the rule's point 1); the image names neither, so its literal is the text the
    source confirmed exactly, cleared: 2A's spelling is sent back for it."""
    readings = with_units((Reading("2A", "region-2", "obs-2a", "decided_transcript", "Chimaltenago, Guatemala"),
                Reading("2B", "region-2", "obs-2b", "raw_reading", "Chimaltenango, Guatemala")))
    field = task("province_state", current=FieldValue(state=ValueState.SUPPORTED, literal="Chimaltenago"),
                 candidates=offered(("2A", "Chimaltenago"), ("2B", "Chimaltenango")))
    made = experts._Expert(field, readings, FakeTools(), PILOT_DATES)
    for found in (CHIMALTENANGO, nothing("Chimaltenago", "ev-none")):
        made.calls.append(experts._Call(found.source_id, found.query, found.status, found))
    sourced = dict(authority_id="tgn:1000565", source_evidence_ids=["ev-chim"])

    kept = made.validate(answer(outcome="resolved", literal="Chimaltenango", reading_names=["2B"], **sourced))
    assert (kept.literal, kept.reading_names) == ("Chimaltenango", ["2B"])
    with pytest.raises(ModelRetry, match="The labels settle on the reader's text 'Chimaltenango'"):
        made.validate(answer(outcome="resolved", literal="Chimaltenago", reading_names=["2A"],
                             value="Chimaltenango", **sourced))
    [label] = agreement.labels(field, readings, [CHIMALTENANGO, nothing("Chimaltenago", "ev-none")]).values()
    assert (label.settled, label.basis, label.cleared) == (frozenset({"Chimaltenango"}), agreement.BY_SOURCE, True)
    # Not asked about 2A's text, TGN rules nothing out: no text has a SOURCE backing (the rule's
    # point 3) and the image names neither, so the label does not settle (point 6).
    unasked = experts._Expert(field, readings, FakeTools(), PILOT_DATES)
    unasked.calls.append(experts._Call(CHIMALTENANGO.source_id, CHIMALTENANGO.query, CHIMALTENANGO.status,
                                       CHIMALTENANGO))
    with pytest.raises(ModelRetry, match="does not settle one reader's text"):
        unasked.validate(answer(outcome="resolved", literal="Chimaltenago", reading_names=["2A"],
                                value="Chimaltenango", **sourced))
    assert agreement.place_basis(field, "Chimaltenago", "Chimaltenango", "tgn:1000565",
                                 [CHIMALTENANGO]) == agreement.NEAR_SPELLING


def test_a_place_resolves_only_on_a_place_sources_candidate():
    made = expert("city", [town("Davao", "ev-davao")])

    with pytest.raises(ModelRetry, match="Cite the evidence_id of the source answer that confirms 'Davao'"):
        made.validate(answer(outcome="resolved", literal="Davao", reading_names=["1A"]))
    accepted = made.validate(answer(outcome="resolved", literal="Davao", reading_names=["1A"],
                                    authority_id="geolocate:Davao", source_evidence_ids=["ev-davao"]))
    assert accepted.authority_id == "geolocate:Davao"


def test_readers_that_agree_take_the_first_readers_spelling():
    """1A writes "F. G. Werner"; reader 1B writes "F.G. Werner". Spacing aside they agree, on
    the first reader's spelling (agreement._spelled)."""
    made = expert("collectors")

    with pytest.raises(ModelRetry, match="the evidence settles on 'F. G. Werner'"):
        made.validate(answer(outcome="resolved", literal="F.G. Werner", reading_names=["1B"]))
    assert made.validate(answer(outcome="resolved", literal="F. G. Werner",
                                reading_names=["1A"])).literal == "F. G. Werner"


def test_a_resolved_elevation_in_its_own_unit_is_accepted():
    made = experts._Expert(task("elevation_from_ft"), AGREED_LABEL_2, FakeTools(), PILOT_DATES)

    accepted = made.validate(answer(outcome="resolved", literal="1500", reading_names=["2a"]))

    assert accepted.reading_names == ["2A"]


# -- dates split over lines, and ranges (the pilot's 105526330) ----------------------------------

SPLIT_READINGS = with_units((
    Reading("1A", "region-1", "obs-1a", "decided_transcript",
            "IV-29-68-2\nYepocapa,4800 ft.\nChimaltenago\nGuatemala,IV-25\n1948, R.D. Mitchell"),
    Reading("1B", "region-1", "obs-1b", "raw_reading",
            "IV-29-68-a\nYepocapa, 4800 ft.\nChimaltenango\nGuatemala, IV-25\n1948, R.D. Mitchell"),
))
RANGE_READINGS = with_units((
    Reading("1A", "region-1", "obs-1a", "decided_transcript", "Davao\n3-5.IX.1946\nH. Hoogstraal"),
    Reading("1B", "region-1", "obs-1b", "raw_reading", "Davao\n3-5.IX.1946\nH. Hoogstraal"),
))


def resolve_date_on(readings, script, key, literal):
    field = task(key, candidates=offered(("1A", literal), ("1B", literal)))
    resolver = make_resolver(model_factory=script.model, meter=meter(), date_rules=PILOT_DATES)
    return asyncio.run(resolver(field, readings, CONTEXT, tools=FakeTools()))


def test_the_pilots_split_date_resolves_on_the_whole_literal_the_check_read():
    # Before: parse_date("IV-25\n1948") was no_match and the field ran out of attempts.
    script = Script(
        call("parse_date", literal="IV-25\n1948"),
        dict(outcome="resolved", literal="IV-25\n1948", reading_names=["1A", "1B"], value="1948-04-25",
             explanation="IV-25 ends one line and 1948 starts the next."),
    )

    outcome = resolve_date_on(SPLIT_READINGS, script, "date_visited_from", "IV-25\n1948")

    shown = tool_returns(script.seen[1][0])[0]
    assert shown["status"] == "success"
    assert [(r["iso"], r["order"], r["via"]) for r in shown["readings"]] == [
        ("1948-04-25", "month-day", ("split_lines",))]
    assert outcome.failure is None and outcome.answer.outcome == "resolved"
    assert outcome.answer.value == "1948-04-25"


BARE_YEAR_READINGS = with_units((
    Reading("1A", "region-1", "obs-1a", "decided_transcript", "Yepocapa,4800 ft.\nGuatemala,IV-25\n1948\nR.D. Mitchell"),
    Reading("1B", "region-1", "obs-1b", "raw_reading", "Yepocapa, 4800 ft.\nGuatemala, IV-25\n1948\nR.D. Mitchell"),
))
DISAGREEING_READINGS = with_units((
    Reading("1A", "region-1", "obs-1a", "decided_transcript", "Guatemala,IV-25\n1948\nR.D. Mitchell"),
    Reading("1B", "region-1", "obs-1b", "raw_reading", "Guatemala, IV-25\n1949\nR.D. Mitchell"),
))


def test_a_day_and_month_alone_resolve_with_a_year_alone_on_the_next_line():
    script = Script(
        call("parse_date", literal="IV-25"),
        dict(outcome="resolved", literal="IV-25", reading_names=["1A", "1B"], value="1948-04-25"),
    )

    outcome = resolve_date_on(BARE_YEAR_READINGS, script, "date_visited_from", "IV-25")

    assert tool_returns(script.seen[1][0])[0]["status"] == "success"
    assert outcome.failure is None and outcome.answer.value == "1948-04-25"


def test_a_range_is_two_dates_the_from_field_takes_its_start_and_the_to_field_its_end():
    literal = "3-5.IX.1946"
    from_script = Script(
        call("parse_date", literal=literal),
        dict(outcome="resolved", literal=literal, reading_names=["1A", "1B"], value="1946-09-05"),
        dict(outcome="resolved", literal=literal, reading_names=["1A", "1B"], value="1946-09-03"),
    )
    to_script = Script(
        call("parse_date", literal=literal),
        dict(outcome="resolved", literal=literal, reading_names=["1A", "1B"], value="1946-09-03"),
        dict(outcome="resolved", literal=literal, reading_names=["1A", "1B"], value="1946-09-05"),
    )

    start = resolve_date_on(RANGE_READINGS, from_script, "date_visited_from", literal)
    end = resolve_date_on(RANGE_READINGS, to_script, "date_visited_to", literal)

    # Each field is sent back once for the other end, then settles on its own.
    assert "differs from the literal" in retries(from_script.seen[2][0])[0]
    assert "differs from the literal" in retries(to_script.seen[2][0])[0]
    assert (start.failure, start.answer.value) == (None, "1946-09-03")
    assert (end.failure, end.answer.value) == (None, "1946-09-05")
    shown = tool_returns(to_script.seen[1][0])[0]["readings"][0]
    assert (shown["iso"], shown["end"], shown["order"]) == ("1946-09-03", "1946-09-05", "range:day..date")


def test_readers_with_different_years_are_named_to_the_expert_and_settle_nothing():
    # Review 297: the first reader's year used to settle "IV-25" for both.
    script = Script(
        call("parse_date", literal="IV-25"),
        dict(outcome="resolved", literal="IV-25", reading_names=["1A", "1B"], value="1948-04-25"),
        dict(outcome="several_possibilities", literal="IV-25", reading_names=["1A", "1B"],
             options=["1948-04-25", "1949-04-25"], explanation="The readers give different years."),
    )

    outcome = resolve_date_on(DISAGREEING_READINGS, script, "date_visited_from", "IV-25")

    shown = tool_returns(script.seen[1][0])[0]
    assert shown["status"] == "ambiguous"
    assert shown["notes"] == ["readers_disagree_on_date", "1A: 1948-04-25; 1B: 1949-04-25"]
    assert "differs from the literal" in retries(script.seen[2][0])[0]
    assert outcome.failure is None and outcome.answer.outcome == "several_possibilities"


# ---- County: the country's second-level unit, whatever the country calls it ----
# The owner, 2026-10-11, asked whether County should hold the municipio for
# Latin American labels (Yepocapa, Guatemala): "however the local government
# does it so if that is the equivalent then yes". 105526329's county was
# absent in production, and its brief said a municipality is never a county.

LABEL_329 = "Yepocapa, 4800ft\nChimaltenago,\nGuatemala"


def recorded_answers(tmp_path, *lookups) -> list[SourceAnswer]:
    """The recorded answers (test_sources.county_gazetteers) to these
    (source, query, field) lookups, as field_research.sources reads them."""
    from test_sources import county_gazetteers, make

    tools, _, _, _ = make(tmp_path, county_gazetteers())

    async def ask():
        return [await tools.lookup(source, query, field_key=key) for source, query, key in lookups]

    return asyncio.run(ask())


def county_expert(text: str, literal: str, received) -> experts._Expert:
    """A county expert on one label two readers write as `text`, the
    organiser offering `literal` from both, that received these answers."""
    readings = with_units((Reading("1A", "region-1", "obs-1a", "raw_reading", text),
                Reading("1B", "region-1", "obs-1b", "raw_reading", text)))
    made = experts._Expert(task("county", candidates=offered(("1A", literal), ("1B", literal))), readings,
                           FakeTools(), PILOT_DATES)
    for found in received:
        made.calls.append(experts._Call(found.source_id, found.query, found.status, found))
    return made


@pytest.mark.parametrize(("source", "authority", "settles"), [
    # Wikidata's municipio, whose class is a second-level administrative division.
    ("wikidata", "wikidata:Q1523937", True),
    # NGA's municipio (A.ADM2), which already settled a county.
    ("nga", "nga:-1143758", True),
    # NGA's town of the name (P.PPLA2) is the city's, never the county's.
    ("nga", "nga:-1143757", False),
])
def test_105526329s_county_settles_on_the_municipio_its_sources_confirm(tmp_path, source, authority, settles):
    [received] = recorded_answers(tmp_path, (source, "Yepocapa", "county"))
    made = county_expert(LABEL_329, "Yepocapa", [received])
    given = answer(outcome="resolved", literal="Yepocapa", reading_names=["1A", "1B"], authority_id=authority,
                   source_evidence_ids=[received.evidence.id])

    if settles:
        assert made.validate(given).authority_id == authority
        return
    with pytest.raises(ModelRetry, match="exactly one candidate at this field's level"):
        made.validate(given)


STATE = "states (political divisions), first level subdivisions (political entities)"
COUNTY = "counties, second level subdivisions (political entities)"
IN_IOWA = (("Iowa", "tgn:iowa"), ("United States", "tgn:united-states"))


def iowa(query: str, evidence_id: str, *places) -> SourceAnswer:
    """A made-up Getty TGN answer for a US state and a county of its name."""
    return SourceAnswer("tgn", query, LookupStatus.AMBIGUOUS if len(places) > 1 else LookupStatus.SUCCESS,
                        tuple(SourceCandidate(name, key, kind, None, tuple(PlaceRef(*p) for p in parents))
                              for name, key, kind, parents in places),
                        Evidence(id=evidence_id, kind="authority", source="tgn", locator=None, excerpt=query),
                        note="answer")


IOWA_STATE = ("Iowa", "tgn:iowa", STATE, (("United States", "tgn:united-states"),))
IOWA_COUNTY = ("Iowa", "tgn:iowa-county", COUNTY, IN_IOWA)


@pytest.mark.parametrize(("text", "literal", "received", "cited", "authority", "settles"), [
    # 105526329's department, written alone: NGA holds the department (A.ADM1),
    # its municipio (A.ADM2) and towns of the name. The label may name the
    # department, never a county.
    ("Chimaltenango,\nGuatemala", "Chimaltenango", "nga:Chimaltenango", 0, "nga:-1132766", False),
    # A county a US state's name: the label writes the county's unit word.
    ("Iowa Co., Iowa", "Iowa Co.", "iowa", 0, "tgn:iowa-county", True),
    # The same name with no unit word: the state or the county.
    ("Iowa, U.S.A.", "Iowa", "iowa", 1, "tgn:iowa-county", False),
])
def test_a_county_never_settles_on_text_its_sources_also_find_at_the_first_level(
        tmp_path, text, literal, received, cited, authority, settles):
    if received == "iowa":
        received = [iowa("Iowa County", "ev-iowa-county", IOWA_COUNTY),
                    iowa("Iowa", "ev-iowa", IOWA_STATE, IOWA_COUNTY)]
    else:
        received = recorded_answers(tmp_path, ("nga", "Chimaltenango", "county"))
    made = county_expert(text, literal, received)
    given = answer(outcome="resolved", literal=literal, reading_names=["1A", "1B"],
                   value="Iowa" if literal == "Iowa Co." else None, authority_id=authority,
                   source_evidence_ids=[received[cited].evidence.id])

    if settles:
        assert made.validate(given).authority_id == authority
        return
    with pytest.raises(ModelRetry, match="a first-level unit"):
        made.validate(given)
    refused = agreement.refusal(made.task, made.readings, literal=literal, named=made.readings, value=given.value,
                                authority_id=authority, cited=[received[cited]], received=received)
    assert (refused.reason, refused.differ) == (agreement.FIRST_LEVEL_TOO, True)


def test_the_county_brief_settles_the_countrys_second_level_unit():
    """The county brief says what the code does: the county is the
    country's second-level unit, read from the sources, and may be the
    municipio of the town the city settles on; a first-level unit is never
    the county. The old rule, that a municipality is never a county, is gone."""
    from specimen_digitization.field_research.prompts import FIELD_LABELS, instructions

    brief = instructions("county").split(f"Field: {FIELD_LABELS['county']} (county)", 1)[1]
    assert "A municipality, a city, an island or a province is not a county" not in brief
    assert "Most labels outside the United States name no county" not in brief
    assert brief.startswith(". The country's second-level administrative unit")
    assert "(a municipio, where that is the second level)" in brief
    [level] = [line for line in brief.splitlines() if line.startswith("- The level comes from the sources")]
    assert all(kind in level for kind in ('"second level subdivisions (political entities)"', "A.ADM2",
                                          '"second-level administrative division"'))
    assert "A first-level unit (a province, a state, a department) is never the county." in level
    assert ("settle the county on it, even though the city settles on the town of that name" in brief)
    assert "the county settles only inside it once it is settled" in brief
    assert '("<Province>", "<Province> Prov.") is the province, never the county' in brief
    city = instructions("city").split(f"Field: {FIELD_LABELS['city']} (city)", 1)[1]
    assert "the county may settle on that unit, and the city still settles on the town" in city
