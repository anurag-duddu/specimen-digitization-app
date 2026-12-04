"""Field research at the plan handover: one expert per field (FIELD_RESEARCH.md).

With SPECIMEN_RESEARCH_HARNESS=fields the ordinary workflow runs this as one
external, billable step, ``field_research`` (application.workflow.FIELD_RESEARCH),
for a run whose profile names a harness route. The step reserves the run's
remaining headroom under its cost ceiling, does everything below in memory, and
the workflow saves the run once after it:

1. ``build_tasks``: every reading of every label, named as the organiser names
   them (1A, 1B, 2A), and one FieldTask per profile field with the organiser's
   value after parse, its candidates (the organiser's, and each keyed line the
   parser read, on each reading that writes the line) and the tools its expert
   may call. A field is resolved to one of its candidates' literals, or to text
   its expert read in the readings (agreement.literal_basis).
2. ``research_fields``: every field's expert runs, all at once, inside one
   ``field_research`` span, whatever the organiser's value (it may confirm
   it); only the identified-by IRN, which no approved source supplies, gets
   none. After step 4, each field's decision is its own
   ``field_research.field`` span inside it (``trace_fields``).
3. ``apply_outcomes``: the outcomes become field values and evidence on the
   run, then the derived values (derive.py; G37, G41, G44), then the listed
   fields no reading states are marked "not on the label" (owner decision A;
   ``mark_not_on_label``). A taxon with no genus clears as written, unmatched
   (owner decision B; ``_unmatched_taxon``).
4. ``finalize_fields``: the scientific rules the six-specialist harness applied
   (research_harness/canonical_materialization_v2.py, ``_scientific_reasons``)
   with no blanket human approval (G1). A field that cannot be settled sends the
   record to Needs human review; an outage blocks the run with a retry, and
   every settled field is kept for it. On the step's last attempt a source
   still unreachable, or a field that ran out of time, sends its field to
   review instead (``last_attempt``).

Once the step has completed on a run, reviewer decisions and approvals do not
run it again: they apply the rules only (``refinalize``), on the fields exactly
as they are. An explicit operator retry of a completed run that is still in
review for unsettled automatic fields may re-enter the step on those unresolved
fields.
"""

from __future__ import annotations

import asyncio
import copy
import calendar
import hashlib
import json
import logging
import os
import re
import unicodedata
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import NamedTuple

import logfire

from specimen_digitization.application.collection_profiles import CollectionProfile
from specimen_digitization.application.domain import (
    Disposition,
    Evidence,
    FieldValue,
    Lookup,
    LookupStatus,
    RunFinding,
    ToolCallRecord,
    ValueState,
    now,
)
from specimen_digitization.application.field_harness import labelled
from specimen_digitization.application.field_validators import CATALOG
from specimen_digitization.application.first_pass import given_up_regions
from specimen_digitization.application.human_field_carry import KEY as CARRY_KEY
from specimen_digitization.application.integrity import (
    EvidenceIntegrityError,
    verify_evidence,
)
from specimen_digitization.application.lookup import PLACE_FIELDS
from specimen_digitization.application.organiser import (
    CandidateLocation,
    extraction_readings,
    format_locator,
    reading_texts_of,
    stored_candidates,
)
from specimen_digitization.application.policy import PLACEHOLDERS
from specimen_digitization.application.reliability import AdapterFailure
from specimen_digitization.application.workflow import FIELD_RESEARCH, OperationalBlock, attempts_used

from . import contracts, derive
from .budget import BudgetExhausted
from .contracts import (
    FIELD_TOOLS,
    NO_APPROVED_AUTHORITY,
    Candidate,
    FieldAnswer,
    FieldOutcome,
    FieldResolver,
    FieldTask,
    Reading,
    SourceAnswer,
    SourceTools,
)

LOGGER = logging.getLogger(__name__)

STEP = FIELD_RESEARCH
SOURCE = "field_research"
# The step's Logfire span, and one span per field inside it (trace_fields).
SPAN = "field_research"
FIELD_SPAN = "field_research.field"
# The source of the keyed-line parser's label rows (Workflow.parse).
PARSED = "label"
TOOL_VERSION = "field-research-sources-v1"
# The layers only field research writes on this path (the organiser and the
# keyed-line parser leave the layer unset): a field in one of them was settled
# by an earlier attempt, and a retry leaves it as it is.
RESEARCHED = frozenset({"verbatim", "settled", "derived"})
# Deterministic checks: a value one of them gives is the literal's parse.
CHECKS = frozenset({"date_parser", "elevation_parser", "catalog_number_validator"})
# GBIF decides a taxon; every other source supports the value it agrees with.
DECIDING_SOURCES = frozenset({"gbif"})
IRN = "identified_by_irn"
# research_harness.evidence.missing_irn_resolution's value reason.
IRN_REASON = "No qualified determiner Parties identity"
IRN_EXPLANATION = (
    "No approved source can supply a confirmed EMu parties IRN, and a name on the "
    "label is not one."
)
# Work states, as canonical_materialization_v2 names them (37-39).
RESOLVED, WAITING_HUMAN, NONBLOCKING, FAILED = (
    "resolved", "waiting_human", "nonblocking_exception", "operational_failed")
TERMINAL = frozenset({RESOLVED, WAITING_HUMAN, NONBLOCKING})
# A failure that blocks the run with a retry: its blocker code (the run's and,
# with ":<field>", each field's reason) and the status the workflow retries on.
RETRYABLE = {
    "source_unavailable": ("lookup_operational_failure", LookupStatus.PROVIDER),
    "model_error": ("field_research_model_error", LookupStatus.PROVIDER),
    "timeout": ("field_research_timeout", LookupStatus.TIMEOUT),
}
BLOCKER_STATUS = dict(RETRYABLE.values())
# The failures that, on the step's last attempt (last_attempt), send their
# field to review instead of blocking: no retry follows that attempt. A
# timeout is the field's own deadline, the step's, or a model request that
# ran out of time (experts.timed_out). A model error (any other provider
# failure, or a defect) blocks on every attempt; a provider's outage is for
# a later retry, never a finalized record.
REVIEW_ON_LAST_ATTEMPT = frozenset({"source_unavailable", "timeout"})
# Field research given up on unsent (FieldResearchStep.give_up): one warning
# finding per run, "field_research_given_up:<the limit's code>".
GIVEN_UP = "field_research_given_up"
GIVEN_UP_RULES = "field-research-given-up-2026-10-12"
FIELD_REASONS = {
    "source_unavailable": "An approved source could not be reached. The record will be retried.",
    "model_error": "An error occurred while researching this field. The record will be retried.",
    "timeout": "Research on this field ran out of time. The record will be retried.",
    "budget_exhausted": "The run's cost limit was reached before this field could be checked.",
    "input_too_large": "The readings and sources for this field were too long to send for checking.",
    "run_limit": "The run reached one of its processing limits before this field could be checked.",
    None: "No answer was produced for this field.",
}
# The model gateway's own bound on one provider request, under the expert's
# 150 s deadline. A request it stops is the field's timeout, not a model
# error (experts.ClientTimeouts, experts.timed_out).
MODEL_TIMEOUT_SECONDS = 120


def last_attempt(run) -> bool:
    """Whether this is the step's last allowed attempt. The workflow counts an
    attempt (run.attempts[STEP]) before the step runs, and schedule_retry
    retries only while that count, counted from the run's move to the units path
    when it moved (workflow.attempts_used), is below the run's max_attempts."""
    return attempts_used(run, STEP) >= run.profile.execution.max_attempts


def _attempts(run) -> str:
    """The step's attempts so far (workflow.attempts_used), in words: "3 attempts"."""
    attempts = attempts_used(run, STEP)
    return f"{attempts} attempt{'s' if attempts != 1 else ''}"


def _unreachable_reason(run, outcome: FieldOutcome) -> str:
    """The reason of a field whose sources still could not be reached on the
    step's last attempt: it goes to review, naming them."""
    names = _source_names(outcome.unreachable) if outcome.unreachable else "An approved source"
    return f"{names} could not be reached after {_attempts(run)}."


def _timeout_reason(run) -> str:
    """The reason of a field that ran out of time on the step's last attempt:
    it goes to review."""
    return f"Research on this field ran out of time after {_attempts(run)}."


# ---- inputs ---------------------------------------------------------------

def profile_of(run) -> CollectionProfile:
    """The run's published collection profile (its stored snapshot)."""
    return CollectionProfile.model_validate(dict(run.profile_snapshot), context={"persisted_snapshot": True})


def declared_profile_of(run) -> CollectionProfile | None:
    """The retained profile when it declares fields; legacy runs keep their insect rules."""
    snapshot = getattr(run, "profile_snapshot", None) or {}
    return profile_of(run) if snapshot.get("fields") else None


def field_keys(profile: CollectionProfile) -> tuple[str, ...]:
    return (*profile.mandatory_fields, *profile.optional_fields)


def units_path(run) -> bool:
    """Whether the run's recorded first-pass path is units (Run.first_pass_path). The workflow
    researches a run on the units path only: it moves a run the old first pass processed onto
    it before it picks a step (Workflow._step, workflow.move_to_units). The clearance rules
    that a person's decision runs on a completed run, with no research (refinalize), read it:
    a run of the old path keeps that path's date order and precise location rules there
    (scientific_reasons, not_on_label)."""
    return getattr(run, "first_pass_path", "old") == "units"


def run_readings(run) -> tuple[Reading, ...]:
    """Every reading of every label, named as the organiser names them, each with its label's
    reading units (Run.reading_units); a label's decided transcript is person_decided when a
    person decided the label's transcript (Transcript.actor)."""
    named = labelled(extraction_readings(run))
    persons = {transcript.region_id for transcript in getattr(run, "transcripts", None) or ()
        if getattr(transcript, "actor", None)}
    units = {entry.label: entry for entry in getattr(run, "reading_units", None) or ()}
    return tuple(
        Reading(name=name, region_id=item.region_id, observation_id=item.observation_id,
            input_source=item.role, text=item.text,
            person_decided=item.role == "decided_transcript" and item.region_id in persons,
            units=units.get(item.region_id))
        for name, item in named.items()
    )


def human_keys(run) -> frozenset[str]:
    """Fields whose decision by a person was carried into the run (human_field_carry): never
    researched or changed. A decision a person makes on the run at the decision endpoint is not
    among them (Run.person_decided_fields)."""
    carried = run.dependencies.get(CARRY_KEY) or {}
    return frozenset(carried) if isinstance(carried, Mapping) else frozenset()


def _candidates(run, readings: Sequence[Reading]) -> dict[str, list[Candidate]]:
    regions: dict[str, list[Reading]] = {}
    for reading in readings:
        regions.setdefault(reading.region_id, []).append(reading)
    found: dict[str, list[Candidate]] = {}
    for item in stored_candidates(run.fields, run.evidence, reading_texts_of(run)):
        name = item.label
        if name is None:
            # A row from before the organiser cites its whole region: name the
            # region's decided transcript, else its first reading.
            region = regions.get(item.region_id) or []
            decided = [r for r in region if r.input_source == "decided_transcript"]
            if not region:
                continue
            name = (decided or region)[0].name
        found.setdefault(item.field_key, []).append(
            Candidate(reading=name, quote=item.quote, literal=item.literal, evidence_id=item.evidence_id))
    # A keyed line the parser read ("taxon: Danaus plexippus", Workflow.parse)
    # quotes its value from a label's decided transcript: that value is a
    # candidate of each reading of the label whose text has the line.
    rows = {item.id: item for item in run.evidence}
    for key, value in run.fields.items():
        known = {(c.reading, c.literal) for c in found.get(key, ())}
        for evidence_id in value.evidence_ids:
            row = rows.get(evidence_id)
            if row is None or row.source != PARSED or row.kind != "literal":
                continue
            name, sep, literal = row.excerpt.partition(":")
            literal = literal.strip()
            if not sep or name.strip() != key or not literal:
                continue
            for reading in regions.get(row.region_id, ()):
                if (reading.observation_id in row.observation_ids and row.excerpt in reading.text
                        and (reading.name, literal) not in known):
                    known.add((reading.name, literal))
                    found.setdefault(key, []).append(
                        Candidate(reading=reading.name, quote=row.excerpt, literal=literal, evidence_id=row.id))
    return found


def _without_roles(candidates: Sequence[Candidate]) -> list[Candidate]:
    """The collectors' candidates on the units path, each literal without the collected_by marker
    at its edge (ontology_checks.without_role: the role the ontology's notation collected_by names); a
    candidate that is the marker alone is left out. Its quote is the organiser's, with the marker."""
    from .ontology_checks import without_role

    found = []
    for candidate in candidates:
        role = without_role(candidate.literal)
        if role is None:
            found.append(candidate)
        elif role.name:
            found.append(replace(candidate, literal=role.name))
    return found


def _numbers_only(candidates: Sequence[Candidate], rule) -> list[Candidate]:
    """A declared catalogue number's candidates that are numbers of the profile's rule
    (CatalogueNumberRule.read). The organiser may hand over the number's whole line ("PE 56476 -
    FIELD MUSEUM - PALEONTOLOGY", "No. P 11105   2 Specimen"), which the cut leaves whole
    (CatalogueNumberRule.alone: more than the heading stands beside the number). Such a line is
    no number, so it is no candidate of one: kept as one, it refused the number itself as a
    piece of a candidate (agreement.NOT_CANDIDATE), and the same readings with the same answer
    held or settled by whether the organiser had filed the line. Without it the expert reads
    the number in the readings, as it does when the organiser files nothing, and the answer
    meets the same checks (checks.catalogue_refusal). The stored rows and the organiser's
    value are untouched."""
    return [candidate for candidate in candidates if rule.read(candidate.literal) is not None]


def build_tasks(run, profile: CollectionProfile | None = None):
    """``(readings, tasks, context)`` for a run after parse.

    One task per profile field, except a field whose person's decision was
    carried into the run (human_keys) and a field an
    earlier attempt already settled (a retry researches only the rest).
    ``context`` is every field's value as the organiser (or an earlier attempt)
    left it. The collectors' candidates leave out the marker of their role
    (_without_roles); a declared catalogue number's are numbers only (_numbers_only).
    """
    from .location_reassessment import KEY as REASSESSMENT, active_keys, working_run

    selected = active_keys(run)
    if REASSESSMENT in run.dependencies and not selected:
        raise OperationalBlock("location_reassessment_unavailable")
    run = working_run(run)
    profile = profile_of(run) if profile is None else profile
    readings = run_readings(run)
    candidates = _candidates(run, readings)
    from .ontology_checks import ROLE_FIELD

    if ROLE_FIELD in candidates:
        candidates[ROLE_FIELD] = _without_roles(candidates[ROLE_FIELD])
    declared = declared_profile_of(run)
    if declared is not None and (identifier := contracts.catalogue_field(declared)) in candidates:
        candidates[identifier] = _numbers_only(candidates[identifier], declared.catalogue_number)
    human = human_keys(run)
    tasks = []
    for key in field_keys(profile):
        if selected and key not in selected:
            continue
        current = run.fields.get(key) or FieldValue()
        if key in human or (current.state == ValueState.SUPPORTED and current.layer in RESEARCHED):
            continue
        tasks.append(FieldTask(key=key, mandatory=key in profile.mandatory_fields,
            current=current.model_copy(deep=True), candidates=tuple(candidates.get(key, ())),
            tools=contracts.field_tools(profile, key), declared=declared is not None))
    context = {key: value.model_copy(deep=True) for key, value in run.fields.items()}
    return readings, tuple(tasks), context


# ---- research -------------------------------------------------------------

@dataclass(frozen=True)
class SourceCall:
    """One lookup an expert made through the record's sources, in call order."""

    field_key: str
    source_id: str
    query: str
    answer: SourceAnswer
    started_at: str
    completed_at: str


class _RecordedTools:
    """The record's SourceTools, keeping each answer with the call that asked it:
    a lookup row needs its producing call (projection._evidence)."""

    def __init__(self, tools: SourceTools, calls: list[SourceCall]):
        self.tools, self.calls = tools, calls
        self.sources = tuple(tools.sources)

    async def lookup(self, source_id: str, query: str, *, field_key: str) -> SourceAnswer:
        started = now()
        answer = await self.tools.lookup(source_id, query, field_key=field_key)
        self.calls.append(SourceCall(field_key, source_id, query, answer, started, now()))
        return answer


async def _resolve(resolver: FieldResolver, task, readings, context, tools) -> FieldOutcome:
    try:
        outcome = await resolver(task, readings, context, tools=tools)
    except BudgetExhausted:
        return FieldOutcome(task.key, None, failure="budget_exhausted")
    except Exception as error:  # noqa: BLE001 - one field's fault never stops the others
        # A resolver returns field-level problems; this is a defect, logged by class only.
        LOGGER.warning("field_research resolver raised: field=%s error=%s", task.key, type(error).__name__)
        return FieldOutcome(task.key, None, failure="model_error")
    if not isinstance(outcome, FieldOutcome) or outcome.key != task.key:
        LOGGER.warning("field_research resolver answered another field: field=%s", task.key)
        return FieldOutcome(task.key, None, failure="model_error")
    return outcome


def outcome_counts(outcomes: Iterable[FieldOutcome]) -> dict[str, int]:
    """Operational counts only: no field value, label text or source content."""
    outcomes = list(outcomes)
    failed = [o for o in outcomes if o.failure in RETRYABLE]
    review = [o for o in outcomes if o.failure not in RETRYABLE and o.key not in NO_APPROVED_AUTHORITY
        and (o.failure is not None or o.answer is None or o.answer.outcome != "resolved")]
    return {
        "fields_total": len(outcomes),
        "nonblocking_exceptions": sum(o.key in NO_APPROVED_AUTHORITY for o in outcomes),
        "finalized_without_model": sum(o.finalized_without_model and o.key not in NO_APPROVED_AUTHORITY
            for o in outcomes),
        "resolved": sum(o.failure is None and o.answer is not None and o.answer.outcome == "resolved"
            for o in outcomes),
        "review": len(review),
        "failed": len(failed),
        "model_calls": sum(o.model_calls for o in outcomes),
        "cost_micros": sum(o.cost_micros for o in outcomes),
    }


async def research_fields(run, profile: CollectionProfile | None = None, *, resolver: FieldResolver,
        tools: SourceTools, concurrency: int = 10, deadline_seconds: float | None = None,
        prepared=None, calls: list[SourceCall] | None = None, span=None) -> list[FieldOutcome]:
    """One outcome per task, in task order.

    Every field's resolver runs, up to ``concurrency`` at once, whatever the
    organiser's value (its expert may confirm it, or find it is not this
    field's text). A field with no approved authority (identified_by_irn)
    gets no model call and keeps its nonblocking exception. A field still
    running at ``deadline_seconds`` is cancelled as a timeout.
    ``prepared`` is build_tasks' result; ``calls`` collects every lookup made.
    Its counts go on ``span``, the step's ``field_research`` span, or on a
    span of that name of its own when none is given.
    """
    profile = profile_of(run) if profile is None else profile
    readings, tasks, context = build_tasks(run, profile) if prepared is None else prepared
    recorded = _RecordedTools(tools, [] if calls is None else calls)
    outcomes: dict[str, FieldOutcome] = {}
    pending: list[FieldTask] = []
    for task in tasks:
        if task.key in NO_APPROVED_AUTHORITY:
            outcomes[task.key] = FieldOutcome(task.key, FieldAnswer(outcome="sources_cannot_resolve",
                explanation=IRN_EXPLANATION), finalized_without_model=True)
        else:
            pending.append(task)
    with (logfire.span(SPAN) if span is None else nullcontext(span)) as span:
        span.set_attribute("fields_total", len(tasks))
        span.set_attribute("fields_researched", len(pending))
        if pending:
            semaphore = asyncio.Semaphore(max(1, concurrency))

            async def one(task):
                async with semaphore:
                    outcomes[task.key] = await _resolve(resolver, task, readings, context, recorded)

            jobs = [asyncio.create_task(one(task)) for task in pending]
            _, late = await asyncio.wait(jobs, timeout=deadline_seconds)
            for job in late:
                job.cancel()
            if late:
                await asyncio.gather(*late, return_exceptions=True)
        for task in pending:
            outcomes.setdefault(task.key, FieldOutcome(task.key, None, failure="timeout"))
        result = [outcomes[task.key] for task in tasks]
        for name, count in outcome_counts(result).items():
            span.set_attribute(name, count)
    return result


# ---- outcomes to field values ---------------------------------------------

def _excerpt_span(text: str, literal: str, start: int | None = None) -> tuple[int, int, int, int]:
    """The literal's first occurrence (or the one at `start`) and the line(s) around it."""
    start = text.index(literal) if start is None else start
    end = start + len(literal)
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", end)
    return line_start, len(text) if line_end < 0 else line_end, start, end


def _literal_row(key: str, reading: Reading, literal: str, asset_id, blobs, *, transcript: bool = False) -> Evidence:
    """A label row for a reading the expert named that no organiser row covers.
    For a literal the expert read in the transcript itself, not an organiser
    candidate (agreement.TRANSCRIPT), the row cites its first run of whole
    words (agreement.written_runs), and its record says so ("basis":
    "transcript")."""
    from .agreement import written_runs

    runs = written_runs(key, reading.text, literal) if transcript else []
    quote_start, quote_end, start, end = _excerpt_span(reading.text, literal, runs[0][0] if runs else None)
    excerpt = reading.text[quote_start:quote_end]
    record = json.dumps({"field_key": key, "reading": reading.name, "region_id": reading.region_id,
        "observation_ids": [reading.observation_id], "excerpt": excerpt,
        **({"basis": "transcript"} if transcript else {})}, sort_keys=True).encode()
    return Evidence(kind="literal", asset_id=asset_id, region_id=reading.region_id,
        observation_ids=[reading.observation_id], source=SOURCE,
        locator=format_locator(CandidateLocation(reading.name, reading.observation_id, quote_start,
            quote_end, start, end)),
        excerpt=excerpt, raw_ref=blobs.put(record) if blobs is not None else None,
        digest=hashlib.sha256(record).hexdigest() if blobs is not None else None)


def _check_results(key: str, tools: Sequence[str], literal: str, *, texts: Sequence[str], date_rules, catalogue_rule=None):
    """The field's deterministic checks (CHECKS) among `tools`, each run on the literal, in
    the order of `tools`."""
    from . import checks

    runs = {
        "date_parser": lambda: checks.parse_date(literal, reading_texts=texts, date_rules=date_rules,
            part=checks.DATE_PART.get(key), field=key),
        "elevation_parser": lambda: checks.parse_elevation(literal, reading_texts=texts),
        "catalog_number_validator": lambda: checks.check_catalog_number(literal, reading_texts=texts, rule=catalogue_rule),
    }
    for tool in tools:
        if tool in runs:
            yield tool, runs[tool]()


def _check_row(key: str, tools: Sequence[str], literal: str, value: str, *, texts: Sequence[str],
        date_rules, asset_id, blobs, catalogue_rule=None) -> Evidence | None:
    """The evidence of a parsed value that differs from its literal: the field's
    deterministic check run again on the literal here, kept only when it settles
    the literal as that value (a check stores no evidence of its own). None when
    it does not, an ambiguous check included: the value then stays unsupported
    and the rules send it to review."""
    for tool, result in _check_results(key, tools, literal, texts=texts, date_rules=date_rules,
            catalogue_rule=catalogue_rule):
        if result.status != LookupStatus.SUCCESS or value not in result.values:
            continue
        found = json.dumps(result.as_dict(), sort_keys=True, ensure_ascii=False)
        record = json.dumps({"field_key": key, "value": value, "result": result.as_dict()},
            sort_keys=True).encode()
        return Evidence(kind="derived", asset_id=asset_id, source=SOURCE, locator=f"check:{tool}",
            excerpt=f"{key}: {literal} reads as {value} ({tool}: {found})",
            raw_ref=blobs.put(record) if blobs is not None else None,
            digest=hashlib.sha256(record).hexdigest() if blobs is not None else None)
    return None


def _lineage(named: Sequence[Reading], literal: str, others: Sequence[tuple[Reading, str]] = ()) -> dict:
    """Where the verbatim came from (data contract 4.3, G20, G27, G28).

    A decided transcript among the named readings is the value's source, as the
    workflow's own parse records it. Raw readings alone keep each reader's
    verbatim, the readings that settled it and the first of them as confirmed;
    ``others`` (another raw reader of those labels, with the different text it
    writes) are kept beside them, unsettled, as G27 keeps every reader's text.
    """
    decided = [r for r in named if r.input_source == "decided_transcript"]
    if decided:
        return {"input_source": "decided_transcript", "source_region_id": decided[0].region_id,
            "source_observation_id": decided[0].observation_id}
    regions = {r.region_id for r in named}
    observations = list(dict.fromkeys(r.observation_id for r in named))
    verbatim = dict.fromkeys(observations, literal)
    for reading, text in others:
        verbatim.setdefault(reading.observation_id, text)
    return {"input_source": "raw_reading",
        "source_region_id": next(iter(regions)) if len(regions) == 1 else None,
        "source_observation_id": observations[0],
        "verbatim_by_observation": verbatim,
        "input_source_by_observation": dict.fromkeys(verbatim, "raw_reading"),
        "settled_observation_ids": observations}


def _refusal(task, answer, *, readings, by_name, sources, elevations=None, date_rules=None, one_number=None):
    """Why a resolved answer may not settle its field (agreement.refusal, the
    experts' check repeated here on what the field's lookups returned), or
    None. ``sources`` are the source answers the field received;
    ``elevations`` the elevation literals settled by label (_settled_elevations),
    which a precise location may keep on the units path; ``date_rules`` the
    profile's, under which a date's year on the next line may extend its
    candidate there (agreement.next_line_year); ``one_number`` a declared profile's
    catalogue-number rule, for that field alone (agreement._disagreement_by_rule)."""
    from .agreement import refusal

    literal = answer.literal
    if not literal or not literal.strip():
        return None
    named = [by_name[n] for n in dict.fromkeys(answer.reading_names) if n in by_name and literal in by_name[n].text]
    if not named:
        return None  # _settled refuses it.
    received = list(sources)
    by_id = {item.evidence.id: item for item in received if item.evidence is not None}
    cited = [by_id[i] for i in dict.fromkeys(answer.source_evidence_ids) if i in by_id]
    # Before the guard on shared text (_first_pass) a resolved habitat answer that starts with the
    # heading "Host", or a precise location answer that starts with a locality heading, is not refused
    # for it: where its other checks pass it settles on the copy, as on origin/main 3eb37c11, and
    # claims its text (_BEFORE_GUARD says where this applies).
    return refusal(task, readings, literal=literal, named=named, value=answer.value,
        authority_id=answer.authority_id, cited=cited, received=received, elevations=elevations,
        date_rules=date_rules, heading=not _BEFORE_GUARD.get(), one_number=one_number)


def _place_texts(run, tasks_by_key: Mapping[str, FieldTask], readings) -> dict[str, dict[str, frozenset[str]]]:
    """Each place value field's texts by reading (agreement.reader_literals),
    before this attempt changes any value: its task's candidates and
    verbatims, or the run's for a field not researched in this attempt. A
    text of only unit words counts here (unit_words): a reading that writes
    "Davao, Prov." writes a province, whatever the organiser cut from it."""
    from .agreement import PLACE_ORDER, reader_literals

    stored = None
    found = {}
    for key in PLACE_ORDER:
        task = tasks_by_key.get(key)
        if task is None:
            stored = _candidates(run, readings) if stored is None else stored
            task = FieldTask(key=key, mandatory=False, current=run.fields.get(key) or FieldValue(),
                candidates=tuple(stored.get(key, ())), tools=())
        found[key] = {name: frozenset(texts)
            for name, texts in reader_literals(task, readings, unit_words=True).items()}
    return found


def _misfit(run, task, answer, *, sources, readings, by_name, places, pending, received=None):
    """Why a place value the agreement rules accept does not fit the label's
    other place fields (agreement.parents_refusal), or None. It is checked
    here, once every outcome is in: field research runs its fields at once,
    and the country must be known. For each reading the answer names,
    whichever reader wrote it, the other place fields are
    those that reading writes (`places`), and one of them is settled for the
    reading when its value is supported, this attempt has done with it (it is
    not `pending`) and the reading writes its literal, compared as place
    names; a settled country carries the ISO code of the record it settled
    on (_record_code, from the answers the country field received,
    `received`), and no other field carries one. One the reading writes is
    unsettled when its field has no supported value with a literal, or this
    attempt has not done with it (a county needs its province settled). A place settled on
    text its expert read in the transcript (transcript_code) is written by
    each reading that writes that text as whole words
    (agreement.verbatim_runs). A country no answer settled does not hold a
    place back when the gazetteers' answers, of any field, confirm every
    country text of every reading as one nation that the place lies in
    (_confirmed_country). A county is never the settled province's text in
    any reader's spelling (_province_spelling)."""
    from .agreement import (
        IS_THE_PROVINCE,
        PLACE_ORDER,
        PLACE_VALUE_FIELDS,
        PlaceField,
        Refusal,
        parents_refusal,
        place_name,
        verbatim_runs,
    )

    if task.key not in PLACE_VALUE_FIELDS:
        return None
    found = _settling(task, answer, sources)
    if found is None:
        return None  # _refusal has refused it already.
    if task.key == "county" and "province_state" not in pending and _province_spelling(run, answer.literal, places):
        return Refusal(IS_THE_PROVINCE, IS_THE_PROVINCE)
    basis, candidate = found.basis, found.candidate
    confirmed = _confirmed_country(run, readings, places, received) if task.key != "country" else {}
    named = [by_name[n] for n in dict.fromkeys(answer.reading_names) if n in by_name and answer.literal in by_name[n].text]
    rows = {item.id: item for item in run.evidence}
    codes = {finding.reason_code for finding in run.findings}
    for reading in dict.fromkeys(named):
        written, settled, unsettled = {}, {}, set()
        for key in PLACE_ORDER:
            texts = places[key].get(reading.name, frozenset())
            value = run.fields.get(key)
            if (key != task.key and key not in pending and value is not None
                    and value.state == ValueState.SUPPORTED and value.layer == "derived"):
                names = (*(text for text in (value.literal, value.normalized, value.parsed) if text),
                    *_expansions(key, value, rows))
                code = _record_code(value, (received or {}).get(key, ())) if key == "country" else None
                if names or value.authority_id or code:
                    settled[key] = PlaceField(tuple(dict.fromkeys(names)), value.authority_id, code)
                    continue
            if (transcript_code(key) in codes and key not in pending and value is not None
                    and value.state == ValueState.SUPPORTED and value.literal
                    and verbatim_runs(reading.text, value.literal)):
                texts = texts | {value.literal}
            if key == task.key or not texts:
                continue
            if (key not in pending and value is not None and value.state == ValueState.SUPPORTED and value.literal
                    and place_name(value.literal) in {place_name(text) for text in texts}):
                # Earlier organiser candidates can belong to a different level
                # after reconciliation. Only the settled value's own names are
                # aliases of this place; the old candidates stay in evidence.
                names = (value.literal, *(text for text in (value.normalized, value.parsed) if text),
                    *_expansions(key, value, rows))
                code = _record_code(value, (received or {}).get(key, ())) if key == "country" else None
                written[key] = settled[key] = PlaceField(tuple(dict.fromkeys(names)), value.authority_id, code)
            else:
                written[key] = PlaceField(tuple(sorted(texts)))
                if key in pending or value is None or value.state != ValueState.SUPPORTED or not value.literal:
                    unsettled.add(key)
        refused = parents_refusal(task.key, candidate, basis, written=written, settled=settled,
            literal=answer.literal, unsettled=frozenset(unsettled), confirmed=confirmed)
        if refused is not None:
            return refused
    return None


def _province_spelling(run, literal: str | None, places: Mapping[str, Mapping[str, frozenset[str]]]) -> bool:
    """Whether a county's literal is the settled province's text in some
    reader's spelling: the province's value is supported with a literal, and
    the county's literal is, letter case, accents and punctuation aside
    (georef_locality.fold, unit words kept), or one letter apart
    (one_letter_apart), its literal, its value or any reader's province text
    one letter from it or the same. t1-329 (the real-run measurement of
    2026-10-25): the province settled on reader 1B's "Chimaltenango", and
    the county on 1A's "Chimaltenago,", the same word of the label, which
    agreement.parents_refusal's IS_THE_PROVINCE compared only with the
    spellings of the county's own reading."""
    from specimen_digitization.application.georef_locality import fold, one_letter_apart

    province = run.fields.get("province_state")
    if not literal or province is None or province.state != ValueState.SUPPORTED or not province.literal:
        return False
    names = [text for text in (province.literal, province.normalized, province.parsed) if text]
    texts = {text for spellings in places.get("province_state", {}).values() for text in spellings
        if any(fold(text) == fold(name) or one_letter_apart(text, name) for name in names)}
    return any(fold(literal) == fold(text) or one_letter_apart(literal, text) for text in {*names, *texts})


def _confirmed_country(run, readings: Sequence[Reading], places: Mapping[str, Mapping[str, frozenset[str]]],
        received: Mapping[str, Sequence[SourceAnswer]] | None) -> dict:
    """The nation the gazetteers confirm the record's country texts as, for
    the parents check (_misfit, agreement.parents_refusal's `confirmed`):
    agreement.confirmed_place on the country texts of every reading
    (`places`, before this attempt changed any value), checked against the
    answers every field received (`received`): an expert may look up another
    field's text. Empty when the record writes no country, when its texts
    are not all confirmed as one nation, or when a reading writes other text
    on a line of the record's places that may be another country
    (_unplaced_text: another reader's "Canada: Ill. Coles Co." with no
    candidate filed for "Canada"; round 1 of #379's review, finding 2).
    3781e440 writes only reader 2B's "USA", which Wikidata's answer for
    "United States of America" confirms as the United States; its reader 2A
    writes "U.S.B.I.L." there, which every source asked found nothing for."""
    from .agreement import confirmed_place

    texts = sorted(frozenset().union(*places.get("country", {}).values())) if places.get("country") else []
    if not texts:
        return {}
    answers = [item for items in (received or {}).values() for item in items]
    found = confirmed_place(answers, texts, "country")
    if found is None or _unplaced_text(run, readings, places, answers, found) is not None:
        return {}
    return {"country": found}


# Where a line's text splits into the groups _unplaced_text weighs.
PLACE_LINE_SEPARATORS = re.compile(r"[,;:()\[\]/]")


def _residue_words() -> frozenset[str]:
    """The words that, alone, name no place on a line of places
    (_unplaced_text), folded, periods dropped: what written's tables read
    around an elevation or a date (its headings, approximate words,
    elevation words, units and their parts, months, range joiners), and a
    collector's or a determiner's mark (written.PERSON_MARKS, and "lg").
    "alt." of "alt. 1200 m", "coll." of "coll. 12.vi.1948", "leg." beside a
    collector's name (round 1 of #381's review, finding 1)."""
    from . import written

    return (written.HEADINGS | written.APPROXIMATE | written.ELEVATION_WORDS | frozenset(written.UNIT_OF)
        | written.UNIT_PARTS | written.MONTH_WORDS | written.JOINERS | written.PERSON_MARKS | frozenset({"lg"}))


# A run of letters, as _unplaced_text splits what is left of a group into words.
LETTERS = re.compile(r"[^\W\d_]+")


def _unplaced_text(run, readings: Sequence[Reading], places: Mapping[str, Mapping[str, frozenset[str]]],
        answers: Sequence[SourceAnswer], nation) -> str | None:
    """Text a reading writes on a line of the record's places that may name
    another country than `nation` (an agreement.PlaceField), or None.

    The lines are those of every reading that write a country, province or
    county text of the record as whole words (`places`, any reading's). On a
    label whose readers all have the same number of lines, each reader's
    line at the same place (by its index) as such a line of another reader
    is read too: reader 1B's "Canada" over "Ill." over "Coles Co." where only
    1A's "USA" / "Ill." / "Coles Co." are filed (round 1 of #380's review,
    finding 3). Readers whose line counts differ (one reads a printed
    header the other skips, or joins two lines) would pair the wrong lines,
    so then each reader's own place lines alone are read (round 1 of #381's
    review, finding 2).

    On each line, the text the fields hold is set aside where the line
    writes it as whole words: every place field's texts and every field's
    organiser candidates (_candidates), and the literals and verbatims of
    every supported value. A value not settled holds nothing: the country
    expert's own "Canada", kept as an unresolved literal, is still weighed
    (finding 2). Nor does a habitat settled on text read from the transcript
    over consecutive lines (_over_lines; lane H4, round 2 of #464's review):
    its lines are weighed as on origin/main 3eb37c11, which refused that
    answer.

    What is left, split at commas, semicolons, colons, brackets and
    slashes, is weighed group by group, with any date, elevation or range in
    it set aside first (written.other_kind, as often as it finds one:
    "Canada 1948", "Canada 1200 ft"; finding 4). A group then counts for
    nothing when it holds no letter, is only unit words (agreement.place_name
    is empty), is only words that name no place (_residue_words: the "alt."
    an elevation leaves, the "leg." beside a collector), was asked of the
    sources and found by none (agreement.ruled_out: 3781e440's
    "U.S.B.I.L."), names that nation (one of its names, or an abbreviation
    of one by the letter rule: "United States", "U.S." and "US" beside the
    United States; round 1 of #381's review, finding 3), or is confirmed as
    that same nation (agreement.confirmed_place). The first group left is
    returned: "Canada" of "Canada: Ill. Coles Co.", which no candidate
    files."""
    from . import written
    from .abbreviations import fits
    from .agreement import confirmed_place, place_keys, place_name, ruled_out, verbatim_runs

    residue = _residue_words()

    anchors = {text for key in ("country", "province_state", "county")
        for texts in places.get(key, {}).values() for text in texts}
    held = {text for texts_by_reading in places.values() for texts in texts_by_reading.values() for text in texts}
    held |= {candidate.literal for found in _candidates(run, readings).values() for candidate in found}
    human = human_keys(run)
    for key, value in run.fields.items():
        # A habitat settled on text read over consecutive lines holds nothing here (_over_lines).
        if value.state == ValueState.SUPPORTED and not _over_lines(run, key, value, human):
            held |= {text for text in (value.literal, *value.verbatim_by_observation.values()) if text}
    parts = {part.strip() for text in held for part in text.split("\n") if part.strip()}

    def same(found) -> bool:
        return found is not None and ((found.authority_id is not None and found.authority_id == nation.authority_id)
            or bool(place_keys(found.texts) & place_keys(nation.texts)))

    def names_the_nation(group: str) -> bool:
        return place_name(group) in place_keys(nation.texts) or any(fits(group, name) for name in nation.texts)

    def places_nothing(group: str) -> bool:
        words = LETTERS.findall(written.fold(group))
        return bool(words) and all(word in residue for word in words)

    def weighed(group: str) -> str:
        # Each date, elevation or range in the group is another field's text.
        for _ in range(len(group)):
            found = written.other_kind(group, place=True)
            if found is None or not found[1] or found[1] not in group:
                break
            group = group.replace(found[1], " ", 1)
        return group.strip()

    lines_of = {reading.name: reading.text.split("\n") for reading in readings}
    own = {reading.name: {index for index, line in enumerate(lines_of[reading.name])
        if any(verbatim_runs(line, text) for text in anchors)} for reading in readings}
    regions: dict[str, list[Reading]] = {}
    for reading in readings:
        regions.setdefault(reading.region_id, []).append(reading)
    for reading in readings:
        lines = lines_of[reading.name]
        group_of = regions[reading.region_id]
        indices = set(own[reading.name])
        if len({len(lines_of[other.name]) for other in group_of}) == 1:
            indices |= {index for other in group_of for index in own[other.name]}
        for index in sorted(indices):
            free = list(lines[index])
            for text in parts:
                for start, end in verbatim_runs(lines[index], text):
                    free[start:end] = " " * (end - start)
            for group in PLACE_LINE_SEPARATORS.split("".join(free)):
                group = weighed(group)
                if (not any(char.isalpha() for char in group) or not place_name(group) or places_nothing(group)
                        or ruled_out(answers, group) or names_the_nation(group)
                        or same(confirmed_place(answers, [group], "country"))):
                    continue
                return group
    return None


def _record_code(value: FieldValue, answers: Iterable[SourceAnswer]) -> str | None:
    """The ISO 3166-1 alpha-2 code the record a settled country settled on
    carries (SourceCandidate.iso_code), which agreement.lies_in compares
    with a parent its source names only by a country code: the one code of
    the candidates with the value's authority_id in the stored answers the
    country field received in this attempt (`answers`). The country settles
    only on a record at a nation's level (agreement.placed), so that record
    is a nation's. None when they carry none or several, and for a value
    with no authority_id or no such answer (one settled in an earlier
    attempt or by a person)."""
    codes = {candidate.iso_code for answer in answers if answer.evidence is not None
        for candidate in answer.candidates
        if value.authority_id and candidate.authority_id == value.authority_id and candidate.iso_code}
    return codes.pop() if len(codes) == 1 else None


def _settling(task, answer, sources):
    """How the answer's cited place answers settle its place value
    (agreement.place_settling), or None. ``sources`` are the source answers
    the field received."""
    from .agreement import place_settling

    by_id = {item.evidence.id: item for item in sources if item.evidence is not None}
    cited = [by_id[i] for i in dict.fromkeys(answer.source_evidence_ids) if i in by_id]
    settled = answer.value if answer.value is not None else answer.literal
    return place_settling(task, answer.literal, settled, answer.authority_id, cited)


# A literal read from the transcript that is also another kind of field's text.
TAKEN = "This text, read from the transcript, is also the value found for {other}."
# A date whose year, taken from the next line (agreement.year_below), another field's settled text
# holds; and a field whose text holds the year a date settled first took from its next line (_taken).
YEAR_TAKEN = "The year this date takes from the next line is also in the value found for {other}."
YEAR_HELD = "This text holds the year the value found for {other} took from its next line."
# A value whose text runs on into a place read from the transcript, which
# overlaps it only partly and settles (_taken, _partly): e98a924c's
# collection code "CNHM. E Slope Mt.", the organiser's candidate, beside its
# precise location "E Slope Mt.\nMcKinley, Davao Prov.".
RUNS_INTO = "This text runs into the value found for {other}."
# A habitat read from the transcript over consecutive lines (agreement.GIVES_WAY) whose text another
# field's answer of the same attempt also gives, although that answer settled no value (_taken).
ANSWERED = "This text, read over consecutive lines, is also in the answer given for {other}."


class Taken(NamedTuple):
    """Why _taken sends a field to review: the field whose value holds its
    text, and whether that field is a place it only runs into (`partly`:
    RUNS_INTO) rather than one holding its text (TAKEN); `year` "mine" for a
    date whose year from the next line the other field holds (YEAR_TAKEN),
    "theirs" for a field holding the year a date settled first took from its
    next line (YEAR_HELD); `answer` for a habitat read over consecutive lines
    whose text the other field's answer gives without settling (ANSWERED)."""

    other: str
    partly: bool = False
    year: str = ""
    answer: bool = False


def _inside_a_token(text: str, index: int) -> bool:
    """Whether `index` falls between two letters or between two digits of the
    text: inside a word's letters ("trap" of "trapping") or a number's digits
    ("2" of "24")."""
    if not 0 < index < len(text):
        return False
    before, after = text[index - 1], text[index]
    return (before.isalpha() and after.isalpha()) or (before.isdigit() and after.isdigit())


def _starts(text: str, literal: str) -> list[int]:
    """Where the text writes the literal, each start."""
    found, at = [], text.find(literal)
    while at >= 0:
        found.append(at)
        at = text.find(literal, at + 1)
    return found


def _occurrences(literal: str, readings: Iterable[Reading]) -> frozenset[tuple[str, int, int]]:
    """Where the readings write the literal as whole tokens: (reading, start,
    end), each time it neither starts nor ends inside a word's letters or a
    number's digits (_inside_a_token). A settled "2" claims the "2" of "lot
    #2", never the "2" of "IV-24-48" (PR #300's review, finding 2)."""
    found = set()
    for reading in readings:
        start = reading.text.find(literal)
        while start >= 0:
            end = start + len(literal)
            if not (_inside_a_token(reading.text, start) or _inside_a_token(reading.text, end)):
                found.add((reading.name, start, end))
            start = reading.text.find(literal, start + 1)
    return frozenset(found)


def _candidate_spans(reading: Reading, candidate: Candidate) -> frozenset[tuple[str, int, int]]:
    """Where an organiser candidate's literal stands in its reading: inside
    each place its quote does, else wherever the reading writes it as whole
    tokens (_occurrences)."""
    text, found = reading.text, set()
    at = text.find(candidate.quote) if candidate.quote else -1
    while at >= 0:
        inner = candidate.quote.find(candidate.literal)
        while inner >= 0:
            found.add((reading.name, at + inner, at + inner + len(candidate.literal)))
            inner = candidate.quote.find(candidate.literal, inner + 1)
        at = text.find(candidate.quote, at + 1)
    return frozenset(found) or _occurrences(candidate.literal, [reading])


def _overlap(spans, others) -> bool:
    return any(name == other and start < other_end and other_start < end
        for name, start, end in spans for other, other_start, other_end in others)


# The layers of a value settled from the label: its text as written (G38's
# verbatim layer) or settled by its sources and checks. A derived value is
# computed, never read on the label, and the organiser's and the keyed-line
# parser's values have no layer.
SETTLED_LAYERS = frozenset({"verbatim", "settled"})


def _claims_text(key: str, value: FieldValue, human: frozenset[str]) -> bool:
    """Whether a stored value is settled, so its literal claims its text
    (_taken; rule A's organiser texts, mark_not_on_label): supported, with a
    literal, in a settled layer (SETTLED_LAYERS), or a person's decision that
    is not derived. An organiser's value, a value research did not settle and
    a derived value never claim text."""
    return (value.state == ValueState.SUPPORTED and bool(value.literal and value.literal.strip())
        and (value.layer in SETTLED_LAYERS or (key in human and value.layer != "derived")))


def _value_regions(value: FieldValue, readings: Sequence[Reading], evidence: Mapping[str, Evidence]) -> set:
    """The labels of a stored value: its source region, the regions of its
    label rows, and those of the readings it keeps a verbatim of or was
    settled by."""
    observed = {*value.verbatim_by_observation, *value.settled_observation_ids}
    return ({value.source_region_id} - {None}) | {evidence[i].region_id for i in value.evidence_ids
        if i in evidence and evidence[i].kind == "literal"} | {r.region_id for r in readings
        if r.observation_id in observed}


def _value_spans(value: FieldValue, readings: Sequence[Reading], evidence: Mapping[str, Evidence]):
    """Where a stored value's literal stands as whole tokens (_occurrences) in
    the readings of its labels (_value_regions)."""
    regions = _value_regions(value, readings, evidence)
    return _occurrences(value.literal, [r for r in readings if r.region_id in regions])


# The shortest text, edge punctuation aside, that _spelled_alike compares by
# one letter: shorter texts ("1a", "IV") are one letter from too many others.
MIN_NEAR_TEXT = 4


def _spelled_alike(first: str, second: str) -> bool:
    """Whether two literals are one reader's and another's spelling of the
    same text (_taken): after checks.collapse, letter case and the
    characters other than letters and digits at their edges aside ("J.
    Smyth," and "j. smyth"), they are the same, or, both MIN_NEAR_TEXT long
    or longer, one insertion, deletion or substitution apart
    (georef_locality.letters_apart)."""
    from specimen_digitization.application.georef_locality import letters_apart

    from .checks import collapse

    def bare(text: str) -> str:
        return re.sub(r"^[^\w]+|[^\w]+$", "", collapse(text)).casefold()

    one, other = bare(first), bare(second)
    if not one or not other:
        return False
    return one == other or (min(len(one), len(other)) >= MIN_NEAR_TEXT and letters_apart(one, other) == 1)


def _taken(run, tasks_by_key: Mapping[str, FieldTask], outcomes: Sequence[FieldOutcome],
        readings: Sequence[Reading], settled: Mapping[str, FieldValue]) -> dict[str, Taken]:
    """The fields whose resolved answer gives a literal its expert read in the
    transcript (agreement.literal_basis: TRANSCRIPT) when that same text is
    claimed for a field of another kind (agreement.may_share_text), each
    with that other field. The text is the literal's runs of whole words
    (agreement.written_runs) in the readings of the labels its answer
    names. Only a settled value claims text, where it overlaps that text in
    the same reading: another field's value this attempt's answers settle
    (`settled`: _first_pass, before this guard), wherever its literal stands
    as whole tokens (_occurrences) in the readings of the labels its answer
    names; or another field's value settled before this attempt or by a
    person (_claims_text), so, in the readings of its labels
    (_value_spans). An organiser candidate, an answer that settles nothing
    (refused, unsettled or failed) and a value no one settled never claim
    text (round 2 of the production test: the organiser's habitat "trap",
    whose expert found no habitat, held 105526328's collecting method
    "trap"). Which field such text belongs to is for a person: the field
    goes to review. A place inside the precise location, or an elevation
    copied to the other unit, is one kind; an elevation or a date inside
    the precise location is not. Two fields that both settle the same text
    from the transcript both go to review. On the units path a taxon owner
    decision B settles (_unmatched_taxon) is guarded as a resolved answer
    is, its literal and the readings it settled on as the answer's; so, on
    the units path, is the year a date's literal takes from the next line
    (agreement.year_below), its text that year's token in each reading.

    One overlap is the other way round: a place read from the transcript
    whose text another field, settled in this same attempt, overlaps only
    partly (_partly: at each overlap neither holds the other) stands, and
    that other field goes to review instead. A label line that begins with
    another field's text and runs on into the locality is read so by the
    place's expert, who leaves that text out, while the other field's
    answer runs into the locality's words: e98a924c's collection code
    "CNHM. E Slope Mt." (the organiser's candidate, the whole first line)
    beside its precise location "E Slope Mt.\\nMcKinley, Davao Prov." (run
    629f91eb on 616ae010). A place that holds another field's whole text,
    or lies wholly inside it, still yields, as does one beside a value
    settled before this attempt or by a person.

    A habitat this attempt's answer read from the transcript over consecutive lines
    (agreement.GIVES_WAY: a literal with a line break that is no whole organiser candidate,
    which only agreement.ACROSS_LINES lets the habitat hold; origin/main 3eb37c11 refused it
    as text read from the transcript on more than one line) claims no text against another field
    (lane H4, the coordinator's ruling of 2026-11-21 on review round 1 of #464): this guard
    decides every other field as if that habitat answer had settled nothing. Its own text is
    still guarded, and more widely: it goes to review where another kind of field's settled
    text overlaps it (TAKEN; RUNS_INTO where a value this attempt settles overlaps it only
    partly), and where the literal of another kind of field's resolved answer
    of this attempt does, whole tokens in the readings of the labels that answer names,
    although that answer settles nothing (ANSWERED). A habitat on one line, and one that is a
    whole organiser candidate, claim text as before; so does a habitat an earlier attempt
    settled, over consecutive lines or not, as any value settled before this attempt does."""
    from .agreement import (
        FIELD_KINDS,
        GIVES_WAY,
        TRANSCRIPT,
        literal_basis,
        may_share_text,
        written_runs,
        year_below,
    )

    evidence = {item.id: item for item in run.evidence}
    by_name = {reading.name: reading for reading in readings}
    researched = {outcome.key for outcome in outcomes}
    human = human_keys(run)
    claims: list[tuple[str, frozenset]] = []
    mine: dict[str, frozenset] = {}
    # Each claim's literal and labels, and each answer's literal and labels:
    # another reader's spelling of a claimed text on the same label is taken
    # too (_spelled_alike; t1-329, the real-run measurement of 2026-10-25).
    claim_texts: list[tuple[str, str, set]] = []
    mine_texts: dict[str, tuple[str, set]] = {}
    # The dates whose text in `mine` is the year they take from the next line.
    borrowed: set[str] = set()
    # Where each resolved answer's literal stands, whatever its basis and whether or not it
    # settles: the text a habitat read over consecutive lines gives way to (`silent`).
    answered: dict[str, frozenset] = {}
    for outcome in outcomes:
        answer = outcome.answer
        if outcome.failure is not None or answer is None:
            continue
        value = settled.get(outcome.key)
        if value is not None and value.literal:
            named = [by_name[n] for n in dict.fromkeys(answer.reading_names)
                if n in by_name and value.literal in by_name[n].text]
            regions = {r.region_id for r in named} or {r.region_id for r in readings if value.literal in r.text}
            claims.append((outcome.key, _occurrences(value.literal, [r for r in readings if r.region_id in regions])))
            claim_texts.append((outcome.key, value.literal, regions))
        literal = answer.literal
        names = answer.reading_names
        if (outcome.key == "taxon" and answer.outcome == "sources_cannot_resolve" and value is not None
                and value.reason.startswith(UNMATCHED)):
            # Owner decision B's value (_unmatched_taxon) settles text as a resolved answer
            # does, so it is guarded as one (WP 2.T, round 1 of #438's review).
            literal = value.literal
            observed = {value.source_observation_id, *value.settled_observation_ids, *value.verbatim_by_observation}
            names = [r.name for r in readings if r.observation_id in observed or r.region_id == value.source_region_id]
        elif answer.outcome != "resolved":
            continue
        if not literal or not literal.strip():
            continue
        named = [by_name[n] for n in dict.fromkeys(names) if n in by_name and literal in by_name[n].text]
        task = tasks_by_key.get(outcome.key)
        if task is not None and named:
            answered[outcome.key] = _occurrences(literal,
                [r for r in readings if r.region_id in {n.region_id for n in named}])
        if task is not None and named and literal_basis(task, readings, literal, named) == TRANSCRIPT:
            regions = {r.region_id for r in named}
            mine[outcome.key] = frozenset((r.name, start, end) for r in readings if r.region_id in regions
                for start, end in written_runs(outcome.key, r.text, literal))
            mine_texts[outcome.key] = (literal, regions)
            answered[outcome.key] |= mine[outcome.key]
        elif task is not None and named and (below := year_below(task, readings, literal, named)):
            # The year a date's literal takes from the next line (agreement.year_below)
            # is text the organiser gave no field: another field's settled text on it takes it, as text
            # read from the transcript is taken (plan WP 2.4, the coordinator's condition (e)).
            regions = {r.region_id for r in named}
            mine[outcome.key] = frozenset((r.name, start + len(below[0]) + 1, start + len(literal))
                for r in readings if r.region_id in regions for start in _starts(r.text, literal))
            mine_texts[outcome.key] = (literal, regions)
            borrowed.add(outcome.key)
    for key, value in run.fields.items():
        if key not in researched and _claims_text(key, value, human):
            claims.append((key, _value_spans(value, readings, evidence)))
            claim_texts.append((key, value.literal, _value_regions(value, readings, evidence)))
    # The fields whose answer of this attempt, read from the transcript over consecutive lines,
    # claims no text against another field (the docstring's last paragraph).
    silent = {key for key, (literal, _) in mine_texts.items()
        if key in GIVES_WAY and key not in borrowed and "\n" in literal}
    taken: dict[str, Taken] = {}
    yielded: dict[str, str] = {}
    for key, spans in mine.items():
        place = FIELD_KINDS.get(key) == "place"
        partial, other, runs_into = [], None, False
        for (claimant, theirs), (_, their_text, their_regions) in zip(claims, claim_texts, strict=True):
            if (claimant == key or claimant in silent or may_share_text(key, claimant)
                    or not _overlap(spans, theirs)):
                continue
            if _keeps_an_elevation(key, *mine_texts[key], claimant, their_text, their_regions):
                continue
            if place and claimant in settled and _partly(spans, theirs):
                partial.append(claimant)
                continue
            other = claimant
            # A habitat that gives way to a value this attempt settles and overlaps only partly
            # runs into it, as the reviewed head 3df404ea said of one beside a place (RUNS_INTO).
            runs_into = key in silent and claimant in settled and _partly(spans, theirs)
            break
        if other is None:
            literal, regions = mine_texts[key]
            other = next((claimant for claimant, text, theirs in claim_texts if claimant != key
                and claimant not in silent and not may_share_text(key, claimant) and regions & theirs
                and _spelled_alike(literal, text)), None)
        if other is not None:
            taken[key] = Taken(other, partly=runs_into, year="mine" if key in borrowed else "")
        else:
            for claimant in partial:
                yielded.setdefault(claimant, key)
    for claimant, key in yielded.items():
        # The place that stands is the field it runs into (RUNS_INTO), even
        # when its own text read from the transcript also met that place.
        if claimant not in taken or taken[claimant].other == key:
            taken[claimant] = Taken(key, partly=True)
    for key in sorted(silent - taken.keys()):
        other = next((other for other, theirs in answered.items() if other != key
            and not may_share_text(key, other) and _overlap(mine[key], theirs)), None)
        if other is not None:
            taken[key] = Taken(other, answer=True)
    # A date an earlier attempt settled on a year it took from the next line keeps that year: a
    # field this attempt settles on text over it is taken, whatever its basis, as within one
    # attempt (the coordinator's ruling on #444's round 1: whichever settled first).
    for key, years in _borrowed_years(run, readings, evidence, researched, human).items():
        for claimant, theirs in claims:
            if (claimant in settled and claimant not in taken and claimant != key
                    and not may_share_text(claimant, key) and _overlap(theirs, years)):
                taken[claimant] = Taken(key, year="theirs")
    return taken


def _borrowed_years(run, readings: Sequence[Reading], evidence: Mapping[str, Evidence], researched,
        human) -> dict[str, frozenset]:
    """On the units path, each date field settled before this attempt (not researched in it) on a
    literal that takes its year from the next line (agreement.year_below, against the organiser's
    candidates the run keeps), with that year's token in each reading of its labels: (reading,
    start, end), as _taken's spans are."""
    from .agreement import DATE_FIELDS, year_below

    found: dict[str, frozenset] = {}
    stored = None
    for key in DATE_FIELDS:
        value = run.fields.get(key)
        if key in researched or value is None or not _claims_text(key, value, human) or "\n" not in value.literal:
            continue
        stored = _candidates(run, readings) if stored is None else stored
        regions = _value_regions(value, readings, evidence)
        named = [r for r in readings if r.region_id in regions and value.literal in r.text]
        task = FieldTask(key=key, mandatory=False, current=value, candidates=tuple(stored.get(key, ())), tools=())
        below = year_below(task, readings, value.literal, named) if named else None
        if below is not None:
            found[key] = frozenset((r.name, start + len(below[0]) + 1, start + len(value.literal))
                for r in readings if r.region_id in regions for start in _starts(r.text, value.literal))
    return found


def _keeps_an_elevation(key: str, literal: str, regions: set, claimant: str, text: str, theirs: set) -> bool:
    """On the units path (_taken), whether a precise location and an elevation field share the
    elevation's text by the ontology's rule precise_location_extent (plan WP 2.3b): the precise
    location's literal keeps an elevation (agreement.elevation_kept) whose text is, after
    collapse, the elevation field's literal, on a label both are read from. Either may be the
    answer read from the transcript, the other the value that claims its text."""
    from .agreement import ELEVATION_INSIDE, FIELD_UNITS, collapse, elevation_kept

    if key == ELEVATION_INSIDE and claimant in FIELD_UNITS:
        place, height = literal, text
    elif claimant == ELEVATION_INSIDE and key in FIELD_UNITS:
        place, height = text, literal
    else:
        return False
    kept = elevation_kept(place)
    return kept is not None and collapse(kept) == collapse(height) and bool(regions & theirs)


def _settled_elevations(run, settled: Mapping[str, FieldValue], readings: Sequence[Reading],
        researched: Collection[str], human: frozenset[str]) -> dict[str, set[str]]:
    """The literals the elevation fields settle, by label, on the units path, which a precise
    location read from those labels may keep (agreement.literal_refusal's `elevations`): the
    values this attempt's answers settle (`settled`: _first_pass, less the fields _taken takes)
    and those of the fields it
    does not research that claim their text (_claims_text: settled before, or a person's), each
    under the labels of its value (_value_regions)."""
    from .agreement import FIELD_UNITS

    evidence = {item.id: item for item in run.evidence}
    values = [settled[key] for key in FIELD_UNITS if key in settled]
    values += [run.fields[key] for key in FIELD_UNITS if key not in researched and key in run.fields
        and _claims_text(key, run.fields[key], human)]
    found: dict[str, set[str]] = {}
    for value in values:
        if value.literal:
            for region in _value_regions(value, readings, evidence):
                found.setdefault(region, set()).add(value.literal)
    return found


def _partly(spans, others) -> bool:
    """Whether the spans overlap the others only partly: some overlap, in the
    same reading, and at each neither holds the other (_taken)."""
    pairs = [(start, end, other_start, other_end) for name, start, end in spans
        for other, other_start, other_end in others if name == other and start < other_end and other_start < end]
    return bool(pairs) and all(not (other_start <= start and end <= other_end) and not (start <= other_start
        and other_end <= end) for start, end, other_start, other_end in pairs)


def _taken_value(task, outcome, taker: Taken, evidence) -> FieldValue:
    """A field whose text from the transcript another kind of field claims
    (_taken): unresolved, for a person, with the reason naming that field;
    or a field whose text runs into a place that settles (`taker.partly`),
    whose reason says so (RUNS_INTO; round 1 of #380's review, finding 1:
    the collection code's candidate was neither read from the transcript
    nor the precise location's value)."""
    from .prompts import FIELD_LABELS

    answer = outcome.answer
    cited = [e for e in answer.source_evidence_ids if e in evidence and evidence[e].kind != "literal"]
    reason = (RUNS_INTO if taker.partly else ANSWERED if taker.answer
        else {"mine": YEAR_TAKEN, "theirs": YEAR_HELD}.get(taker.year, TAKEN)).format(
        other=FIELD_LABELS.get(taker.other, taker.other))
    return _unsettled(task, ValueState.UNRESOLVED, literal=task.current.literal, cited=cited,
        reason=f"{reason} {answer.explanation}")


NEAR_SPELLING_RULES = "field-research-places-v1"
# The locator of a settled place value's abbreviation row: the field, then
# the expansion its source was asked (_place_basis).
ABBREVIATION_LOCATOR = "abbreviation:{key}:{expansion}"


def _expansions(key: str, value: FieldValue, rows: Mapping[str, Evidence]) -> list[str]:
    """The expansions a settled place value settled through: those its
    abbreviation rows name (_place_basis), which a parent may name it by
    (agreement.lies_in)."""
    prefix = ABBREVIATION_LOCATOR.format(key=key, expansion="")
    return [row.locator.removeprefix(prefix) for row in (rows.get(i) for i in value.evidence_ids)
        if row is not None and row.kind == "rule" and row.locator and row.locator.startswith(prefix)]


def _place_basis(run, task, answer, sources, value: FieldValue) -> None:
    """What a settled place value's basis adds (agreement.place_settling): for
    a lookup of an expansion the literal abbreviates (the letter rule,
    abbreviations.fit), one rule row naming the abbreviation, the expansion
    and how its letters fit, cited by the value as support (no stored record,
    so it is never projected); for a lookup of the candidate's own name one
    letter from the label's text, which settled only on G34's whole condition
    (_misfit), a warning finding beside the record, naming the deciding
    answers, which never routes it (RunFinding). The value keeps the label's
    spelling as its literal (G27)."""
    from .abbreviations import fit, shown
    from .agreement import ABBREVIATION, NEAR_SPELLING, PLACE_VALUE_FIELDS, asked_name

    if task.key not in PLACE_VALUE_FIELDS:
        return
    by_id = {item.evidence.id: item for item in sources if item.evidence is not None}
    cited = [by_id[i] for i in dict.fromkeys(answer.source_evidence_ids) if i in by_id]
    found = _settling(task, answer, sources)
    basis = found.basis if found is not None else None
    if basis == ABBREVIATION:
        expansion = asked_name(found.answer)
        pairs = fit(answer.literal, expansion)
        row = Evidence(kind="rule", source=SOURCE,
            locator=ABBREVIATION_LOCATOR.format(key=task.key, expansion=expansion),
            excerpt=(f'{task.key}: "{answer.literal}" abbreviates "{expansion}", the name '
                f'{found.answer.source_id} was asked: its letters fit the words in order '
                f'({shown(pairs)}; field_research.abbreviations)'))
        run.evidence.append(row)
        value.evidence_ids.append(row.id)
        value.evidence_relations[row.id] = "supports"
    elif basis == NEAR_SPELLING:
        code = f"near_spelling:{task.key}"
        if not any(f.reason_code == code for f in run.findings):
            run.findings.append(RunFinding(rule_id="near_spelling", rule_version=NEAR_SPELLING_RULES,
                severity="warning", field_key=task.key, reason_code=code,
                evidence_ids=[item.evidence.id for item in cited]))


TRANSCRIPT_RULES = "field-research-transcript-v1"
# Set while _first_pass applies the answers to a copy of the run: no Logfire
# event is made for a value that pass settles (_from_the_transcript).
_FIRST_PASS: ContextVar[bool] = ContextVar("field_research_first_pass", default=False)
# True only inside _first_pass, the application on a copy whose settled values the guard on shared
# text reads (_taken). There the habitat's heading refusal (agreement.HOST_HEADING) is left out, and
# the precise location's (agreement.LOCALITY_HEADING, lane LOC1) the same way, so
# where a RESOLVED habitat answer that starts with the heading reaches the step (a recorded answer
# applied again, a test, a rig's dry run), it settles on the copy as on origin/main 3eb37c11 and
# claims in the guard the text it claimed there; the application to the record refuses it, so
# that answer settles no Habitat on a literal that starts with the heading. A refused Habitat is
# unresolved and keeps the literal the organiser gave it, heading and all, as after any refused
# answer, so the app can show "Unresolved" beside such a text (lane H4, rounds 2 and 3 of #464's
# review; the run-the-code reviewer ran it). It does NOT act on
# the resolver's path: there the expert's own check refuses such an answer and sends the expert
# back, and where no later RESOLVED answer of that attempt passes the check (the expert repeats
# the heading, or its later resolved answers are refused for another reason, or it answers that
# the sources cannot resolve it, which the check does not refuse and which stands as the
# outcome) the Habitat does not settle and claims nothing, where origin/main
# would have settled the first answer if its other checks pass (rounds 3 and 4; a stated limit by
# the coordinator's ruling of 2026-11-21; the repeating case is pinned in
# tests/field_research/test_habitat_changes_no_other_field.py). A re-ask's trial (reask._trial)
# sets _FIRST_PASS for the whole application and not this, so its final application refuses as
# the record's does.
_BEFORE_GUARD: ContextVar[bool] = ContextVar("field_research_before_guard", default=False)


def transcript_code(key: str) -> str:
    """The reason code of a value whose literal its expert read in the
    transcript itself, not an organiser candidate."""
    return f"transcript_literal:{key}"


def _from_the_transcript(run, key: str, named: Sequence[Reading], rows: Sequence[str]) -> None:
    """Mark a value whose literal its expert read in the transcript itself
    (agreement.TRANSCRIPT): an info finding beside the record,
    `transcript_literal:<field>`, citing the label rows of the readings it
    names (a RunFinding never routes the record), and one Logfire event that
    names the field and those readings, never their text."""
    code = transcript_code(key)
    if not any(f.reason_code == code for f in run.findings):
        run.findings.append(RunFinding(rule_id="transcript_literal", rule_version=TRANSCRIPT_RULES,
            severity="info", field_key=key, reason_code=code, evidence_ids=list(rows)))
    if not _FIRST_PASS.get():
        logfire.info("field_research literal read from the transcript: {field_key}", field_key=key,
            reading_names=[reading.name for reading in named], literal_basis="transcript")


# The lane's own record of a habitat research settled on text read from the transcript over
# consecutive lines (lane H4, ruling R5 of round 6 of #464's review; _over_lines): in
# run.dependencies, per field, a digest of the value as _settled made it. A test of the stored
# VALUE: no per-field history (the finding transcript_literal:<field>, Run.person_decided_fields)
# takes part, since each outlives the value it was written for.
#
# The entry's lifetime:
# - WRITTEN by _settled, for a field in agreement.GIVES_WAY, where it settles a literal read from
#   the transcript that holds a line break: the field's entry is the digest of that value.
# - REMOVED by _settled where it settles the field any other way (a literal on one line, a whole
#   organiser candidate), and by second_opinion.decided for the field a person decides at the
#   decision endpoint (withdraw_over_lines).
# - NOT removed where an attempt or a re-parse leaves the field with no _settled call: unsettled
#   (unresolved, ambiguous), absent (the label lacks it) or taken by the guard. The entry then
#   stays and is stale: it names no stored value unless literal and every verbatim are the same
#   text again (_over_lines compares digests).
# - The key itself is removed when its last entry is, and does not survive the pin of a run's
#   dependencies (Workflow's step pin_dependencies replaces the whole mapping, before any field
#   of the run is researched). A run that NEVER held such a habitat has no such key; a run that
#   held one may keep the key after the value is gone, as above.
OVER_LINES = "field_research_over_lines"


def _value_digest(value: FieldValue) -> str:
    """The digest of a value's literal and of each reader's verbatim of it."""
    parts = [value.literal or "", *(f"{reader}\x00{text or ''}"
        for reader, text in sorted((value.verbatim_by_observation or {}).items()))]
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()


def _over_lines_marks(run) -> dict[str, str]:
    held = (getattr(run, "dependencies", None) or {}).get(OVER_LINES)
    return dict(held) if isinstance(held, Mapping) else {}


def _note_over_lines(run, key: str, value: FieldValue | None) -> None:
    """Set the field's entry of OVER_LINES to the digest of `value`, or remove it (`value` None).
    For a field in agreement.GIVES_WAY only. The mapping is replaced, never changed in place (a
    copy of the run may share the old one), and the key is removed when its last entry is. When
    this is called, and when it is not, so that an entry stays behind: the comment at
    OVER_LINES."""
    from .agreement import GIVES_WAY

    if key not in GIVES_WAY:
        return
    marks = _over_lines_marks(run)
    if value is None and key not in marks:
        return
    marks.pop(key, None)
    if value is not None:
        marks[key] = _value_digest(value)
    if marks:
        run.dependencies[OVER_LINES] = marks
    else:
        run.dependencies.pop(OVER_LINES, None)


def withdraw_over_lines(run, key: str) -> None:
    """A person decided the field at the decision endpoint (second_opinion.decided, which every
    deciding kind reaches): the value is the person's from then until research settles the field
    again, so the field's entry of OVER_LINES is removed."""
    _note_over_lines(run, key, None)


def _settled(run, task, outcome, *, by_name, evidence, asset_id, blobs, date_rules=None) -> FieldValue | None:
    """A resolved answer as a supported value, or None when its literal is not in
    the readings it names (the experts' check, repeated here). A literal the
    expert read in the transcript itself (agreement.TRANSCRIPT) is marked so
    (_from_the_transcript)."""
    from .agreement import TRANSCRIPT, literal_basis
    from .checks import collapse

    answer = outcome.answer
    literal = answer.literal
    if not literal or not literal.strip():
        return None
    named = [by_name[n] for n in dict.fromkeys(answer.reading_names) if n in by_name and literal in by_name[n].text]
    if not named:
        return None
    profile = declared_profile_of(run)
    catalogue_rule = profile.catalogue_number if profile is not None else None
    text_field = profile is not None and profile.field_spec(task.key).kind == "text"
    identifier = profile is not None and task.key == contracts.catalogue_field(profile)
    checked_number = None
    if identifier:
        results = [result for _, result in _check_results(task.key, task.tools, literal,
            texts=[reading.text for reading in by_name.values()], date_rules=date_rules,
            catalogue_rule=catalogue_rule) if result.status == LookupStatus.SUCCESS]
        if len(results) != 1 or len(results[0].values) != 1:
            return None
        [checked_number] = results[0].values
        if answer.value not in (None, checked_number) or answer.authority_id is not None:
            return None
    transcript = literal_basis(task, tuple(by_name.values()), literal, named) == TRANSCRIPT
    # The collectors' name is cited where its row locates it, without the marker of its role
    # (the ontology's notation collected_by): the organiser's row may locate the name with the
    # marker, and its line keeps the marker as evidence of the role.
    from .ontology_checks import ROLE_FIELD, ROLE_NOTATION, plain_name, role_beside

    named_only = task.key == ROLE_FIELD
    relations: dict[str, str] = {}
    for reading in named:
        own = [e for e in task.current.evidence_ids if e in evidence and evidence[e].kind == "literal"
            and evidence[e].region_id == reading.region_id
            and reading.observation_id in evidence[e].observation_ids and literal in evidence[e].excerpt
            and (not named_only or _locates(evidence[e], reading, literal))]
        if not own:
            row = _literal_row(task.key, reading, literal, asset_id, blobs, transcript=transcript)
            run.evidence.append(row)
            evidence[row.id] = row
            own = [row.id]
        relations.update(dict.fromkeys((e for e in own if e not in relations), "supports"))
    if transcript:
        _from_the_transcript(run, task.key, named, list(relations))
    # Every other reader's organiser row stays cited: the same text supports the
    # value, a different text contradicts it and is kept as evidence (G19, G20).
    for candidate in task.candidates:
        if candidate.evidence_id in evidence and candidate.evidence_id not in relations:
            same = collapse(candidate.literal) == collapse(literal)
            relations[candidate.evidence_id] = "supports" if same else "contradicts"
    regions = {r.region_id for r in named}
    settled_by = {r.observation_id for r in named}
    others = [(by_name[c.reading], c.literal) for c in task.candidates if c.reading in by_name
        and by_name[c.reading].input_source == "raw_reading" and by_name[c.reading].region_id in regions
        and by_name[c.reading].observation_id not in settled_by and collapse(c.literal) != collapse(literal)]
    cited = [e for e in answer.source_evidence_ids if e in evidence and evidence[e].kind != "literal"]
    for evidence_id in cited:
        if text_field:
            relations[evidence_id] = "supports"
        else:
            relations[evidence_id] = "decides" if evidence[evidence_id].source in DECIDING_SOURCES else "supports"
    value = checked_number if identifier else answer.value if answer.value not in (None, literal) else None
    parsed, normalized = literal, None
    if identifier or value is not None and set(task.tools) & CHECKS:
        parsed = value
        if identifier or not any(evidence[e].kind in {"authority", "authority_selection", "derived"}
                and value in evidence[e].excerpt for e in cited):
            row = _check_row(task.key, task.tools, literal, value, texts=[r.text for r in by_name.values()],
                date_rules=date_rules, asset_id=asset_id, blobs=blobs, catalogue_rule=catalogue_rule)
            if row is not None:
                run.evidence.append(row)
                evidence[row.id] = row
                relations[row.id] = "supports"
    elif value is not None:
        normalized = value
    reason = answer.explanation
    if named_only and plain_name(literal) and (marker := next((found for reading in named
            if (at := reading.text.find(literal)) >= 0
            and (found := role_beside(reading.text, at, at + len(literal)))), None)):
        reason = (f"{reason} The marker {marker!r} beside the name says its role, collected by (notation "
            f"{ROLE_NOTATION}): the name is settled without it.")
    # A field no source or check supplies is the label's text as written (G38's
    # verbatim layer); any other is settled by its sources and checks.
    settled = FieldValue(state=ValueState.SUPPORTED, literal=literal, parsed=parsed, normalized=normalized,
        authority_id=answer.authority_id, evidence_ids=list(relations), evidence_relations=relations,
        reason=reason, layer=("verbatim" if profile is not None and profile.field_spec(task.key).kind == "text"
                             else "settled" if task.tools else "verbatim"),
        **_lineage(named, literal, others))
    # A habitat read from the transcript over consecutive lines is marked as this value; any other
    # habitat this settles (a whole organiser candidate, a literal on one line) removes the mark.
    _note_over_lines(run, task.key, settled if transcript and "\n" in literal else None)
    return settled


def _locates(row: Evidence, reading: Reading, literal: str) -> bool:
    """Whether a label row's locator (organiser.parse_locator) places exactly the literal in the
    reading's text."""
    from specimen_digitization.application.organiser import parse_locator

    found = parse_locator(row.locator)
    return found is not None and reading.text[found.literal_start:found.literal_end] == literal


# Where the organiser's value came from (data contract 4.3, G27, G28).
LINEAGE = ("input_source", "source_region_id", "source_observation_id", "verbatim_by_observation",
    "input_source_by_observation", "settled_observation_ids")


def _unsettled(task, state, *, literal=None, cited=(), reason) -> FieldValue:
    """A value research did not settle: the organiser's rows stay cited, with the
    sources the expert cited beside them, and the reason says why. Its lineage
    stays too, so each reader's verbatim is a candidate a person can choose
    (projection._fields); a field the label lacks has none."""
    relations = dict.fromkeys(cited, "supports")
    ids = list(dict.fromkeys([*task.current.evidence_ids, *cited]))
    lineage = {} if state == ValueState.NOT_PRESENT else {
        name: getattr(task.current, name) for name in LINEAGE}
    return FieldValue(state=state, literal=literal, evidence_ids=ids, evidence_relations=relations,
        reason=reason, **lineage)


def _field_value(run, task, outcome, *, readings, by_name, evidence, asset_id, blobs, date_rules=None,
        sources: Sequence[SourceAnswer] = (), places, pending=frozenset(), final=False,
        decision: dict | None = None, received: Mapping[str, Sequence[SourceAnswer]] | None = None,
        elevations=None) -> FieldValue:
    """The field's value from its outcome. ``decision`` collects, as codes,
    which of the step's checks refused a resolved answer ("refusal") and which
    rule decided it ("rule"), for the field's trace (trace_fields). A
    resolved or several_possibilities answer for a field whose
    parts lie on different labels (field_parts) is ambiguous, with each
    label's parts in its reason and their texts as its options (rule PARTS).
    ``received`` holds the source answers of every field, by field (_misfit);
    ``elevations`` the elevation literals settled by label (_refusal)."""
    decision = {} if decision is None else decision
    answer = outcome.answer
    current = task.current
    if task.key in NO_APPROVED_AUTHORITY:
        # research_harness.evidence.missing_irn_resolution: unresolved, no party.
        decision["rule"] = "irn_nonblocking_exception"
        return FieldValue(state=ValueState.UNKNOWN, evidence_ids=list(current.evidence_ids),
            reason=IRN_REASON)
    cited = [e for e in (answer.source_evidence_ids if answer else ()) if e in evidence
        and evidence[e].kind != "literal"]
    if outcome.failure is not None or answer is None:
        reason = FIELD_REASONS.get(outcome.failure, FIELD_REASONS[None])
        if final and outcome.failure == "source_unavailable":
            decision["rule"] = "unreachable_on_last_attempt"
            reason = _unreachable_reason(run, outcome)
        elif final and outcome.failure == "timeout":
            decision["rule"] = "timed_out_on_last_attempt"
            reason = _timeout_reason(run)
        return _unsettled(task, ValueState.UNRESOLVED, literal=current.literal, cited=cited, reason=reason)
    profile = declared_profile_of(run)
    if profile is not None and task.key == contracts.catalogue_field(profile):
        if answer.outcome == "resolved" and profile.catalogue_number.read(answer.literal or "") is None:
            decision["refusal"] = "catalog_number_validator"
            return _unsettled(task, ValueState.UNRESOLVED, cited=cited,
                reason="The profile's catalogue rule refuses the literal. " + answer.explanation)
        # Different catalogue numbers never select or merge each other, even when
        # one reading has stronger backing than another.
        alternatives = list(dict.fromkeys(candidate.literal for candidate in task.candidates
            if profile.catalogue_number.read(candidate.literal) is not None))
        alternatives += [text for text in task.current.verbatim_by_observation.values()
            if profile.catalogue_number.read(text) is not None and text not in alternatives]
        # Every whole number the readings write counts, offered by the organiser or not
        # (CatalogueNumberRule.numbers, the scan the expert's own check runs).
        written = {number for reading in readings for line in reading.text.splitlines()
            for _, _, number in profile.catalogue_number.numbers(line)}
        if len({profile.catalogue_number.read(text) for text in alternatives} | written) > 1:
            decision["refusal"] = "catalogue_numbers_differ"
            return _unsettled(task, ValueState.AMBIGUOUS, cited=cited,
                reason=NUMBERS_DIFFER + " Options: " + "; ".join(alternatives) + ".")
        # The expert's own refusals, on the answer about to be stored: an answer the settlement
        # rule made from the expert's options never passed the expert's check of a resolved one.
        if answer.outcome == "resolved":
            from .checks import catalogue_refusal

            refusal = catalogue_refusal(profile.catalogue_number, answer.literal or "",
                [reading.text for reading in readings], profile.field_spec(task.key).headings)
            if refusal is not None:
                decision["refusal"] = refusal[0]
                return _unsettled(task, ValueState.UNRESOLVED, cited=cited,
                    reason=f"{refusal[1]} {answer.explanation}")
    if (answer.outcome in ("resolved", "several_possibilities")
            and (parts := field_parts(task.key, readings))):
        # Spec section 4, "Parts on different labels" (plan WP 2.4): a field whose parts lie on
        # different labels settles neither on one label's part nor on a text no label writes,
        # whatever its expert answered; _settlement marks it on each label that writes a part.
        decision["rule"] = PARTS
        return _unsettled(task, ValueState.AMBIGUOUS, cited=cited, reason=_parts_reason(parts, readings, answer))
    if answer.outcome == "resolved":
        text_field = profile is not None and profile.field_spec(task.key).kind == "text"
        deciding = None
        if text_field:
            from .declared_sources import deciding_answer

            if answer.value is not None and (profile.field_spec(task.key).sources or answer.value != answer.literal):
                decision["refusal"] = "text_must_be_literal"
                return _unsettled(task, ValueState.UNRESOLVED, cited=cited,
                    reason="A text field keeps value empty and the label's wording exactly. " + answer.explanation)
            if answer.authority_id:
                deciding = deciding_answer(profile.field_spec(task.key), answer, sources)
                if deciding is None or evidence.get(deciding.evidence.id) != deciding.evidence:
                    decision["refusal"] = "text_authority_not_supported"
                    return _unsettled(task, ValueState.UNRESOLVED, cited=cited,
                        reason="The cited source does not support this text field's authority. " + answer.explanation)
        reconciled = not text_field and outcome.finalized_without_model and answer.explanation.startswith(
            "Resolved by location reconciliation:")
        if not reconciled:
            refused = _refusal(replace(task, tools=()) if text_field else task, answer,
                readings=readings, by_name=by_name, sources=() if text_field else sources,
                elevations=elevations, date_rules=date_rules,
                one_number=(profile.catalogue_number.read if profile is not None
                    and task.key == contracts.catalogue_field(profile) else None))
            if refused is not None:
                decision["refusal"] = refusal_code(refused.reason)
                # A pick between readers no source settles is ambiguous; a value no
                # decided transcript or place source supports is unresolved.
                if refused.differ:
                    alternatives = refused.options
                    if profile is not None and not alternatives:
                        from .agreement import candidates_by_reading

                        alternatives = tuple(dict.fromkeys(text for texts in candidates_by_reading(task, readings).values()
                            for text in texts.values()))
                    options = f" Options: {'; '.join(alternatives)}." if alternatives else ""
                    return _unsettled(task, ValueState.AMBIGUOUS, cited=cited,
                        reason=f"{refused.reason} {answer.explanation}{options}")
                return _unsettled(task, ValueState.UNRESOLVED, literal=current.literal, cited=cited,
                    reason=f"{refused.reason} {answer.explanation}")
        if not reconciled:
            misfit = _misfit(run, task, answer, sources=sources, readings=readings, by_name=by_name,
                places=places, pending=pending, received=received)
            if misfit is not None:
                decision["refusal"] = refusal_code(misfit.reason)
                return _unsettled(task, ValueState.UNRESOLVED, literal=current.literal, cited=cited,
                    reason=f"{misfit.reason} {answer.explanation}")
        else:
            decision["rule"] = "location_reconciliation"
        settled = _settled(run, task, outcome, by_name=by_name, evidence=evidence, asset_id=asset_id,
            blobs=blobs, date_rules=date_rules)
        if settled is not None:
            if text_field and deciding is not None:
                settled.evidence_relations[deciding.evidence.id] = "decides"
            _place_basis(run, task, answer, sources, settled)
            return settled
        decision["refusal"] = "literal_not_in_readings"
        return _unsettled(task, ValueState.UNRESOLVED, literal=current.literal, cited=cited,
            reason="The answer's literal is not in the readings it names. " + answer.explanation)
    if answer.outcome == "label_lacks_value":
        return _unsettled(task, ValueState.NOT_PRESENT, cited=cited, reason=answer.explanation)
    if answer.outcome == "several_possibilities":
        options = [o for o in dict.fromkeys(answer.options) if o and o.strip()]
        if union := _unsettled_options(task, readings, sources, answer=answer):
            # Rule 6 (P7): where a label none of whose candidates has a backing is
            # left, the options are its readers' texts and the answer's, as for
            # sources_cannot_resolve below.
            decision["rule"] = "rule_unsettled"
            options = union
        reason = answer.explanation + (" Options: " + "; ".join(options) + "." if options else "")
        return _unsettled(task, ValueState.AMBIGUOUS, cited=cited, reason=reason)
    # sources_cannot_resolve: a taxon that names no genus clears as written,
    # unmatched (owner decision B); otherwise the label's text stays when a
    # reading writes it.
    if task.key == "taxon":
        why: list[str] = []
        unmatched = _unmatched_taxon(run, task, outcome, readings=readings, by_name=by_name, evidence=evidence,
            asset_id=asset_id, blobs=blobs, sources=sources, why=why)
        decision["rule"] = ("B_unmatched_taxon" if unmatched is not None
            else "B_declined:" + (why[0] if why else "unknown"))
        if unmatched is not None:
            return unmatched
    if not outcome.fallback and (options := _unsettled_options(task, readings, sources, answer=answer)):
        # Rule 6: an expert's sources_cannot_resolve on a label none of whose
        # candidates has a backing leaves the field ambiguous, its readers' texts the options,
        # as several_possibilities stores it. The resolver's fallback is no answer of the expert's.
        decision["rule"] = "rule_unsettled"
        return _unsettled(task, ValueState.AMBIGUOUS, cited=cited,
            reason=answer.explanation + " Options: " + "; ".join(options) + ".")
    literal = answer.literal if answer.literal and any(answer.literal in r.text for r in readings) else current.literal
    reason = answer.explanation
    if outcome.fallback and outcome.rejected:
        reason = f"{reason} {_rejected_note(outcome.rejected)}"
    return _unsettled(task, ValueState.UNRESOLVED, literal=literal, cited=cited, reason=reason)


def _rejected_note(rejected: Sequence[tuple[str, str | None]]) -> str:
    """The sentence an unresolved field's reason ends with when every answer
    its expert gave was refused by its checks (FieldOutcome.rejected, census cause H1): each
    refused literal with the check that refused it, in the order given. It changes no state,
    and the field's reason is never sent to a model."""
    shown = "; ".join(f"{literal!r} by {check}" if literal else f"an answer with no literal by {check}"
        for check, literal in rejected)
    return f"Refused answers: {shown}."


def _unsettled_options(task, readings, sources: Sequence[SourceAnswer], *, answer) -> list[str]:
    """On the units path (rule 6), with the answer's literal and options offered to every
    label (agreement.labels_by_rule): the union of the readers' texts at the places of the
    labels none of whose candidates has a backing (candidates in reading order, then the
    texts no candidate holds, Label.blocked) and the answer's options, letter case and
    spacing aside; empty when there is no such label."""
    from .agreement import SOURCE_IDS, agreement_key, labels

    tools = frozenset(task.tools) & SOURCE_IDS
    given = [option for option in dict.fromkeys(answer.options) if option and option.strip()]
    offered = [answer.literal] if answer.literal and answer.literal.strip() else []
    found = labels(task, readings, [item for item in sources if item.source_id in tools], offered=offered + given)
    unbacked = [label for label in found.values() if not label.settled and label.candidates
        and not any(candidate.backings for candidate in label.candidates)]
    if not unbacked:
        return []
    texts = [text for label in unbacked for text in [*(min(candidate.texts) for candidate in sorted(
        label.candidates, key=lambda c: c.first)), *label.blocked]]
    options: dict[str, str] = {}
    for text in [*texts, *given]:
        options.setdefault(agreement_key(text), text)
    return list(options.values())


# Spec section 4, "Parts on different labels" (plan WP 2.4; the ontology's rule
# parts_on_different_labels): the decision's rule, and the why of the marked findings, of a field
# whose parts lie on different labels (field_parts).
PARTS = "parts_on_labels"


def _whole_words(text: str) -> str:
    """A text as field_parts compares it: NFC, letter case folded, each run of white space one space."""
    return " ".join(unicodedata.normalize("NFC", text).casefold().split())


def _holds(text: str, part: str) -> bool:
    """Whether a text holds a part's text as whole words (_whole_words): nowhere inside a longer word
    or number ("Aus" in "Aus bus", never "6" in "1946")."""
    return re.search(r"(?<!\w)" + re.escape(_whole_words(part)) + r"(?!\w)", _whole_words(text)) is not None


_GENUS = re.compile(r"[^\W\d_][^\W\d_]*\.?")
_SPECIES = re.compile(r"[^\W\d_]+(?:-[^\W\d_]+)*")
# An author's name word: a capitalised word or initials ("Linnaeus", "L.", "J.F.", "O'Brien",
# "Saint-Hilaire"); and an author's whole text: name words, "&" or "et" between two of them, and an
# optional year after a comma ("Hagen, 1866").
_AUTHOR_WORD = re.compile(
    r"[^\W\d_](?:[^\W\d_]|['\N{RIGHT SINGLE QUOTATION MARK}-](?=[^\W\d_]))*(?:\.[^\W\d_]+)*\.?")
_AUTHOR_YEAR = re.compile(r"(?P<names>.*\S),\s*[0-9]{4}")


def _author_shaped(text: str) -> bool:
    """Whether a text looks like an author (the coordinator's ruling on #444's Codex round 2): one or
    more name words (_AUTHOR_WORD, each capitalised), "&" or "et" only between two of them, and an
    optional four-digit year after a comma. No word is a Roman month numeral ("IX"), no digit
    stands outside that year (so no hyphenated digit run, as in "IX-14-46"), and no notation of
    the ontology is written in it ("CNHM", "leg.", "Sept.")."""
    from specimen_digitization.application.date_notations import ROMAN_MONTHS
    from specimen_digitization.ontology import ontology

    found = _AUTHOR_YEAR.fullmatch(text.strip())
    words = (found.group("names") if found else text.strip()).split()
    if not words or words[0] in ("&", "et") or words[-1] in ("&", "et"):
        return False
    for before, word in zip([None, *words], words):
        if word in ("&", "et"):
            if before in ("&", "et"):
                return False
            continue
        if (not word[0].isupper() or _AUTHOR_WORD.fullmatch(word) is None
                or word.rstrip(".") in ROMAN_MONTHS):
            return False
    return not any(pattern.search(text) for notation in ontology().notations for pattern in notation.patterns)


def _part_shaped(role: str, text: str) -> bool:
    """Whether a unit's text has the shape of its role (the coordinator's ruling on #444's G51
    round 1): for a date, a day number (1 to 31), a month (a Roman numeral I to XII, a number 1 to
    12 or a month word, date_months.MONTH_WORDS) or a year (date_lines.YEAR_TOKEN) alone, a final
    period, comma, semicolon or colon aside; for a name, a genus capitalised ("Danaus", "D.") and a
    species in lower case ("plexippus") as one word, and an author as an author's names
    (_author_shaped: "L.", "Linnaeus", "Hagen, 1866"). A whole date tagged day or author
    ("IX-14-46") and a genus or species of two words are no part."""
    from specimen_digitization.application.date_months import MONTH_WORDS, fold
    from specimen_digitization.application.date_notations import ROMAN_MONTHS

    from .date_lines import YEAR_TOKEN

    word = text.strip()
    if role == "author":
        return _author_shaped(word)
    if not word:
        return False
    # A genus or a species is one word: neither pattern admits white space.
    if role == "genus":
        return word[0].isupper() and _GENUS.fullmatch(word) is not None
    if role == "species":
        return word.islower() and _SPECIES.fullmatch(word) is not None
    bare = word.rstrip(".,;:")
    if role == "day":
        return bare.isdigit() and len(bare) <= 2 and 1 <= int(bare) <= 31
    if role == "month":
        return (bare in ROMAN_MONTHS or (bare.isdigit() and len(bare) <= 2 and 1 <= int(bare) <= 12)
            or fold(bare).lower() in MONTH_WORDS)
    return role == "year" and re.fullmatch(YEAR_TOKEN, bare) is not None


def field_parts(key: str, readings: Sequence[Reading]) -> dict[str, list[tuple[str, tuple[str, ...]]]]:
    """The parts of the field `key` each label writes, by label (its region), in the readings'
    order, when they lie on different labels, else {}. The roles only pick the candidate parts: a
    part is a unit (Reading.units, the units path only) whose role is one of the field's
    (reading_units.PART_ROLES), whose fields name the field and whose every reader's text has the
    shape of that role (_part_shaped), with its role and the distinct texts its readers wrote
    there. The texts decide (the coordinator's rulings on #444's round 1): the parts lie on
    different labels only when (i) two labels write parts that differ, neither part holding the
    other as whole words (_holds, any reader's text of each; a date's part without the period,
    comma, semicolon or colon that may end it), (ii) no one label's readings hold
    every part as whole words, and (iii) where the parts have two or more roles, no one label
    has a part of each (label 1's genus and species beside label 2's "D." and "plexippus"); one
    role on every label, as two genera, is a conflict between them, which (i) and (ii) decide.
    So "IX-14-46" on two labels, whatever roles its units carry, "Aus" beside "Aus bus", and a
    whole date beside another label's stray year are one value. A taxon whose parts name no genus has none:
    owner decision B (WP 2.T) keeps a morphocode no label gives a genus. A unit's role and fields
    are the first pass's advice: here they only ever hold a field back for a person, never settle
    one."""
    from specimen_digitization.application.reading_units import DATE_ROLES, PART_ROLES

    roles, seen = PART_ROLES.get(key, ()), set()
    found: dict[str, list[tuple[str, tuple[str, ...]]]] = {}
    for reading in readings:
        if reading.units is None or reading.region_id in seen:
            continue
        seen.add(reading.region_id)
        mine = [(unit.role, texts) for unit in reading.units.units if unit.role in roles and key in unit.fields
            and (texts := tuple(dict.fromkeys(span.text for span in unit.readers.values() if span.text)))
            and all(_part_shaped(unit.role, text) for text in texts)]
        if mine:
            found[reading.region_id] = mine
    # A date's part is compared without the punctuation that may end its token ("1946," and "1946.").
    parts = [(region, tuple(text.rstrip(".,;:") if role in DATE_ROLES else text for text in texts))
        for region, mine in found.items() for role, texts in mine]
    present = {role for mine in found.values() for role, _ in mine}
    covered = len(present) > 1 and any({role for role, _ in mine} == present for mine in found.values())

    def one(first, second) -> bool:
        return any(_holds(a, b) or _holds(b, a) for a in first for b in second)

    differ = any(region != other and not one(texts, theirs)
        for region, texts in parts for other, theirs in parts)
    held = any(all(any(_holds(reading.text, text) for reading in readings if reading.region_id == region
        for text in texts) for _, texts in parts) for region in dict.fromkeys(r.region_id for r in readings))
    if (not differ or held or covered
            or (key == "taxon" and not any(role == "genus" for mine in found.values() for role, _ in mine))):
        return {}
    return found


def _parts_reason(parts: Mapping[str, Sequence[tuple[str, Sequence[str]]]], readings: Sequence[Reading],
        answer: FieldAnswer) -> str:
    """An ambiguous field's reason when its parts lie on different labels (field_parts): what each
    label writes, by its number as the experts' request numbers it ("label 1 writes genus Aus;
    label 2 writes species bus"), the expert's explanation, then each part's texts as the options."""
    numbers: dict[str, str] = {}
    for reading in readings:
        numbers.setdefault(reading.region_id, reading.name[:-1])
    said = "; ".join(f"label {numbers[region]} writes " + ", ".join(f"{role} {' or '.join(texts)}"
        for role, texts in mine) for region, mine in parts.items())
    options = dict.fromkeys(text for mine in parts.values() for _, texts in mine for text in texts)
    return (f"The field's parts are on different labels: {said}; a person decides how they assemble. "
        f"{answer.explanation} Options: {'; '.join(options)}.")


# The elevation fields whose value is the upper number of a range (prompts/elevation_to_m.txt and
# elevation_to_ft.txt: "value is the upper number parse_elevation returned"); every other
# elevation field takes the lower or only number (elevation_from_m.txt, elevation_from_ft.txt).
UPPER_ELEVATION = frozenset({"elevation_to_m", "elevation_to_ft"})


def _by_rule(task, outcome: FieldOutcome, readings: Sequence[Reading], sources: Sequence[SourceAnswer], *,
        date_rules=None, catalogue_rule=None) -> FieldOutcome | None:
    """On the units path (rules 4 and 5; the coordinator's ruling C2 of 2026-11-13): an expert's
    several_possibilities answer put to the rule, its literal and options offered to every
    label, as _unsettled_options offers them. Where the labels settle one text (a label none of
    whose candidates has a backing takes no part beside one that has, P1), cleared or marked as
    rules 4 and 5 say, the outcome with that text as a resolved answer: the literal as the first
    reading that holds it writes it (a person's reading first), naming each reading that writes
    it as whole words or as its organiser candidate, citing the source answers the expert
    cited, its value its deterministic check's one successful result (CHECKS: an elevation's
    lower or upper number as the field's brief takes it, UPPER_ELEVATION), and the expert's
    explanation and options. apply_outcomes applies it as any resolved answer and records the
    settlement with the answer's literal and options offered (_settlement). None otherwise, the
    field then as the expert's answer leaves it (rule 6): also where no reading writes the text
    so, where the check gives no one successful result or no value for the field, where a written
    rule refuses the literal (extraction_refusal), for a place value field, a taxon and the
    identified-by IRN (below)."""
    from specimen_digitization.application.extraction_guard import extraction_refusal

    from . import checks
    from .agreement import (
        PLACE_VALUE_FIELDS,
        SOURCE_IDS,
        _as_written,
        _unbacked,
        candidates_by_reading,
        labels,
        written_runs,
    )

    answer = outcome.answer
    # Spec section 4, "Parts on different labels": "when a field's parts are on different labels,
    # the expert answers `several_possibilities` with the parts named per label ("label 1 writes
    # genus Aus; label 2 writes species bus"), marked for a person", the owner's words there
    # naming taxa. And section 4: "`identified_by_irn` gets no model call". Nor is a place value
    # field (PLACE_VALUE_FIELDS), by the coordinator's scope ruling R5-1 of 2026-11-13 on rework
    # item 2(b): putting it here means taking a place's record and parents from several cited
    # lookups, which gave a new wrong result in each of review rounds 2 to 4. Such a field keeps
    # main's state, `ambiguous`, with rule 6's options (P7's union: the readers' texts, then the
    # answer's). The rule itself is unchanged and still settles
    # a place on the image (tests/field_research/test_settlement_rule.py:333).
    if (outcome.failure is not None or answer is None or answer.outcome != "several_possibilities"
            or task.key == "taxon" or task.key in NO_APPROVED_AUTHORITY or task.key in PLACE_VALUE_FIELDS):
        return None
    tools = frozenset(task.tools) & SOURCE_IDS
    answers = [item for item in sources if item.source_id in tools]
    given = [option for option in dict.fromkeys(answer.options) if option and option.strip()]
    offered = [answer.literal] if answer.literal and answer.literal.strip() else []
    if task.key in derive.ELEVATIONS and len(elevation_numbers([*offered, *given])) > 1:
        # The coordinator's ruling on #437's G51 review (precision): an expert whose options name more
        # than one elevation ("6400", "5000 ft.") is not settled by the rule on the one that alone
        # carries a unit; the field stays held unless a rule of the ontology
        # settles it with every condition holding (ontology_checks.infer_feet's (iii)).
        return None
    found = labels(task, readings, answers, offered=offered + given)
    if any(not _unbacked(label) for label in found.values()):
        found = {region: label for region, label in found.items() if not _unbacked(label)}
    settled = frozenset().union(*(label.settled for label in found.values())) if found else frozenset()
    if not found or not all(label.settled for label in found.values()) or len(settled) != 1:
        return None
    [one] = settled
    persons = {label.person for label in found.values() if label.person}
    literal = _as_written(sorted(readings, key=lambda reading: reading.name not in persons), one)
    if literal is None:
        return None
    allowed = candidates_by_reading(task, readings)
    named = [reading for reading in readings if literal in reading.text and (
        written_runs(task.key, reading.text, literal) or literal in allowed.get(reading.name, {}).values())]
    if not named or any(extraction_refusal(task.key, literal, reading.text) is not None for reading in named):
        return None
    by_id = {item.evidence.id: item for item in sources if item.evidence is not None}
    cited = [by_id[i] for i in dict.fromkeys(answer.source_evidence_ids) if i in by_id]
    value = None
    if set(task.tools) & CHECKS:
        results = [result for _, result in _check_results(task.key, task.tools, literal,
            texts=[reading.text for reading in readings], date_rules=date_rules, catalogue_rule=catalogue_rule)
            if result.status == LookupStatus.SUCCESS]
        if len(results) != 1:
            return None
        [result] = results
        if isinstance(result, checks.ElevationCheck):
            value = result.high if task.key in UPPER_ELEVATION else result.low
        elif len(result.values) == 1:
            [value] = result.values
        if value is None:
            return None
        value = value if value != literal else None
    explanation = answer.explanation + (" Options: " + "; ".join(given) + "." if given else "")
    return replace(outcome, answer=FieldAnswer(outcome="resolved", literal=literal,
        reading_names=[reading.name for reading in named], value=value,
        source_evidence_ids=[item.evidence.id for item in cited], explanation=explanation))


def elevation_numbers(texts: Iterable[str]) -> frozenset[tuple[str, ...]]:
    """The elevations the texts write, one a text: each the numbers it writes, as their digits with
    any thousands comma left out ("1,500 m" and "1500" are one elevation, "1200-1500 m" and
    "1200-1500" another, a range): the elevations an expert's options name (_by_rule)."""
    return frozenset(found for text in texts if (found := tuple(number.replace(",", "")
        for number in re.findall(r"\d[\d,]*(?:\.\d+)?", text))))


# Owner decision B, 2026-10-09: a taxon whose label names no genus clears as
# written, marked unmatched, with GBIF's no-match as its support.
NO_GENUS_CHECK = "check:taxon_no_genus"
UNMATCHED = "Unmatched: the label names no genus, so GBIF has nothing to match"


def no_genus_excerpt(literal: str, lookup_id: str) -> str:
    """The excerpt of an unmatched taxon's check row: its literal and the GBIF
    no-name lookup the run keeps for it."""
    return (f'taxon: "{literal}" names no genus, so GBIF has nothing to match '
        f"(GBIF lookup {lookup_id}: no_match, no scientific name; nothing was sent)")


def _no_name(lookup, literal: str) -> bool:
    """Whether a run lookup is GBIF's no-name answer for this literal
    (application.lookup.no_name_lookup): no_match, nothing asked or stored,
    no candidates, the literal as its verbatim name."""
    metadata = getattr(lookup, "metadata", None) or {}
    return (isinstance(lookup, Lookup) and lookup.provider == "gbif" and lookup.status == LookupStatus.NO_MATCH
        and not lookup.query and not lookup.candidates and not lookup.raw_ref
        and metadata.get("verbatim_name") == literal and metadata.get("reason") == "no_scientific_name")


def _gbif_found_a_genus(status: LookupStatus, candidates, queries: Iterable[str | None]) -> bool:
    """Whether a GBIF answer for the taxon shows that the label names a genus
    (B1 of #289's second review): GBIF answered with candidates, a success or
    an ambiguous answer (105526328's "Epipsocus" homonym), or what was asked
    names a genus (checks.query_names_a_genus). The taxon brief has the expert
    look up the genus a label writes ("Epipsocus" for "Epipsocus sp. 1", G25),
    so such a lookup is the expert's own finding that the label writes one,
    wherever on the label it stands. GBIF's no-name answer for a morphocode
    (no match, no candidates, "sp. 30 <female sign>" asked) is not."""
    from .checks import query_names_a_genus

    return (bool(candidates) or status in (LookupStatus.SUCCESS, LookupStatus.AMBIGUOUS)
        or any(query_names_a_genus(query) for query in queries))


def _answer_found_a_genus(item: SourceAnswer) -> bool:
    """_gbif_found_a_genus for a GBIF answer an expert received."""
    return item.source_id == "gbif" and _gbif_found_a_genus(item.status, item.candidates, (item.query,))


def _lookup_found_a_genus(lookup) -> bool:
    """_gbif_found_a_genus for a GBIF lookup the run stores: its query, as
    sent ("scientificName") or as asked ("name"), or the name it could not
    read (its "verbatim_name")."""
    if not isinstance(lookup, Lookup) or lookup.provider != "gbif":
        return False
    asked = (lookup.query.get("scientificName"), lookup.query.get("name"), (lookup.metadata or {}).get("verbatim_name"))
    return _gbif_found_a_genus(lookup.status, lookup.candidates,
        (text for text in asked if isinstance(text, str)))


def _gbif_asked_another_name(queries: Iterable[str], literal: str) -> bool:
    """Whether GBIF was asked, for the taxon, any query that is not the
    morphocode `literal` itself (checks.query_is_the_code: case, spaces,
    punctuation and sex signs aside; N2 of #289's fourth review). The taxon
    brief never has the expert send GBIF a name no reading prints, so any
    other query is its own finding that a reading prints a name, read or
    misread ("Epipsocu55")."""
    from .checks import query_is_the_code

    return any(not query_is_the_code(query, literal) for query in queries)


def _lookup_asked_another_name(lookup, literal: str) -> bool:
    """_gbif_asked_another_name for a GBIF lookup the run stores: its query,
    as sent ("scientificName") or as asked ("name"), or the name it could
    not read (its "verbatim_name"). The step's own no-name lookup for the
    literal (_no_name) does not count."""
    if not isinstance(lookup, Lookup) or lookup.provider != "gbif" or _no_name(lookup, literal):
        return False
    asked = (lookup.query.get("scientificName"), lookup.query.get("name"), (lookup.metadata or {}).get("verbatim_name"))
    return _gbif_asked_another_name((text for text in asked if isinstance(text, str)), literal)


def _expert_found_no_genus(outcome: FieldOutcome, literal: str, *, by_name,
        sources: Sequence[SourceAnswer]) -> bool:
    """Whether the taxon's expert itself answered sources_cannot_resolve for
    the morphocode `literal`, as rule A requires its expert's own answer
    (mark_not_on_label, item 1): no failure, a model's answer (the field was
    not finalized without a model call), and not the resolver's fallback
    (FieldOutcome.fallback: an expert out of attempts, or whose answers
    could not be checked); no GBIF answer it received for the field
    (`sources`, the field's lookups) shows a genus (_answer_found_a_genus:
    candidates, or a query that names a genus); its answer quotes the code
    itself, its literal compared with `literal` as the GBIF guard compares a
    query (checks.query_is_the_code: case, spaces, punctuation and sex signs
    aside; N2 of #289's fifth review), whether or not it asked GBIF; and it
    answered after a GBIF lookup attempt for the field, or after its own
    check that the label names no genus: its literal is a morphocode of the
    same code (checks.morphocode) that a reading it names writes."""
    from .checks import morphocode, query_is_the_code

    answer = outcome.answer
    if (outcome.failure is not None or answer is None or answer.outcome != "sources_cannot_resolve"
            or outcome.finalized_without_model or outcome.fallback):
        return False
    if any(_answer_found_a_genus(item) for item in sources):
        return False
    if not answer.literal or not query_is_the_code(answer.literal, literal):
        return False
    if any(item.source_id == "gbif" for item in sources):
        return True
    return morphocode(answer.literal) == morphocode(literal) and any(
        answer.literal in by_name[name].text for name in answer.reading_names if name in by_name)


def _declined(why: list[str] | None, code: str) -> None:
    """A rule that does not apply: its code joins `why` (the field's trace,
    trace_fields), and the rule gives nothing."""
    if why is not None:
        why.append(code)
    return None


def _unmatched_taxon(run, task, outcome: FieldOutcome, *, readings, by_name, evidence, asset_id, blobs,
        sources: Sequence[SourceAnswer], why: list[str] | None = None) -> FieldValue | None:
    """Owner decision B: the taxon as written, unmatched, when the expert
    found that GBIF cannot resolve it and the label names no genus. All of:
    - the expert answered sources_cannot_resolve itself, quoting the code
      itself (case, spaces, punctuation and sex signs aside), after a GBIF
      lookup attempt or from a reading it names that writes it
      (_expert_found_no_genus); a failure, a field finalized without a
      model call and the resolver's fallback never qualify, nor does an
      expert any of whose GBIF answers for the field has candidates or
      asked a name that names a genus, nor one that quotes anything else
      ("Epipsocus");
    - the expert asked GBIF, for the field, no query but the code itself
      (_gbif_asked_another_name: case, spaces, punctuation and sex signs
      aside), so a misread genus it asked ("Epipsocu55") holds it back;
    - the organiser's literal names no genus (checks.names_no_genus: "sp. 30
      <female sign>"; "Aus bus n. sp." and "Epipsocus sp. 1" do not qualify);
    - every taxon candidate is the same morphocode, a text with no genus and
      the same code (checks.morphocode: a reader's "Sp.30 <female sign>"
      beside "sp. 30 <female sign>", but never "sp. 39");
    - the label names no genus for that code (checks.label_names_no_genus):
      wherever any reading writes it, no token that may be a genus
      (checks.may_be_genus: a letter and no digit, "Epipsocus?", "E.?",
      "[unreadable]"; or three letters or more and one digit at most,
      "Epipsocu5", "ep1psocus") is written immediately before it (on its line, or
      ending the nearest line above that has a token), or first after it on
      its line, words of checks.NOT_GENERA ("legs", "head", "Kopf") and a
      person's name with initials ("R.D.mitchell") passed over
      (checks.genus_beside). A candidate "sp. 1" taken from "Epipsocus sp.
      1", or from "Epipsocus" with "sp. 1" on the next line, does not
      qualify;
    - no part of a label that writes the code is unreadable
      (_code_label_unreadable, rule A's test on that label);
    - no sign of a doubtful or unreadable name shows anywhere on the
      specimen (_doubt_on_the_labels: checks.DOUBT_SIGNS in any reading of
      any label, the qualifier sign reading the run's places, settled
      before the taxon (_settled_places), or an unreadable span on any
      label). The
      taxon brief has the expert look a doubtful genus up alone, a query
      the GBIF guard above refuses; these signs hold the taxon back when it
      does not;
    - the readers settle on the literal by B1's rule (agreement.labels):
      each label that writes the taxon settles on its own on that one text,
      by the settlement rule (agreement.labels_by_rule).
    The value meets the agreement rules any resolved answer meets
    (agreement.refusal through _refusal: a whole candidate whose quote
    writes no longer name around it, readers that agree). It names a
    label's decided transcript (its readers' one text, or a person's) where
    that transcript writes the code, and every reader that writes it on any
    other label. It is built as a settled answer is (_settled: the label rows and
    the lineage), with the literal as written, no authority and the layer
    settled, and cites one check row naming GBIF's no-name lookup, which the
    run keeps (lookup.no_name_lookup: no request is made; the step adds it
    when the expert never asked GBIF that literal). None otherwise: a taxon
    with a genus GBIF cannot decide still goes to review.

    On the units path (WP 2.T), where the organiser's value is no morphocode
    or it has no candidate, the code is the one the expert's answer quotes
    (units-wp15c's "sp. 30 <female sign>" with no organiser value); the
    organiser's candidates, if any, are each that code; the answer's literal
    is offered to every label (agreement.labels, by the rule of the spec's
    section 4); every label whose readings write the code
    (checks.writes_code) settles cleared (that rule's point 4: an image or
    a source backing clears a label, readers that agree alone mark it) on
    one text of that code, the same on every label, which is the literal;
    and, where no organiser candidate holds that text, the readings of
    those labels that write it as whole words name it. On the units path,
    by either branch, no label of the specimen may write a word that may be
    a genus (_genus_on_a_label), every label whose readings write the code
    is among the labels that settle, and the value is guarded against text
    another kind of field holds as a resolved answer is (_taken). Every
    other condition above holds there too."""
    from specimen_digitization.application.lookup import no_name_lookup

    from .agreement import DECIDED, SOURCE_IDS, candidate_literal, labels, reader_literals, verbatim_runs
    from .checks import collapse, label_names_no_genus, morphocode, writes_code

    literal = task.current.literal
    code = morphocode(literal)
    # WP 2.T: the experts take every unit, so where the organiser left no morphocode, or no
    # candidate, the code is the one the expert's own answer quotes, and a label settles by the
    # units' rule on the text offered to it (agreement.labels_by_rule).
    expert = outcome.answer is not None and (code is None or not task.candidates)
    if expert and code is None:
        literal = outcome.answer.literal
        code = morphocode(literal)
    if task.key != "taxon" or code is None:
        return _declined(why, "organiser_value_not_a_morphocode")
    if not _expert_found_no_genus(outcome, literal, by_name=by_name, sources=sources):
        return _declined(why, "expert_did_not_find_no_genus")
    if _gbif_asked_another_name((item.query for item in sources if item.source_id == "gbif"), literal):
        return _declined(why, "gbif_asked_another_name")
    if (not task.candidates and not expert) or any(morphocode(c.literal) != code for c in task.candidates):
        return _declined(why, "candidates_not_one_morphocode")
    if not label_names_no_genus(code, [r.text for r in readings]):
        return _declined(why, "label_names_a_genus")
    if _code_label_unreadable(run, readings, code):
        return _declined(why, "code_label_unreadable")
    if _doubt_on_the_labels(run, readings):
        return _declined(why, "doubt_on_the_labels")
    # Whichever branch reaches owner decision B (the coordinator's ruling on round 1 of #438's
    # review, G51's P1b): no label may write a word that may be a genus, and every label whose
    # readings write the code (checks.writes_code) is among the labels that settle.
    if _genus_on_a_label(run, readings) is not None:
        return _declined(why, "a_label_writes_a_genus")
    want = collapse(literal)
    tools = frozenset(task.tools) & SOURCE_IDS
    found = labels(task, readings, [a for a in sources if a.source_id in tools], offered=(literal,) if expert else ())
    if not {r.region_id for r in readings if writes_code(r.text, code)} <= set(found):
        return _declined(why, "readers_do_not_settle")
    if expert:
        # Every label that writes the code settles cleared (rule 4 of the spec's section 4), on
        # one text of that code, the same on every label: that text is the literal; label 2's
        # "Sp.30 <female sign>" beside label 1's "sp. 30 <female sign>" holds it back.
        settled = frozenset().union(*(label.settled for label in found.values()))
        if (not found or len(settled) != 1 or any(not label.cleared for label in found.values())
                or morphocode(next(iter(settled))) != code):
            return _declined(why, "readers_do_not_settle")
        want = literal = next(iter(settled))
    elif not found or any(label.settled != frozenset({want}) or label.by_source for label in found.values()):
        return _declined(why, "readers_do_not_settle")
    written = reader_literals(task, readings)
    preferred = {r.region_id for r in readings if r.input_source == DECIDED and want in written.get(r.name, ())}
    named = [r for r in readings if r.region_id in found and want in written.get(r.name, ())
        and (r.input_source == DECIDED or r.region_id not in preferred)]
    whole = candidate_literal(task, readings, literal, named) if named else None
    if expert and whole is None:
        # No organiser candidate holds it: the readings of the settled labels that write that
        # text themselves, as whole words (agreement.verbatim_runs), name it.
        named = [r for r in readings if r.region_id in found and verbatim_runs(r.text, want)]
        whole = want if named else None
    if whole is None:
        return _declined(why, "no_whole_candidate")
    answer = FieldAnswer(outcome="resolved", literal=whole, reading_names=[r.name for r in named],
        explanation=UNMATCHED)
    # The agreement rules every resolved answer meets (agreement.refusal),
    # #284's guard against a candidate that cuts its quoted name among them.
    if _refusal(task, answer, readings=readings, by_name=by_name, sources=sources) is not None:
        return _declined(why, "agreement_refusal")
    value = _settled(run, task, FieldOutcome(task.key, answer), by_name=by_name, evidence=evidence,
        asset_id=asset_id, blobs=blobs)
    if value is None:
        return _declined(why, "literal_not_in_readings")
    lookup = next((item for item in run.lookups if _no_name(item, whole)), None)
    if lookup is None:
        # GBIF's answer for a name with no genus, made with no request. First,
        # so the lookup a reviewer chooses a taxon from stays last.
        lookup = no_name_lookup(whole)
        run.lookups.insert(0, lookup)
    record = json.dumps({"field_key": task.key, "literal": whole, "check": "names_no_genus",
        "lookup_id": lookup.id, "readings": [r.name for r in named]}, sort_keys=True).encode()
    row = Evidence(kind="derived", asset_id=asset_id, source=SOURCE, locator=NO_GENUS_CHECK,
        excerpt=no_genus_excerpt(whole, lookup.id),
        raw_ref=blobs.put(record) if blobs is not None else None,
        digest=hashlib.sha256(record).hexdigest() if blobs is not None else None)
    run.evidence.append(row)
    evidence[row.id] = row
    value.evidence_ids.append(row.id)
    value.evidence_relations[row.id] = "supports"
    return value


def _tool_call(run, made: Sequence[SourceCall], item: Evidence, readings: Sequence[Reading]) -> ToolCallRecord:
    """The call that produced a stored source answer, for every field that asked it.

    The query is text a reading writes, but which reading an expert copied it
    from is not recorded: the call names the first decided transcript, else the
    first reading.
    """
    first = made[0]
    anchor = next((r for r in readings if r.input_source == "decided_transcript"), readings[0] if readings else None)
    attempt = run.attempts.get(STEP, 1)
    return ToolCallRecord(call_key=f"{STEP}:{attempt}:{item.id}", phase="lookup", tool=first.source_id,
        tool_version=TOOL_VERSION, source=first.source_id,
        field_keys=list(dict.fromkeys(call.field_key for call in made)),
        input_source=anchor.input_source if anchor else "raw_reading",
        region_id=anchor.region_id if anchor else None,
        observation_id=anchor.observation_id if anchor and anchor.input_source == "raw_reading" else None,
        attempt=attempt, arguments={"query": first.query}, outcome=first.answer.status,
        result={"candidate_count": len(first.answer.candidates)}, evidence_id=item.id,
        started_at=first.started_at, completed_at=first.completed_at)


def _add_sources(run, outcomes: Sequence[FieldOutcome], calls: Sequence[SourceCall], readings,
        taxon_literals: Sequence[str] = ()) -> None:
    """Every captured source response once as evidence, with its producing call,
    and every taxonomy lookup once on the run, the one a reviewer chooses a
    taxon from last (_choosable_lookup_last)."""
    known = {item.id: item for item in run.evidence}
    produced = {record.evidence_id for record in run.tool_calls if record.evidence_id}
    by_evidence: dict[str, list[SourceCall]] = {}
    for call in calls:
        if call.answer.evidence is not None:
            by_evidence.setdefault(call.answer.evidence.id, []).append(call)
    captured = [item for outcome in outcomes for item in outcome.evidence]
    captured += [call.answer.evidence for call in calls if call.answer.evidence is not None]
    for item in captured:
        existing = known.get(item.id)
        if existing is not None:
            if existing != item:
                raise EvidenceIntegrityError("evidence_integrity_failure")
            continue
        made = by_evidence.get(item.id, [])
        if item.kind == "lookup" and not made:
            # A lookup row projects only with its one producing call; an unrecorded
            # one is left out rather than stop the record's projection.
            LOGGER.warning("field_research source evidence without its call left out: source=%s", item.source)
            continue
        run.evidence.append(item)
        known[item.id] = item
        if made and item.id not in produced:
            run.tool_calls.append(_tool_call(run, made, item, readings))
            produced.add(item.id)
    lookups = [lookup for outcome in outcomes for lookup in outcome.lookups]
    lookups += [call.answer.taxonomy_lookup for call in calls if call.answer.taxonomy_lookup is not None]
    present = {lookup.id for lookup in run.lookups}
    for lookup in lookups:
        if isinstance(lookup, Lookup) and lookup.id not in present:
            run.lookups.append(lookup)
            present.add(lookup.id)
    _choosable_lookup_last(run, calls, taxon_literals)


def _choosable_lookup_last(run, calls: Sequence[SourceCall], taxon_literals: Sequence[str]) -> None:
    """Put last in run.lookups the lookup a reviewer chooses a taxon from: the
    reviewer's taxonomy resolution offers only run.lookups[-1]'s candidates
    (api.apply_decision). That is the last success or ambiguous lookup with
    candidates whose query is the whole name the label writes
    (checks.taxon_queries of the taxon's literals), else the last with
    candidates. A lookup with none (a failure, no match) is never last while
    one with candidates exists. Nothing moves when no lookup has candidates."""
    from .checks import collapse, taxon_queries

    asked = {}
    for call in calls:
        lookup = call.answer.taxonomy_lookup
        if isinstance(lookup, Lookup):
            asked.setdefault(lookup.id, call.query)
    names = frozenset().union(*(taxon_queries(literal) for literal in taxon_literals if literal))
    choosable = [lookup for lookup in run.lookups if lookup.candidates
        and lookup.status in (LookupStatus.SUCCESS, LookupStatus.AMBIGUOUS)]

    def query(lookup) -> str:
        found = asked.get(lookup.id) or lookup.query.get("scientificName") or lookup.query.get("name")
        return collapse(found) if isinstance(found, str) else ""

    grounded = [lookup for lookup in choosable if query(lookup) in names]
    preferred = (grounded or choosable or [None])[-1]
    if preferred is not None and run.lookups[-1] is not preferred:
        index = next(i for i, lookup in enumerate(run.lookups) if lookup is preferred)
        run.lookups.append(run.lookups.pop(index))


def _taxon_literals(run, tasks: Sequence[FieldTask], outcomes: Sequence[FieldOutcome]) -> list[str]:
    """What the label writes as the taxon: the organiser's value, its
    candidates and readers' verbatims, and the taxon expert's literal."""
    found: list[str | None] = []
    for task in tasks:
        if task.key == "taxon":
            found += [task.current.literal, *(c.literal for c in task.candidates),
                *task.current.verbatim_by_observation.values()]
    found += [o.answer.literal for o in outcomes if o.key == "taxon" and o.answer is not None]
    current = run.fields.get("taxon")
    if current is not None:
        found += [current.literal, *current.verbatim_by_observation.values()]
    return [literal for literal in dict.fromkeys(found) if literal]


def _apply_answers(run, tasks_by_key: Mapping[str, FieldTask], ordered: Sequence[FieldOutcome], *,
        taken: Mapping[str, Taken], human, readings, by_name, evidence: dict, asset_id, blobs, date_rules,
        received: Mapping[str, Sequence[SourceAnswer]], places, final: bool,
        decisions: dict[str, dict], put: Mapping[str, FieldOutcome] | None = None, elevations=None) -> tuple[
            dict[str, FieldOutcome], dict[str, list[str]]]:
    """Each outcome, in `ordered` (the places from the country down), as its
    field's value (_field_value), a field in `taken` as text another kind of
    field claims (_taken_value), then the places settled on initials alone
    made ambiguous (_corroborate). A field in `human` (human_keys: a decision
    carried into the run) is left as it is.
    A field in `put` (the units path: its expert's several_possibilities answer, which
    the outcome in `ordered` puts to the rule, _by_rule) whose rule's answer does not
    settle (it is refused, or its text is another kind of field's, `taken`) takes the
    value of its expert's own answer, with the refusal's code in its decision.
    ``elevations``: the elevation literals settled by label, which a precise location may
    keep on the units path (_settled_elevations; none in _first_pass). Returns
    the outcomes applied and, per field, the evidence rows its value added."""
    put = put or {}
    pending = {outcome.key for outcome in ordered}
    applied: dict[str, FieldOutcome] = {}
    added: dict[str, list[str]] = {}
    for outcome in ordered:
        task = tasks_by_key.get(outcome.key)
        pending.discard(outcome.key)
        if task is None or task.key in human:
            continue
        decision = decisions.setdefault(task.key, {})
        before = len(run.evidence)
        if task.key in taken:
            decision["refusal"] = "runs_into" if taken[task.key].partly else "taken"
        if task.key in taken and task.key not in put:
            run.fields[task.key] = _taken_value(task, outcome, taken[task.key], evidence)
        else:
            value = None if task.key in taken else _field_value(run, task, outcome, readings=readings,
                by_name=by_name, evidence=evidence, asset_id=asset_id, blobs=blobs, date_rules=date_rules,
                sources=received.get(task.key, ()), places=places, pending=frozenset(pending), final=final,
                decision=decision, received=received, elevations=elevations)
            if task.key in put and value is not None and value.state == ValueState.SUPPORTED:
                decision["rule"] = "rule_settled"
            elif task.key in put:
                outcome = put[task.key]
                value = _field_value(run, task, outcome, readings=readings, by_name=by_name,
                    evidence=evidence, asset_id=asset_id, blobs=blobs, date_rules=date_rules,
                    sources=received.get(task.key, ()), places=places, pending=frozenset(pending), final=final,
                    decision=decision, received=received, elevations=elevations)
            run.fields[task.key] = value
        applied[task.key] = outcome
        added[task.key] = [item.id for item in run.evidence[before:]]
    for key in _corroborate(run, tasks_by_key, applied, received, evidence=evidence, added=added):
        decisions.setdefault(key, {})["refusal"] = "initialism_alone"
    return applied, added


LOCATION_RECONCILE_KEYS = ("country", "province_state", "county", "city")


@dataclass(frozen=True)
class _LocationProposal:
    key: str
    literal: str
    reading_names: tuple[str, ...]
    literal_key: str
    source_key: str
    answer: SourceAnswer
    candidate: object


def _readings_for_literal(task: FieldTask, readings: Sequence[Reading], literal: str) -> tuple[str, ...]:
    """The readings that write ``literal`` for a location reconciliation:
    prefer organiser candidates, then transcript text."""
    from .agreement import place_name

    candidate_readings = [c.reading for c in task.candidates if place_name(c.literal) == place_name(literal)]
    if candidate_readings:
        return tuple(dict.fromkeys(candidate_readings))
    return tuple(reading.name for reading in readings if literal in reading.text)


def _location_literals(task: FieldTask, readings: Sequence[Reading]) -> list[tuple[str, tuple[str, ...]]]:
    """Distinct place strings a field brought to the shared location pool."""
    from .agreement import place_name

    found: dict[str, tuple[str, tuple[str, ...]]] = {}
    for candidate in task.candidates:
        if candidate.literal and candidate.literal.strip():
            key = place_name(candidate.literal)
            found.setdefault(key, (candidate.literal, _readings_for_literal(task, readings, candidate.literal)))
    if task.current.literal and task.current.literal.strip():
        key = place_name(task.current.literal)
        found.setdefault(key, (task.current.literal, _readings_for_literal(task, readings, task.current.literal)))
    return [item for item in found.values() if item[1]]


def _proposal_identity(proposal: _LocationProposal) -> tuple[str, tuple[str, ...]]:
    from .agreement import place_name

    candidate = proposal.candidate
    return (place_name(candidate.name), tuple(place_name(parent.name) for parent in candidate.parents))


def _location_name_matches_literal(literal: str, answer: SourceAnswer, candidate) -> bool:
    """Whether a shared location answer can stand for a field's label text.

    Reconciliation may move a place string to a different administrative field.
    It should accept the same place-name comparison as ordinary place settling,
    plus the abbreviation expansion rule used there (for example ``Ill.`` ->
    ``Illinois``).
    """
    from .abbreviations import fits
    from .agreement import asked_name, place_name

    literal_name = place_name(literal)
    candidate_name = place_name(candidate.name)
    if candidate_name == literal_name:
        return True
    asked = asked_name(answer)
    return ((place_name(asked) == candidate_name and fits(literal, asked))
        or fits(literal, candidate.name))


def _answer_can_support_location_literal(answer: SourceAnswer, literal: str) -> bool:
    """Whether a source answer was about a written literal or its expansion."""
    from .abbreviations import fits
    from .agreement import about, asked_name

    return about(answer, literal) or fits(literal, asked_name(answer))


def _text_names_place(text: str | None, place: str) -> bool:
    """Whether label text names a place exactly or by abbreviation."""
    if not text:
        return False
    from .abbreviations import fits
    from .agreement import place_name

    return place_name(text) == place_name(place) or fits(text, place)


def _field_place(run, key: str, value: FieldValue, evidence: Mapping[str, Evidence],
        received: Mapping[str, Sequence[SourceAnswer]]):
    """A supported place value as agreement.lies_in compares it."""
    from .agreement import PlaceField

    if value.state != ValueState.SUPPORTED or value.layer not in RESEARCHED:
        return None
    rows = {item.id: item for item in run.evidence}
    names = tuple(dict.fromkeys(text for text in (
        value.literal, value.normalized, value.parsed, *_expansions(key, value, rows)) if text))
    if not names and not value.authority_id:
        return None
    code = _record_code(value, received.get(key, ())) if key == "country" else None
    return PlaceField(names, value.authority_id, code)


def _candidate_fits_existing_chain(run, key: str, literal: str, candidate, *,
        evidence: Mapping[str, Evidence], received: Mapping[str, Sequence[SourceAnswer]]) -> bool:
    """Whether a proposal conflicts with already-supported or explicitly
    written larger places. Unsupported larger literals may be the same
    misplaced text, or one of the candidate's parents; otherwise they keep the
    field reviewable."""
    from .agreement import PLACE_ORDER, lies_in, place_name

    ancestors = PLACE_ORDER[:PLACE_ORDER.index(key)]
    for ancestor in ancestors:
        value = run.fields.get(ancestor)
        if value is None:
            continue
        if (field := _field_place(run, ancestor, value, evidence, received)) is not None:
            if not lies_in(candidate, ancestor, field):
                return False
            continue
        if value.literal and value.state != ValueState.NOT_PRESENT:
            written = place_name(value.literal)
            names_candidate_or_parent = (written == place_name(literal)
                or any(_text_names_place(value.literal, parent.name) for parent in candidate.parents))
            if not names_candidate_or_parent:
                return False
    return True


def _location_proposals(tasks_by_key: Mapping[str, FieldTask],
        received: Mapping[str, Sequence[SourceAnswer]], readings: Sequence[Reading]) -> dict[str, list[_LocationProposal]]:
    """Source-confirmed place interpretations pooled across location fields."""
    from .agreement import at_level

    proposals: dict[str, list[_LocationProposal]] = {key: [] for key in LOCATION_RECONCILE_KEYS}
    location_keys = (*LOCATION_RECONCILE_KEYS, "precise_location")
    by_name = {reading.name: reading for reading in readings}
    literals = [(key, literal, grounded) for key in location_keys if key in tasks_by_key
        for literal, names in _location_literals(tasks_by_key[key], readings)
        if (grounded := tuple(name for name in names
            if name in by_name and literal in by_name[name].text))]
    # Expert routing is not evidence ownership: a country expert may look up
    # the state text that the organiser put under city. Pair every grounded
    # location literal with the captured location answers, without new calls.
    for source_key in location_keys:
        for answer in received.get(source_key, ()):
            if answer.evidence is None:
                continue
            for literal_key, literal, names in literals:
                if not _answer_can_support_location_literal(answer, literal):
                    continue
                for key in LOCATION_RECONCILE_KEYS:
                    for candidate in at_level(key, answer):
                        if not _location_name_matches_literal(literal, answer, candidate):
                            continue
                        proposals[key].append(_LocationProposal(key, literal, names, literal_key, source_key, answer, candidate))
    return proposals


def _compatible_location_literals(proposals: Mapping[str, Sequence[_LocationProposal]], *,
        tasks_by_key: Mapping[str, FieldTask], readings: Sequence[Reading],
        received: Mapping[str, Sequence[SourceAnswer]], profile=None) -> dict[str, list[_LocationProposal]]:
    """Use distinct, source-typed administrative text as relational constraints.

    A written county can have several matches and still constrain a written
    state to a parent of one of those matches. Only literals with one known
    administrative level constrain others; disputed towns/localities do not
    choose an administrative chain. Keep the original constraint sets while
    filtering so an inconsistent written state cannot disappear and allow a
    county to donate a different state afterwards.
    """
    from .agreement import PLACE_ORDER, PlaceField, lies_in, place_name

    by_literal: dict[str, list[_LocationProposal]] = {}
    for items in proposals.values():
        for proposal in items:
            by_literal.setdefault(place_name(proposal.literal), []).append(proposal)
    constraints = {literal: items for literal, items in by_literal.items()
        if len({item.key for item in items}) == 1 and items[0].key != "city"}
    agreed = {literal: [item for item in items if _location_readers_agree(item, tasks_by_key, readings, received, profile=profile)]
        for literal, items in constraints.items()}

    def compatible(proposal, other):
        if proposal.key == other.key:
            return True
        parent, child = (proposal, other) if PLACE_ORDER.index(proposal.key) < PLACE_ORDER.index(other.key) else (other, proposal)
        candidate = parent.candidate
        return lies_in(child.candidate, parent.key,
            PlaceField((candidate.name,), candidate.authority_id, candidate.iso_code))

    def fits_constraint(proposal, literal, alternatives):
        if literal == place_name(proposal.literal):
            return True
        if not agreed[literal]:
            # Unsettled reader alternatives cannot narrow other places, nor
            # can a child hide that unsettled ancestor by deriving it later.
            return PLACE_ORDER.index(proposal.key) <= PLACE_ORDER.index(alternatives[0].key)
        return any(compatible(proposal, other) for other in agreed[literal])

    return {key: [proposal for proposal in items
        if all(fits_constraint(proposal, literal, alternatives)
            for literal, alternatives in constraints.items())]
        for key, items in proposals.items()}


def _answer_levels_for_literal(answer: SourceAnswer, literal: str) -> set[str]:
    """Location levels one source answer confirms for the written literal."""
    from .agreement import at_level

    levels: set[str] = set()
    for key in LOCATION_RECONCILE_KEYS:
        if any(_location_name_matches_literal(literal, answer, candidate) for candidate in at_level(key, answer)):
            levels.add(key)
    return levels


def _narrowed_location_answer(proposal: _LocationProposal) -> SourceAnswer:
    """The cited answer as the normal place-settling check should see it.

    Gazetteer answers may hold several same-level places with the same name,
    such as the United States' many Clark Counties. Reconciliation first filters
    those candidates against the label's other place text. Once only one
    hierarchy-compatible proposal remains, pass that single candidate through
    the ordinary field-value checks so the field still settles only by a cited
    source answer at its own level.
    """
    return replace(proposal.answer, candidates=(proposal.candidate,))


def _location_readers_agree(proposal: _LocationProposal, tasks_by_key: Mapping[str, FieldTask],
        readings: Sequence[Reading], received: Mapping[str, Sequence[SourceAnswer]], *, profile=None) -> bool:
    """Moving a literal carries both its owner's and destination's alternatives.

    Fresh grounded gazetteer answers, or the existing explicit county-unit
    rule for a country/state fragment, establish another level. Unknown or
    same-level alternatives stay in the ordinary G19/G20/G32 proof, including
    on other labels. Transcript coverage additionally
    prevents a one-reader candidate from hiding text filed under another field.
    """
    from specimen_digitization.application.georef_locality import fold
    from .admin_markers import ADMIN_MARKERS
    from .agreement import PLACE_ANSWERED, _disagreement, literal_refusal, refusal, verbatim_runs, writes_county_unit
    from .contracts import GAZETTEERS

    owner = tasks_by_key[proposal.literal_key]
    if profile is not None and profile.declares_fields:
        if proposal.key not in tasks_by_key:
            return False
        task = replace(owner, key=proposal.key, tools=contracts.field_tools(profile, proposal.key))
    else:
        task = replace(owner, key=proposal.key, tools=FIELD_TOOLS[proposal.key])
    source = _narrowed_location_answer(proposal)
    by_name = {reading.name: reading for reading in readings}
    named = [by_name[name] for name in proposal.reading_names]
    if literal_refusal(task, readings, literal=proposal.literal, named=named) is not None:
        return False
    captured = [answer for answers in received.values() for answer in answers]

    def other_level(literal, reading):
        if reading is None or not verbatim_runs(reading.text, literal):
            return False
        levels = set().union(*(_answer_levels_for_literal(answer, literal) for answer in captured
            if answer.source_id in GAZETTEERS and answer.status in PLACE_ANSWERED
            and answer.evidence is not None and _answer_can_support_location_literal(answer, literal)))
        if levels:
            return proposal.key not in levels
        # This only classifies explicit county/municipality text; it supplies
        # no identity or supported value. Retain mixed province/county units.
        return (proposal.key in {"country", "province_state"} and writes_county_unit(literal)
            and not any("province_state" in ADMIN_MARKERS.get(word, ()) for word in fold(literal).split()))

    candidates = []
    verbatims = {}
    contexts = [owner]
    target = tasks_by_key.get(proposal.key)
    if target is not None and target is not owner:
        contexts.append(target)
    for context in contexts:
        candidates.extend(candidate for candidate in context.candidates
            if not other_level(candidate.literal, by_name.get(candidate.reading)))
        for observation, literal in context.current.verbatim_by_observation.items():
            observation_readings = [reading for reading in readings if reading.observation_id == observation]
            if observation_readings and all(other_level(literal, reading) for reading in observation_readings):
                continue
            if observation in verbatims and verbatims[observation] != literal:
                # This private proof view must represent both fields' text for
                # one observation. These alternatives are never persisted as
                # evidence, candidates or authority claims.
                candidates.extend(Candidate(reading.name, literal, literal, "") for reading in observation_readings)
            else:
                verbatims[observation] = literal
    task = replace(task, candidates=tuple(candidates), current=FieldValue(verbatim_by_observation=verbatims))
    common = dict(literal=proposal.literal, authority_id=proposal.candidate.authority_id, cited=(source,),
        received=(*captured, source))
    return (refusal(task, readings, value=proposal.candidate.name, named=named, **common) is None
        and _disagreement(task, readings, transcript=proposal.literal, **common) is None)


def _usable_location_proposals(run, proposals: Mapping[str, Sequence[_LocationProposal]], *,
        evidence: Mapping[str, Evidence], received: Mapping[str, Sequence[SourceAnswer]]) -> dict[str, list[_LocationProposal]]:
    """Usable proposals, excluding one written place name claimed at several levels.

    Reconciliation moves evidence between fields only when the shared lookup
    proves one administrative level for the label text. A gazetteer answer that
    contains the same written name as both a province/state and a county is real
    evidence, but not enough to choose either synthesized field from one label
    literal. The ambiguity check includes the source field's level too, because
    source-level candidates are intentionally not synthesized back to themselves.
    """
    from .agreement import place_name

    usable: dict[str, list[_LocationProposal]] = {}
    levels_by_literal: dict[str, set[str]] = {}
    ambiguous: set[str] = set()
    for key, items in proposals.items():
        accepted = [proposal for proposal in items
            if _candidate_fits_existing_chain(run, key, proposal.literal, proposal.candidate,
                evidence=evidence, received=received)]
        usable[key] = accepted
        for proposal in accepted:
            literal = place_name(proposal.literal)
            answer_levels = _answer_levels_for_literal(proposal.answer, proposal.literal)
            if len(answer_levels) > 1:
                ambiguous.add(literal)
            levels_by_literal.setdefault(literal, set()).add(key)
    ambiguous.update(literal for literal, keys in levels_by_literal.items() if len(keys) > 1)
    if not ambiguous:
        return usable
    return {key: [proposal for proposal in items if place_name(proposal.literal) not in ambiguous]
        for key, items in usable.items()}


def _reconcile_location_outcomes(run, tasks_by_key: Mapping[str, FieldTask],
        outcomes: Sequence[FieldOutcome], *, readings: Sequence[Reading],
        received: dict[str, list[SourceAnswer]], evidence: Mapping[str, Evidence],
        human: frozenset[str]) -> tuple[FieldOutcome, ...]:
    """Project shared location evidence back into the field outcomes.

    The field experts still gather and check source evidence, but source
    answers about a location string are shared: if the answer uniquely proves
    the string belongs at another administrative level, the normal field
    application sees a resolved outcome for that level.
    """
    by_key = {outcome.key: outcome for outcome in outcomes}
    profile = declared_profile_of(run)
    proposals = _compatible_location_literals(_location_proposals(tasks_by_key, received, readings),
        tasks_by_key=tasks_by_key, readings=readings, received=received, profile=profile)
    qualification = run.model_copy(update={"fields": dict(run.fields)})
    for key in LOCATION_RECONCILE_KEYS:
        task = tasks_by_key.get(key)
        value = run.fields.get(key)
        existing = by_key.get(key)
        if (task is None or key in human
                or (value is not None and value.state == ValueState.SUPPORTED and value.layer in RESEARCHED)):
            continue
        if existing is None or existing.answer is None or existing.answer.outcome != "resolved":
            usable = _usable_location_proposals(qualification, proposals,
                evidence=evidence, received=received).get(key, ())
            identities = {_proposal_identity(proposal) for proposal in usable}
            source_ids: dict[str, set[str]] = {}
            for proposal in usable:
                if proposal.candidate.authority_id:
                    source_ids.setdefault(proposal.answer.source_id, set()).add(proposal.candidate.authority_id)
            if len(identities) != 1 or any(len(ids) > 1 for ids in source_ids.values()):
                continue
            if not all(_location_readers_agree(proposal, tasks_by_key, readings, received, profile=profile) for proposal in usable):
                continue
            proposal = usable[0]
            source_answer = _narrowed_location_answer(proposal)
            answer = FieldAnswer(outcome="resolved", literal=proposal.literal,
                reading_names=list(proposal.reading_names),
                value=proposal.candidate.name if proposal.candidate.name != proposal.literal else None,
                authority_id=proposal.candidate.authority_id,
                source_evidence_ids=[source_answer.evidence.id],
                explanation=("Resolved by location reconciliation: the shared location lookup identified "
                    f"this label text as {key.replace('_', ' ')}."))
            by_key[key] = FieldOutcome(key, answer, evidence=[source_answer.evidence],
                finalized_without_model=True)
            received.setdefault(key, []).append(source_answer)
        # Qualify each parent before using it to narrow the next level. A
        # model's resolved claim alone must not become an ancestry constraint.
        settled = _first_pass(qualification, tasks_by_key, (by_key[key],), human=human,
            readings=readings, by_name={reading.name: reading for reading in readings},
            asset_id=run.regions[0].asset_id if run.regions else None, date_rules=None,
            received=received, places=_place_texts(qualification, tasks_by_key, readings), final=last_attempt(run))
        qualification.fields.update(settled)
    return tuple(by_key.get(outcome.key, outcome) for outcome in outcomes)


def _first_pass(run, tasks_by_key: Mapping[str, FieldTask], ordered: Sequence[FieldOutcome],
        **common) -> dict[str, FieldValue]:
    """What this attempt's answers settle before the guard on text another
    field holds (_taken): every outcome applied as apply_outcomes applies it,
    with no field taken (_apply_answers), on a copy of the run's fields,
    evidence, findings and lookups, writing no blob and making no Logfire
    event (_FIRST_PASS). The run itself is left as it was. Returns the values
    that settle: supported, in a settled layer (SETTLED_LAYERS). One check is
    left out here and made where the answers are applied to the record: the
    habitat's heading refusal and the precise location's (_BEFORE_GUARD), which
    matter only where a resolved answer with the heading reaches the step."""
    copy = run.model_copy(update={
        "fields": {key: value.model_copy(deep=True) for key, value in run.fields.items()},
        "evidence": list(run.evidence), "findings": list(run.findings), "lookups": list(run.lookups),
        # The copy's own mapping: what this pass settles over lines marks the copy (OVER_LINES).
        "dependencies": dict(run.dependencies)})
    marker, before = _FIRST_PASS.set(True), _BEFORE_GUARD.set(True)
    try:
        applied, _ = _apply_answers(copy, tasks_by_key, ordered, taken={},
            evidence={item.id: item for item in copy.evidence}, blobs=None, decisions={}, **common)
    finally:
        _BEFORE_GUARD.reset(before)
        _FIRST_PASS.reset(marker)
    return {key: copy.fields[key] for key in applied
        if copy.fields[key].state == ValueState.SUPPORTED and copy.fields[key].layer in SETTLED_LAYERS}


def _claimed_texts(run, tasks_by_key: Mapping[str, FieldTask], readings: Sequence[Reading],
        key: str) -> dict[str, frozenset[str]]:
    """Each reading's texts for the fields of another kind than `key`'s, for
    agreement.disputed: the organiser's candidates for those fields (their
    tasks'), and each such field's literal where the reading writes it as
    whole words, after this attempt's answers (d10333ff's taxon "Panorpa",
    which only reader 3B writes). Fields of one kind (agreement.FIELD_KINDS)
    are left out: for the country, another place field's text at that point
    ("Texas" where the other reader writes "Mexico") is a rival reading of
    the same place, never text of another kind (round 1 of #379's review,
    finding 1)."""
    from .agreement import FIELD_KINDS, verbatim_runs

    kind = FIELD_KINDS.get(key, key)

    def another_kind(other: str) -> bool:
        return other != key and FIELD_KINDS.get(other, other) != kind

    found: dict[str, set[str]] = {}
    for other, task in tasks_by_key.items():
        if another_kind(other):
            for candidate in task.candidates:
                if candidate.literal.strip():
                    found.setdefault(candidate.reading, set()).add(candidate.literal)
    for other, value in run.fields.items():
        if another_kind(other) and value.literal and value.literal.strip():
            for reading in readings:
                if verbatim_runs(reading.text, value.literal):
                    found.setdefault(reading.name, set()).add(value.literal)
    return {name: frozenset(texts) for name, texts in found.items()}


def _country_alternatives_are_lower_places(run, task, outcome, *, readings, received, fresh,
        claimed: Mapping[str, Iterable[str]] | None = None) -> bool:
    """Fresh lower-place proof for every alternative, without country counterproof.

    Keep every original country alternative, including other labels, alongside
    the expert's options. This classifies their levels, never chooses a country:
    ordinary derivation still requires compatible qualified parent ancestry.
    Only recognized source kinds prove a level. Nonempty unmodeled kinds give
    neither lower-place proof nor country counterproof; missing kinds fail closed.

    Two kinds of alternative hold nothing back (the third rerun of 2026-10-18):
    - text that stands on no reading a field may settle on
      (agreement.set_aside): the text of a label's other readers that its
      decided transcript (its readers' one text, or a person's) does not
      write and no other label writes, or text the readers of a label with
      no decided transcript dispute, each other reader writing
      another field's text at that very point (`claimed`, _claimed_texts).
      d10333ff's label 3, a determination label whose first pass reached its
      token cap in one run and chose no reading in the next two, has 3A
      "Panama" where 3B writes "Panorpa", its taxon; its label 1 was decided
      in two of the three runs ("ILLINOIS", beside 1B's "BONITELL"). Such
      text no longer competes with the place another label settles;
    - text the gazetteers confirm as the very nation every newly settled
      child lies in (agreement.confirmed_place: "USA" beside Coles County).
    """
    from .agreement import (
        PLACE_ANSWERED,
        at_level,
        confirmed_place,
        lies_in,
        literal_refusal,
        set_aside,
        verbatim_runs,
    )
    from .contracts import GAZETTEERS
    from .location_reassessment import protected_keys

    value = run.fields.get("country")
    answer = outcome.answer if outcome is not None else None
    if (task is None or "country" in protected_keys(run)
            or value is None or value.state != ValueState.AMBIGUOUS
            or value.literal or value.verbatim_by_observation
            or answer is None or answer.outcome != "several_possibilities" or not answer.options):
        return False
    captured = [source for sources in received.values() for source in sources
        if source.source_id in GAZETTEERS and source.status in PLACE_ANSWERED
        and source.evidence is not None and source.evidence.id in fresh]
    # A newly settled administrative child must cite the direct gazetteer
    # record that names its country; a GEOLocate query part is never ancestry.
    children = [candidate for key in ("province_state", "county") if (child := run.fields.get(key)) is not None
        and child.state == ValueState.SUPPORTED and child.layer in {"settled", "verbatim"} and child.authority_id
        for source in captured if source.evidence.id in child.evidence_ids
        and child.evidence_relations.get(source.evidence.id) in {"supports", "decides"}
        for candidate in at_level(key, source)
        if candidate.authority_id == child.authority_id and candidate.parents and candidate.parents[-1].name]
    if not children:
        return False
    by_name = {reading.name: reading for reading in readings}
    alternatives = [(literal, tuple(readings)) for literal in answer.options]
    if task.current.literal:
        alternatives.append((task.current.literal, tuple(readings)))
    alternatives.extend((candidate.literal, (by_name[candidate.reading],)
        if candidate.reading in by_name else ()) for candidate in task.candidates)
    alternatives.extend((literal, tuple(reading for reading in readings if reading.observation_id == observation))
        for observation, literal in task.current.verbatim_by_observation.items())
    for literal, possible in alternatives:
        if literal and set_aside(literal, readings, claimed or {}):
            continue
        nation = confirmed_place(captured, [literal], "country") if literal else None
        if nation is not None and all(lies_in(child, "country", nation) for child in children):
            continue
        named = [reading for reading in possible if literal and verbatim_runs(reading.text, literal)]
        if not named or literal_refusal(task, readings, literal=literal, named=named) is not None:
            return False
        about = [source for source in captured if _answer_can_support_location_literal(source, literal)]
        if any(not (candidate.kind or "").strip() for source in about for candidate in source.candidates
                if _location_name_matches_literal(literal, source, candidate)):
            return False
        levels = set().union(*(_answer_levels_for_literal(source, literal) for source in about))
        if not levels or "country" in levels:
            return False
    return True


def apply_outcomes(run, profile: CollectionProfile | None, tasks: Sequence[FieldTask],
        outcomes: Sequence[FieldOutcome], *, blobs=None, calls: Sequence[SourceCall] = (),
        asset_id: str | None = None, decisions: dict[str, dict] | None = None,
        unused: Sequence[SourceCall] = ()) -> list[str]:
    """Turn the outcomes into the run's field values and evidence, in memory only.

    resolved: supported, with the literal, its lineage, the label rows of the
    readings it names (a new row where none covers a reading), every other
    reader's organiser row (supporting or contradicting it) and the source
    evidence it cites (GBIF decides; other sources support); a deterministic
    check's parse gets a "derived" row when the check, run again on the
    literal, gives that value. A resolved answer the agreement rules refuse
    (agreement.refusal: a literal that is neither a whole candidate of the
    readings it names nor whole words of one line of each, or of consecutive
    lines for a field in agreement.ACROSS_LINES, readers that
    differ where the settlement rule settles no text, a place no place
    source confirms), whose place does not
    lie in the country and province settled for its reading (_misfit, after
    the places above it), or whose literal, read from the transcript, is
    text another kind of field's settled value claims (_taken, judged on
    what the answers settle without it: _first_pass; a habitat read over
    consecutive lines also where the text is in another kind of field's
    resolved answer, ANSWERED), is ambiguous or
    unresolved instead; a place settled on initials that no place below it
    confirms is ambiguous (_corroborate, once every place is in). A literal
    read from the transcript that settles is marked so
    (_from_the_transcript). A county or a city left open whose every text
    on the label is the text of a settled place above it is not present
    (_only_a_place_above).
    label_lacks_value: not present;
    sources_cannot_resolve: unresolved, except a taxon that names no genus,
    supported as written and unmatched (_unmatched_taxon); several_possibilities:
    ambiguous, the options in the reason (first put to the rule, _by_rule, and
    applied as a resolved answer where the rule settles one text). A resolved or
    several_possibilities answer for a field whose parts lie on
    different labels is ambiguous instead, each label's parts named, and marked on each
    of those labels (field_parts, _settlement); a
    failure: unresolved with a
    retryable reason, except on the step's last attempt (last_attempt) a
    source still unreachable, whose reason names the sources not reached
    (_unreachable_reason), and a field that ran out of time, whose reason
    says so (_timeout_reason). Then the derived values, then the listed fields the
    label does not state (mark_not_on_label); the keys derived are returned.
    Last, a field whose expert's answer stood although a source it asked
    could not be reached (FieldOutcome.unreachable) ends its reason with a
    note naming that source (_unreachable_note); the resolver's fallback is
    no answer of the expert's, and its reason gets no such note (the second
    rerun of 2026-10-18 blamed Getty TGN for answers that had failed their
    checks). ``decisions`` collects, per
    field, the codes of the checks and rules that decided it (trace_fields).
    Then, for each field researched in this attempt, how each label settled
    it (_settlement). A field derived from another
    that is settled absent while its source is held waits instead, right after
    the derivation (ontology_checks.wait_for_sources); a precise location keeps
    an elevation only beside the elevation field's same literal from its label
    (_settled_elevations, _keeps_an_elevation); and, last, the elevation unit
    rule infers what its conditions allow (ontology_checks.infer_feet), the
    derivation fills what that lets it derive, and the check stage
    (ontology_checks.stage) marks each settled, inferred or derived value that
    fails a rule of the ontology, revising none. ``unused``: the lookups of a
    re-ask whose answer was not kept (field_research/reask.py), recorded with
    their evidence and decided on by no field; a value settled on a kept
    re-ask's answer (FieldOutcome.reasked) says so in its reason.
    """
    from .agreement import PLACE_ORDER
    from .location_reassessment import active_keys

    reassessing = active_keys(run)
    profile = profile_of(run) if profile is None else profile
    readings = run_readings(run)
    by_name = {reading.name: reading for reading in readings}
    if asset_id is None:
        asset_id = run.regions[0].asset_id if run.regions else None
    tasks_by_key = {task.key: task for task in tasks}
    places = _place_texts(run, tasks_by_key, readings)
    previous_evidence = {item.id for item in run.evidence}
    _add_sources(run, outcomes, [*calls, *unused], readings, _taxon_literals(run, tasks, outcomes))
    fresh = {item.id for item in run.evidence} - previous_evidence
    evidence = {item.id: item for item in run.evidence}
    human = human_keys(run)
    received: dict[str, list[SourceAnswer]] = {}
    for call in calls:
        received.setdefault(call.field_key, []).append(call.answer)
    outcomes = _role_markers(_across_lines(outcomes, by_name))
    outcomes = _reconcile_location_outcomes(run, tasks_by_key, outcomes, readings=readings,
        received=received, evidence=evidence, human=human)
    # Rules 4 and 5: an expert's several_possibilities answer put to the rule (_by_rule) is
    # applied as a resolved answer; where it does not settle when applied, the expert's own
    # answer is applied in its place (_apply_answers, `put`).
    put: dict[str, FieldOutcome] = {}
    ruled = []
    for outcome in outcomes:
        task = tasks_by_key.get(outcome.key)
        by_rule = (_by_rule(task, outcome, readings, received.get(outcome.key, ()), date_rules=profile.date_rules,
            catalogue_rule=profile.catalogue_number if profile.declares_fields else None)
            if task is not None and outcome.key not in human else None)
        if by_rule is not None:
            put[outcome.key] = outcome
        ruled.append(by_rule or outcome)
    outcomes = tuple(ruled)
    # The places first, from the country down: a place below it settles only
    # inside the country (and province) settled before it (_misfit).
    ordered = sorted(outcomes, key=lambda o: PLACE_ORDER.index(o.key) if o.key in PLACE_ORDER else len(PLACE_ORDER))
    decisions = {} if decisions is None else decisions
    common = dict(human=human, readings=readings, by_name=by_name, asset_id=asset_id, date_rules=profile.date_rules,
        received=received, places=places, final=last_attempt(run), put=put)
    # Text read from the transcript that another kind of field claims (_taken):
    # only what the answers settle claims text, so they are applied once
    # first, on a copy of the run (_first_pass).
    first = _first_pass(run, tasks_by_key, ordered, **common)
    taken = _taken(run, tasks_by_key, ordered, readings, first)
    # A precise location keeps an elevation only when an elevation field settles its text from
    # that label (agreement.literal_refusal; the ontology's precise_location_extent): an
    # elevation the guard on text another field holds takes (_taken) settles nothing.
    elevations = _settled_elevations(run, {key: value for key, value in first.items() if key not in taken},
        readings, {outcome.key for outcome in ordered}, human)
    applied, added = _apply_answers(run, tasks_by_key, ordered, taken=taken, evidence=evidence, blobs=blobs,
        decisions=decisions, elevations=elevations, **common)
    # A county or a city whose every text is a settled place's above it names
    # no place of its own: not present, as label_lacks_value makes it
    # (_only_a_place_above).
    above = _only_a_place_above(run, tasks_by_key, applied, added, readings, evidence=evidence,
        decisions=decisions, received=received)
    eligible = [key for key in field_keys(profile) if key not in human
        and (not reassessing or key in reassessing)]
    ambiguous_country = None
    if "country" in eligible and _country_alternatives_are_lower_places(run, tasks_by_key.get("country"),
            next((outcome for outcome in outcomes if outcome.key == "country"), None),
            readings=readings, received=received, fresh=fresh,
            claimed=_claimed_texts(run, tasks_by_key, readings, "country")):
        ambiguous_country = run.fields["country"]
        run.fields["country"] = ambiguous_country.model_copy(update={"state": ValueState.UNRESOLVED})
    derived = derive.fill(run, eligible=eligible, asset_id=asset_id, blobs=blobs, received=received)
    if ambiguous_country is not None and "country" not in derived:
        run.fields["country"] = ambiguous_country
    for key in derived:
        decisions.setdefault(key, {})["rule"] = "derived"
    # A field derived from another waits while its source is held, never settled absent
    # (ontology_checks.wait_for_sources).
    from .ontology_checks import infer_feet, stage, wait_for_sources

    for key in wait_for_sources(run, eligible=eligible, readings=readings):
        decisions.setdefault(key, {})["rule"] = "waits_for_source"
    # Last, so that a value derived above is never marked absent.
    declined: dict[str, str] = {}
    for key in mark_not_on_label(run, profile, tasks, outcomes, readings=readings, asset_id=asset_id, blobs=blobs,
            why=declined, above=above):
        decisions.setdefault(key, {})["rule"] = "A_not_on_label"
    for key, code in declined.items():
        # A value derived above keeps "derived" (rule A declines it as present).
        decisions.setdefault(key, {}).setdefault("rule", "A_declined:" + code)
    # A value settled on the answer of the one re-ask says so (field_research/reask.py).
    for outcome in outcomes:
        value = run.fields.get(outcome.key)
        if (outcome.reasked and outcome.key in tasks_by_key and outcome.key not in human and value is not None
                and value.state == ValueState.SUPPORTED and value.layer in SETTLED_LAYERS):
            value.reason = " ".join(part for part in (value.reason, outcome.reasked) if part)
    # An answer that stood although a source could not be reached names it.
    rows = {item.id: item for item in run.evidence}
    for outcome in outcomes:
        value = run.fields.get(outcome.key)
        if (outcome.failure is None and outcome.unreachable and not outcome.fallback and outcome.key in tasks_by_key
                and outcome.key not in human and value is not None and value.layer != "derived"):
            value.reason = " ".join(part for part in (value.reason, _unreachable_note(outcome, value, rows))
                if part)
    for outcome in outcomes:
        if outcome.key in tasks_by_key and outcome.key not in human:
            # The rule's settlement is recorded as the rule was given it (_by_rule).
            given = dict(offered=[text for text in (put[outcome.key].answer.literal, *put[outcome.key].answer.options)
                if text]) if outcome.key in put else {}
            _settlement(run, tasks_by_key[outcome.key], outcome, readings=readings, by_name=by_name,
                sources=received.get(outcome.key, ()), decision=decisions.get(outcome.key, {}), **given)
    # The catalogue number, where the segment step stored a decode of the slide's QR code
    # (field_research/catalogue_code.py). Here, after its expert's answer and its settlement, the
    # code confirms a settled number that writes it whole (confirm). As this function's last act,
    # after the check stage, the code gives the number where no reading settled one or the
    # settled number is not the code's (give): so no other field's check, and no re-ask's trial of
    # these outcomes on a copy of the run (reask.again), sees a number the code gives.
    from . import catalogue_code

    def on_the_code(rule) -> None:
        if profile.declares_fields:
            return
        if catalogue_code.FIELD not in tasks_by_key or catalogue_code.FIELD in human or not units_path(run):
            return
        # The code never fails research: any exception inside its rule is logged and the
        # field, its findings and its decision are put back as the rules above left them.
        key = catalogue_code.FIELD
        kept_value = run.fields.get(key)
        kept_findings = list(run.findings)
        kept_decision = dict(decisions.get(key, {}))
        try:
            rule(run, tasks_by_key[key], readings, decision=decisions.setdefault(key, {}))
        except Exception:  # noqa: BLE001 - the code never fails research
            LOGGER.warning("catalogue number not compared with the slide's QR code", exc_info=True)
            if kept_value is not None:
                run.fields[key] = kept_value
            else:
                run.fields.pop(key, None)
            run.findings[:] = kept_findings
            decisions[key] = kept_decision

    on_the_code(catalogue_code.confirm)
    # The check stage, last: an inference whose rule's conditions all hold fills an open field,
    # cleared, and derivation fills what it lets derive (ontology_checks.infer_feet); then the
    # stage marks what fails a rule of the ontology among the values settled, inferred and
    # derived above, and revises none (ontology_checks.stage).
    inferred = infer_feet(run, readings=readings, eligible=eligible, asset_id=asset_id, blobs=blobs)
    if inferred:
        more = derive.fill(run, eligible=[key for key in eligible if key in derive.ELEVATIONS], asset_id=asset_id,
            blobs=blobs, received=received)
        for key in inferred:
            decisions.setdefault(key, {})["rule"] = "inferred"
        for key in more:
            decisions.setdefault(key, {})["rule"] = "derived"
        derived = [*derived, *more]
    stage(run, readings=readings, received=received, researched=tasks_by_key, derived=derived, human=human,
        blobs=blobs, decisions=decisions)
    on_the_code(catalogue_code.give)
    return derived


# The units path's findings (FIRST_PASS_UNITS_AND_SPECIMEN_ONTOLOGY.md section 4): how each
# label settled a field, cleared or marked for a person. A marked finding's code is one of
# the run's reasons too (scientific_reasons), as a finding alone never routes the record.
SETTLEMENT = "field_settlement"
SETTLEMENT_RULES = "field-research-settlement-rule-v1"


def cleared_code(key: str, region_id: str) -> str:
    """`cleared:<field>:<label>`: the label settled the field on a text the image or a
    source backs, or on a person's transcript."""
    return f"cleared:{key}:{region_id}"


def marked_code(key: str, region_id: str, why: str) -> str:
    """`marked:<field>:<label>:<why>`: the label settled the field on a text that only
    readers that agree or another label back (text_only), or against another backed
    text (conflict); or the label writes a part of a field whose parts lie on different
    labels, left ambiguous (parts_on_labels, PARTS); or, on a record finalized before
    2026-11-20, its readers agree on a catalogue number the slide's QR code contradicts
    (barcode_differs, catalogue_code.DIFFERS: no run makes that mark now, the field takes
    the code's number)."""
    return f"marked:{key}:{region_id}:{why}"


def marked_reasons(run) -> list[str]:
    """The codes of the run's marked findings, in their order: a label's settlement's
    (_settlement) and the check stage's (ontology_checks.stage)."""
    from .ontology_checks import CHECK_STAGE

    return [finding.reason_code for finding in getattr(run, "findings", None) or ()
        if finding.rule_id in (SETTLEMENT, CHECK_STAGE) and finding.reason_code.startswith("marked:")]


def _settlement(run, task, outcome: FieldOutcome, *, readings, by_name, sources,
        decision: Mapping[str, str], offered: Sequence[str] = ()) -> None:
    """On the units path, record how each label settled a value its expert's resolved
    answer supports (agreement.labels_by_rule): a warning finding
    marked_code gives (rule field_settlement) for a label that settled it marked,
    citing the field's literal rows of that label that contradict the value (the other
    candidates), the value's reason ending with a sentence that names why; an info
    finding cleared_code gives for one that settled it cleared, citing the label rows
    that support it and, where the image names a text one letter from the one a source
    confirms (Label.matched), the confirmed text's rows. The field's earlier such
    findings go first, so a field researched again keeps only its latest; a value
    settled otherwise (location reconciliation, derivation) or left unsettled gets
    none, and apply_outcomes calls this for no field a person decided (human_keys). A field
    left ambiguous because its parts lie on different labels (_field_value, PARTS) gets a
    warning finding marked_code gives with the why PARTS for each label that writes a part
    (field_parts), citing that label's literal rows of the field.
    `offered`: the literal and options of the expert's several_possibilities answer the
    rule settled (_by_rule), offered to every label beside the resolved literal."""
    from .agreement import CONTESTED, SOURCE_IDS, labels

    run.findings[:] = [finding for finding in run.findings
        if not (finding.rule_id == SETTLEMENT and finding.field_key == task.key)]
    answer, value = outcome.answer, run.fields.get(task.key)
    if value is not None and value.state == ValueState.AMBIGUOUS and decision.get("rule") == PARTS:
        rows = {item.id: item for item in run.evidence}
        for region in field_parts(task.key, readings):
            run.findings.append(RunFinding(rule_id=SETTLEMENT, rule_version=SETTLEMENT_RULES, severity="warning",
                field_key=task.key, reason_code=marked_code(task.key, region, PARTS),
                evidence_ids=[i for i in value.evidence_ids if (row := rows.get(i)) is not None
                    and row.kind == "literal" and row.region_id == region]))
        return
    if (value is None or decision.get("rule") == "location_reconciliation" or value.layer == "derived"
            or value.state != ValueState.SUPPORTED):
        return
    literal = answer.literal if answer is not None and answer.outcome == "resolved" else None
    if not literal or value.literal != literal or value.layer not in ("settled", "verbatim"):
        return
    tools = frozenset(task.tools) & SOURCE_IDS
    answers = [item for item in sources if item.source_id in tools]
    profile = declared_profile_of(run)
    if profile is not None and profile.field_spec(task.key).kind == "text":
        # A source never settles a declared text field, so it never backs one either: its label
        # is cleared on the image alone, by the same source-free task its answer was checked
        # with (_field_value). Else a lookup that matched would turn text_only into cleared.
        task, answers = replace(task, tools=()), []
    # The answer's literal is offered to every label, whatever readings it names (agreement.refusal),
    # and, for an answer the rule settled from an expert's several_possibilities (_by_rule), its
    # options (`offered`), as the rule was given them.
    found = labels(task, readings, answers, transcript=literal, offered=offered)
    rows = {item.id: item for item in run.evidence}
    for region, label in found.items():
        if not label.settled or not (label.cleared or label.why):
            continue
        own = [i for i in value.evidence_ids if (row := rows.get(i)) is not None and row.kind == "literal"
            and row.region_id == region]
        notes = []
        if label.matched:
            matched = {by_name[name].observation_id for name in label.matched_by if name in by_name}
            notes.append(f"The source confirmed reader {', '.join(label.matched_by)}'s {label.matched!r}, one letter "
                f"from the text the image names, {value.literal!r}, which the label writes.")
        else:
            matched = set()
        if label.cleared:
            code, severity = cleared_code(task.key, region), "info"
            cited = [i for i in own if value.evidence_relations.get(i) == "supports"
                or set(rows[i].observation_ids) & matched]
        else:
            code, severity = marked_code(task.key, region, label.why), "warning"
            cited = [i for i in own if value.evidence_relations.get(i) == "contradicts"]
            notes.append("Marked for a person: " + (
                "another text has backing too: " + "; ".join(repr(text) for text in label.others) + "."
                if label.why == CONTESTED else
                "only readers that agree or another label back this text; neither the image nor an approved "
                "source does."))
        value.reason = " ".join(part for part in (value.reason, *notes) if part)
        run.findings.append(RunFinding(rule_id=SETTLEMENT, rule_version=SETTLEMENT_RULES, severity=severity,
            field_key=task.key, reason_code=code, evidence_ids=cited))


def _across_lines(outcomes: Sequence[FieldOutcome], by_name: Mapping[str, Reading]) -> tuple[FieldOutcome, ...]:
    """Each resolved answer of a field whose literal may run over consecutive
    lines (agreement.ACROSS_LINES: precise location and habitat) with its literal as the
    readings it names write it (agreement.across_lines), when it gives a
    space for a line break or a line break for a space, as the experts'
    check gives it (experts._Expert._across_lines); every other outcome as
    it is."""
    from .agreement import ACROSS_LINES, across_lines

    found = []
    for outcome in outcomes:
        answer = outcome.answer
        if (outcome.key in ACROSS_LINES and answer is not None and answer.outcome == "resolved"
                and answer.literal and answer.reading_names
                and all(name in by_name for name in answer.reading_names)
                and not all(answer.literal in by_name[name].text for name in answer.reading_names)):
            literal = across_lines(outcome.key, [by_name[name] for name in answer.reading_names], answer.literal)
            if literal is not None:
                outcome = replace(outcome, answer=answer.model_copy(update={"literal": literal}))
        found.append(outcome)
    return tuple(found)


def _role_markers(outcomes: Sequence[FieldOutcome]) -> tuple[FieldOutcome, ...]:
    """On the units path (apply_outcomes), each resolved collectors answer with its literal
    without the collected_by marker at its edge (ontology_checks.without_role: the role the
    ontology's notation names), and its value too when it was the literal; a literal that is the
    marker alone stays as it is, and the agreement rule refuses it (agreement.ROLE_ONLY). Every
    other outcome as it is."""
    from .ontology_checks import ROLE_FIELD, without_role

    found = []
    for outcome in outcomes:
        answer = outcome.answer
        if (outcome.key == ROLE_FIELD and answer is not None and answer.outcome == "resolved"
                and (role := without_role(answer.literal)) is not None and role.name):
            update = {"literal": role.name, **({"value": role.name} if answer.value == answer.literal else {})}
            outcome = replace(outcome, answer=answer.model_copy(update=update))
        found.append(outcome)
    return tuple(found)


def _source_names(source_ids: Iterable[str]) -> str:
    """Source ids as the sources call themselves (sources.NAMES), in plain
    words: "Getty TGN", "Wikidata and NGA GEOnet Names Server"."""
    from .sources import NAMES

    names = list(dict.fromkeys(NAMES.get(source, source) for source in source_ids))
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _unreachable_note(outcome: FieldOutcome, value: FieldValue, rows: Mapping[str, Evidence]) -> str:
    """The note a field's reason ends with when its expert's answer stood
    although a source could not be reached (experts: one dead source does
    not void a field): the sources not reached and, for a settled value, the
    sources whose answers it cites."""
    from .sources import NAMES

    note = f"{_source_names(outcome.unreachable)} could not be reached"
    if value.state == ValueState.SUPPORTED:
        cited = [rows[i].source for i in value.evidence_ids if i in rows and rows[i].source in NAMES
            and value.evidence_relations.get(i) in ("supports", "decides")]
        if cited:
            note += f"; settled from {_source_names(cited)}"
    return note + "."


def _corroborate(run, tasks_by_key: Mapping[str, FieldTask], applied: Mapping[str, FieldOutcome],
        received: Mapping[str, Sequence[SourceAnswer]], *, evidence: dict,
        added: Mapping[str, Sequence[str]]) -> list[str]:
    """A place value settled in this attempt on initials (agreement.initialism_of:
    "P.I." looked up as "Philippine Islands", "UK" as "United Kingdom") stays
    settled only when a place field below it, settled in this attempt on its
    own evidence (on anything but initials), lies inside it: that field's
    settling candidate names it among its parents (agreement.lies_in: its
    record, or its text, value or expansion by name, or, for the country,
    the ISO code its settling candidate carries by a parent's country code).
    So "Mindanao, P.I."
    keeps the Philippines when its province "Davao, Prov." settles on a
    province of the Philippines. Or else when another place the label writes
    lies inside it by the answers of two or more gazetteers about it
    (_placed_inside: 2b02009d's "Mt. Apo" beside "P.I.": each Mount Apo that
    Wikidata's and NGA's answers put somewhere is in the Philippines); the
    value then cites those answers and its reason names that place
    (PLACED_INSIDE). Otherwise
    the value is ambiguous, for review,
    with a reason naming the initials (agreement.initialism_alone), and the
    rows its settling added are dropped, with the transcript_literal finding
    of a literal read from the transcript (_from_the_transcript). Checked
    from the city up, once every place is in. Returns the keys left
    ambiguous, for their trace (trace_fields)."""
    from .agreement import PLACE_ORDER, PlaceField, initialism_alone, initialism_of, lies_in

    unsettled = []
    settlings = {}
    for key in PLACE_ORDER:
        outcome, task, value = applied.get(key), tasks_by_key.get(key), run.fields.get(key)
        answer = outcome.answer if outcome is not None else None
        if (task is None or answer is None or answer.outcome != "resolved" or value is None
                or value.state != ValueState.SUPPORTED):
            continue
        found = _settling(task, answer, received.get(key, ()))
        if found is not None:
            settlings[key] = (found, initialism_of(answer.literal, found))
    rows = {item.id: item for item in run.evidence}
    for index in reversed(range(len(PLACE_ORDER))):
        key = PLACE_ORDER[index]
        if key not in settlings or settlings[key][1] is None:
            continue
        expansion, value = settlings[key][1], run.fields[key]
        names = (value.literal, *(text for text in (value.normalized, value.parsed) if text),
            *_expansions(key, value, rows))
        code = settlings[key][0].candidate.iso_code if key == "country" else None
        field = PlaceField(tuple(dict.fromkeys(names)), value.authority_id, code)
        if any(other in settlings and settlings[other][1] is None
                and lies_in(settlings[other][0].candidate, key, field) for other in PLACE_ORDER[index + 1:]):
            continue
        placed = _placed_inside(run, tasks_by_key, received, key, field)
        if placed is not None:
            text, found, sources = placed
            for evidence_id in found:
                if evidence_id not in value.evidence_ids:
                    value.evidence_ids.append(evidence_id)
                value.evidence_relations.setdefault(evidence_id, "supports")
            value.reason = " ".join(part for part in (value.reason, PLACED_INSIDE.format(
                literal=value.literal, expansion=expansion, text=text, sources=_source_names(sources))) if part)
            continue
        task, answer = tasks_by_key[key], applied[key].answer
        dropped = set(added.get(key, ()))
        run.evidence[:] = [item for item in run.evidence if item.id not in dropped]
        for item_id in dropped:
            evidence.pop(item_id, None)
        # A literal read from the transcript: its finding goes with its rows.
        run.findings[:] = [finding for finding in run.findings if finding.reason_code != transcript_code(key)]
        cited = [e for e in answer.source_evidence_ids if e in evidence and evidence[e].kind != "literal"]
        run.fields[key] = _unsettled(task, ValueState.AMBIGUOUS, cited=cited,
            reason=f"{initialism_alone(answer.literal, expansion)} {answer.explanation}")
        del settlings[key]
        unsettled.append(key)
    return unsettled


# The note a place settled on initials gets when another place the label
# writes lies inside it by the gazetteers' answers about that place
# (_corroborate, _placed_inside).
PLACED_INSIDE = ('The initials "{literal}" read as "{expansion}" because the label\'s "{text}" lies inside it: '
    "each place of that name that the {sources} answers about it put somewhere is there.")


def _placed_inside(run, tasks_by_key: Mapping[str, FieldTask], received: Mapping[str, Sequence[SourceAnswer]],
        key: str, field) -> tuple[str, list[str], list[str]] | None:
    """For a place value settled on initials (_corroborate), another place the
    label writes, below its field (a province, county, city or precise
    location's text: the organiser's texts for that field, _organiser_texts,
    where they stand in a reading), that lies inside it by its own evidence:
    among the Getty TGN, Wikidata and NGA answers captured in this attempt
    about that text (agreement.about; success or ambiguous, their evidence
    stored), those of two or more of these gazetteers hold candidates of its
    name (place_name) that name a parent, as one answer's list may be cut
    short (Wikidata's holds at most seven), and every such candidate in
    those answers lies inside the value (agreement.lies_in: its record,
    names or country code). A candidate that names no parent (a ship, a
    film) is left aside, and one of the name elsewhere stops it: 2b02009d's
    "Mindanao" is also a village in Honduras and in Guatemala for NGA, so it
    confirms nothing, while each Mount Apo that Wikidata's and NGA's answers
    put somewhere is in the Philippines. A text of the value's own names
    (its literal, value and expansions) is never another place. GEOLocate's
    candidates take their parents from the query and confirm nothing.
    Returns (that text, the evidence ids of the answers holding such
    candidates, the ids of their sources), or None."""
    from .agreement import PLACE_ANSWERED, PLACE_ORDER, about, lies_in, place_keys, place_name
    from .contracts import GAZETTEERS

    readings = run_readings(run)
    own = place_keys(field.texts)
    answers = [answer for answers in received.values() for answer in answers
        if answer.source_id in GAZETTEERS and answer.status in PLACE_ANSWERED and answer.evidence is not None]
    for other in (*PLACE_ORDER[PLACE_ORDER.index(key) + 1:], "precise_location"):
        task = tasks_by_key.get(other)
        if task is None:
            continue
        for text, spans in _organiser_texts(task, readings):
            want = place_name(text)
            if not spans or not want or want in own:
                continue
            named = {answer.evidence.id: (answer.source_id, [candidate for candidate in answer.candidates
                if place_name(candidate.name) == want and candidate.parents])
                for answer in answers if about(answer, text)}
            found = [evidence_id for evidence_id, (_, candidates) in named.items() if candidates]
            sources = list(dict.fromkeys(named[evidence_id][0] for evidence_id in found))
            if len(sources) >= 2 and all(lies_in(candidate, key, field) for _, candidates in named.values()
                    for candidate in candidates):
                return text, found, sources
    return None


# ---- fields the label does not state (owner decision A) -------------------

NOT_ON_LABEL_CHECK = "check:not_on_label"
NOT_ON_LABEL_REASON = "Not on the label: no reading states it, and its expert found none."
# The place fields whose literal can hold another place field's text.
PLACE_TEXT_FIELDS = ("country", "province_state", "county", "city", "precise_location")
# The fields whose organiser text may sit inside another settled place (the
# organiser's "Mt. McKinley" as a city, inside the settled precise location).
INSIDE_A_PLACE = frozenset({"county", "city", "precise_location"})
ELEVATION_FIELDS = frozenset({"elevation_from_m", "elevation_to_m", "elevation_from_ft", "elevation_to_ft"})
# A number in metres above sea level, however its unit is spaced or dotted:
# "msnm", "m snm", "m.s.n.m." (metros sobre el nivel del mar), "masl",
# "m a.s.l.". The place tool reads "m" before a space or a period as metres,
# but not "msnm" or "masl" written as one word (georef_locality.ELEVATION).
SEA_LEVEL_METRES = re.compile(
    r"\d[^\S\n]*m\.?[^\S\n]*(?:s\.?[^\S\n]*n\.?[^\S\n]*m|a\.?[^\S\n]*s\.?[^\S\n]*l)(?![A-Za-z])", re.I)
# A number, then a unit of elevation the place tool does not read, as Latin
# American labels write it: metres ("1200 mts.", "1200 mts", "1200 metros",
# "1200 msm") and feet ("6400 pies", "6400 p.s.n.m."); or metres as "m" or
# "m." ("1200 m", "1200 m."), which the place tool reads too. The number
# stands on its own, never the end of a date or a code ("V-4-67-1"), with an
# optional range end ("1200-1500 mts."); the unit is a whole word on the
# number's line ("1200 mm" is none).
NUMBER_AND_UNIT = re.compile(
    r"(?<![A-Za-z0-9/-])\d+(?:[.,]\d+)*(?:[^\S\n]*-[^\S\n]*\d+(?:[.,]\d+)*)?[^\S\n]*"
    r"(?:m|mts?|mtrs?|metros?|msm|pies|p\.?[^\S\n]*s\.?[^\S\n]*n\.?[^\S\n]*m)\.?(?![A-Za-z0-9])", re.I)


# What the step says of a catalogue number two labels write differently (_field_value).
NUMBERS_DIFFER = "The labels write different catalogue numbers."
CATALOGUE_HOLDS = ("catalogue_numbers_differ", "catalogue_number_uncatalogued", "catalogue_number_without_series")


def catalogue_hold(run, key: str) -> str | None:
    """Why a declared profile's catalogue number is unsettled, as one code a count can read
    (CATALOGUE_HOLDS, `<code>:<field>`), beside its mandatory_unresolved; None for the insect
    profile, for another field, and when none of the three is what the texts show. Decided
    from the texts alone, by the profile's own rule (CatalogueNumberRule.read):
    - the step found two different numbers of the collection's form among the field's candidates
      (NUMBERS_DIFFER), or the readers' texts kept for the field write two: catalogue_numbers_differ;
    - else a reading says the specimen is uncatalogued (checks.UNCATALOGUED): catalogue_number_uncatalogued;
    - else the rule takes no bare number, no text kept for the field is a number of its form, and
      digits of the rule's length stand with no series, as a text kept for the field or at the
      start of a reading's line after one of the field's printed headings that names no series
      ("Pal. Col. No. 14282"): catalogue_number_without_series.
    The code only names why the record is held: it settles nothing and releases nothing."""
    profile = declared_profile_of(run)
    if profile is None or key != contracts.catalogue_field(profile):
        return None
    rule = profile.catalogue_number
    value = run.fields.get(key) or FieldValue()
    written = [text for text in (value.literal, *(value.verbatim_by_observation or {}).values()) if text]
    numbers = {rule.read(text) for text in written} - {None}
    if len(numbers) > 1 or (value.state == ValueState.AMBIGUOUS and (value.reason or "").startswith(NUMBERS_DIFFER)):
        return f"catalogue_numbers_differ:{key}"
    from .checks import UNCATALOGUED  # the one pattern the expert's check, the step's and this code read

    texts = [reading.text for reading in run_readings(run)]
    if any(UNCATALOGUED.search(text) for text in texts):
        return f"catalogue_number_uncatalogued:{key}"
    if rule.bare or numbers:
        return None
    flags = re.ASCII | re.IGNORECASE
    digits = rf"[0-9]{{{rule.min_digits},{rule.max_digits}}}"
    series = "|".join(re.escape(prefix) for prefix in rule.prefixes)
    lead = r"(?:FMNH)?[ \t.#:-]*"
    if any(re.fullmatch(lead + r"(?:No\.?)?[ \t.#:-]*" + digits, text.strip(), flags) for text in written):
        return f"catalogue_number_without_series:{key}"
    for heading in profile.field_spec(key).headings:
        heading = heading.strip().rstrip(":. \t")
        if not heading or re.search(rf"(?:^|[^A-Za-z])(?:{series})$", heading, flags):
            continue  # A heading that prints the series itself.
        bare = re.compile(rf"^[ \t]*{lead}{re.escape(heading)}[ \t.#:-]*{digits}(?![0-9])(?![ \t]*(?:{series})\b)",
            flags | re.MULTILINE)
        if any(bare.search(text) for text in texts):
            return f"catalogue_number_without_series:{key}"
    return None


def not_on_label_keys(profile: CollectionProfile) -> frozenset[str]:
    """The pinned profile's fields that may clear as "not on the label" (contracts.not_on_label)."""
    return contracts.not_on_label(profile)


def _whole_label_read(run, readings: Sequence[Reading], *, by_kind: bool = False) -> bool:
    """Every label was read whole: label coverage confirmed; each label has
    two or more readers, each with text, and two or more named readings; and
    no part of any label is unreadable: no reader's unreadable span, no
    transcript marked unreadable, and no placeholder for an unread word
    anywhere in a reader's, a reading's or a transcript's text
    (checks.shows_placeholder, rule B's own test: the "[unreadable]" marker
    the reader prompt asks for in place of each unreadable span, prompts.py,
    and the other placeholders a transcriber writes, whether or not the
    reader also listed the span; N1 of #289's fifth review).

    With `by_kind` (READ_WHOLE_BY_KIND's fields only), the last condition is
    asked of each label but one whose unreadable parts all stand inside a
    catalogue-number label's or a determination label's own content
    (_unreadable_inside_its_kind); every other condition stays."""
    from .checks import shows_placeholder

    if not run.coverage_confirmed or not run.regions:
        return False
    for region in run.regions:
        observed = [o for o in run.observations if o.region_id == region.id]
        named = [r for r in readings if r.region_id == region.id]
        if len(observed) < 2 or len(named) < 2 or any(not o.literal_text.strip() for o in observed):
            return False
    if any(not r.text.strip() for r in readings):
        return False
    aside = frozenset(region.id for region in run.regions
        if _unreadable_inside_its_kind(run, readings, region.id)) if by_kind else frozenset()
    observations = [o for o in run.observations if o.region_id not in aside]
    transcripts = [t for t in run.transcripts if t.region_id not in aside]
    texts = [*(o.literal_text for o in observations), *(r.text for r in readings if r.region_id not in aside),
        *(t.text or "" for t in transcripts)]
    if any(o.unreadable_spans for o in observations) or any(shows_placeholder(t) for t in texts):
        return False
    return not any(t.value_state == ValueState.UNREADABLE for t in transcripts)


# Habitat (lane B of the waiting-fields program, the coordinator's brief of
# 2026-11-24): its blank needs every label that could carry a habitat read
# whole, not the whole slide. A catalogue-number label's and a determination
# label's own content (its heading, number and museum name; its determiner's
# line) names no habitat, so an unreadable word on a line that writes only
# that content does not stop it (_whole_label_read's `by_kind`,
# _unreadable_inside_its_kind, _content_line). On the
# 19 cleared production records of 2026-11-24, rule A found 6 blank Habitats'
# labels not read whole: 5 for an unreadable part (one inside a determiner's
# name, d10333ff) and 1 for a label one reader read.
READ_WHOLE_BY_KIND = frozenset({"habitat"})
# What a catalogue-number label writes: the Field Museum's insect heading
# ("FMNH-INS", "FMNHINS", "FMNH"), the museum's name ("FIELD MUSEUM", and
# "CNHM", Chicago Natural History Museum, its name from 1943 to 1966), in any
# case, with no letter or digit right before or after it ("FMNH123" is none);
# and its number, five to nine digits with no digit beside them.
CATALOGUE_HEADING = re.compile(r"(?<![^\W_])(?:FMNH\W*INS|FMNH|FIELD\s+MUSEUM|CNHM)(?![^\W_])", re.IGNORECASE)
CATALOGUE_NUMBER = re.compile(r"(?<!\d)\d{5,9}(?!\d)")
# The fields a label of each kind may be drawn on for, and no other.
KIND_FIELDS = {"catalogue": frozenset({"fmnh_ins_number"}),
    "determination": frozenset({"taxon", "date_identified", IRN})}
# The words of a catalogue-number label's heading and name, folded.
CATALOGUE_WORDS = frozenset({"fmnh", "ins", "fmnhins", "field", "museum", "cnhm", "chicago", "natural", "history",
    "of"})
# Words that place or name a host, a substrate or a habitat ("ex Quercus", "on oak", "Host:", "Substrate:"),
# folded: a line that writes one is no determiner's line, whatever else it writes.
HABITAT_MARKERS = frozenset({"host", "hosts", "ex", "on", "in", "from", "under", "at", "hab", "habitat", "habitats",
    "sobre", "en", "sur", "auf", "bei", "unter", "bajo", "sous", "substrate", "substrates", "substrat", "sustrato",
    "substrato", "hospedero", "hospedante", "huesped", "hote", "wirt", "plant", "plants", "planta", "plante",
    "pflanze", "tree", "arbol", "arbre", "baum", "leaf", "leaves", "hoja", "feuille", "blatt", "flower", "flowers",
    "flor", "fleur", "nest", "nido", "soil", "suelo", "litter", "bark", "corteza", "dung", "log", "moss", "fungus",
    "fungi", "hongo", "grass", "cave", "cueva", "water", "agua"})
# The words checks.shows_placeholder reads as a placeholder, folded.
PLACEHOLDER_TOKENS = frozenset({"unreadable", "illegible", "illeg", "unclear"})


def _content_line(kind: str, line: str) -> bool:
    """Whether a line writes only a label kind's own content (_unreadable_inside_its_kind), its placeholder
    words aside (PLACEHOLDER_TOKENS; words are date_lines' tokens, folded, their periods dropped):
    - a determination label's line writes a determination marker (date_lines._determination), no word of
      HABITAT_MARKERS in any case, and every lower-case word is a determination or joining word, "by" or
      its kin, or a surname's particle ("van", "de"); a capitalised word, an initial or a number may be a
      name or a year;
    - a catalogue-number label's line writes the heading or the museum's name (CATALOGUE_HEADING) or the
      number (CATALOGUE_NUMBER), and every word is one of CATALOGUE_WORDS."""
    from .date_lines import _BY_WORDS, _JOINED, _PARTICLES, _TOKEN, _determination, _word

    tokens = [token for token in _TOKEN.findall(line) if _word(token) not in PLACEHOLDER_TOKENS]
    if kind == "catalogue":
        return bool(CATALOGUE_HEADING.search(line) or CATALOGUE_NUMBER.search(line)) and all(
            _word(token) in CATALOGUE_WORDS for token in tokens)
    return _determination(line) and not any(_word(token) in HABITAT_MARKERS for token in tokens) and all(
        token[:1].isupper() or _word(token) in _JOINED | _BY_WORDS | _PARTICLES for token in tokens)


def _unreadable_inside_its_kind(run, readings: Sequence[Reading], region_id: str) -> bool:
    """Whether every unreadable part of a label stands inside the content of a
    label that holds no habitat, judged on each of its texts (its readers'
    texts with their unreadable spans, its readings' and its transcripts'):
    - no transcript of it is marked unreadable;
    - it is one of two kinds, by its texts and the run's fields:
      a determination label (a line of one of its texts writes a determination
      marker, date_lines._determination: det., determ., determinavit and the
      others), or a catalogue-number label (a line writes the heading or the
      museum's name, CATALOGUE_HEADING, and no line a determination marker);
      no line of any of its texts names a collector (date_lines._collector:
      leg., coll. before a name and the others); and no field of the run is
      drawn on it but its kind's own (KIND_FIELDS): no other field names it
      as its source label, or holds a reading of it as its source, verbatim
      or settling reading (step.scientific_reasons reads the source label and
      the verbatim), or cites an evidence row of it;
    - every unreadable part of every text stands on a line of that text that
      writes only its kind's content (_content_line: a determiner's line, or
      the heading, the museum's name or the number), inside the determiner's
      name (after a marker with only initials between, or before one with only
      initials before it), or right after the heading, the name or a digit of
      the number (_after_a_name). A placeholder (checks.shows_placeholder) is found
      line by line (_placeholder_starts); a reader's listed unreadable span is
      found as written in each line (str.splitlines) of that reader's text, at
      every place it stands; a span the text does not hold, or that crosses a
      line break, is outside.
    A label of no such kind, or with an unreadable part anywhere else, is
    False: it must be read whole."""
    from .checks import shows_placeholder
    from .date_lines import _collector, _determination

    if declared_profile_of(run) is not None:
        return False
    if any(t.value_state == ValueState.UNREADABLE for t in run.transcripts if t.region_id == region_id):
        return False
    texts = [*((o.literal_text, tuple(o.unreadable_spans)) for o in run.observations if o.region_id == region_id),
        *((r.text, ()) for r in readings if r.region_id == region_id),
        *((t.text, ()) for t in run.transcripts if t.region_id == region_id and t.text)]
    lines = [line for text, _ in texts for line in text.splitlines()]
    if any(_collector(line, True) for line in lines):
        return False
    if any(_determination(line) for line in lines):
        kind = "determination"
    elif any(CATALOGUE_HEADING.search(line) for line in lines):
        kind = "catalogue"
    else:
        return False

    def inside(line: str) -> bool:
        return _content_line(kind, line)

    ids = {o.id for o in run.observations if o.region_id == region_id} | {r.observation_id for r in readings
        if r.region_id == region_id}
    cited = {item.id for item in run.evidence if item.region_id == region_id}
    if any(value.source_region_id == region_id or value.source_observation_id in ids
            or ids & {*value.verbatim_by_observation, *value.settled_observation_ids}
            or cited & set(value.evidence_ids) for key, value in run.fields.items() if key not in KIND_FIELDS[kind]):
        return False
    for text, spans in texts:
        held = text.splitlines()
        if shows_placeholder(text) and not any(shows_placeholder(line) for line in held):
            return False
        for line in held:
            starts = _placeholder_starts(line) if shows_placeholder(line) else []
            if shows_placeholder(line) and not starts:
                return False
            if starts and not (inside(line) and all(_after_a_name(kind, line, at, end) for at, end in starts)):
                return False
        for span in spans:
            # Found line by line (str.splitlines, every line break): a span on two lines, or one more often in
            # the text than in its lines, crosses a line break.
            within = [line for line in held if span in line]
            if (not span.strip() or len(span.splitlines()) != 1 or not within
                    or sum(line.count(span) for line in held) != text.count(span)
                    or any(not inside(line) or not all(_after_a_name(kind, line, found.start(), found.end())
                        for found in re.finditer(re.escape(span), line)) for line in within)):
                return False
    return True


def _placeholder_starts(line: str) -> list[tuple[int, int]]:
    """Where each placeholder of a line starts and ends, by the parts of checks.shows_placeholder's test: a
    DOUBT_PLACEHOLDERS text in any case, a PLACEHOLDER_WORDS word, bracketed periods, and three periods not
    right after "etc". A match inside another ("unreadable" inside "[unreadable]") is that one."""
    from .checks import _BRACKETED_PERIODS, _ELLIPSIS, _PLACEHOLDER_WORD, DOUBT_PLACEHOLDERS, _after_etc

    found = [(match.start(), match.end()) for placeholder in DOUBT_PLACEHOLDERS
        for match in re.finditer(re.escape(placeholder), line, re.IGNORECASE)]
    found += [(match.start(), match.end()) for match in (*_PLACEHOLDER_WORD.finditer(line),
        *_BRACKETED_PERIODS.finditer(line))]
    found += [(match.start(), match.end()) for match in _ELLIPSIS.finditer(line) if not _after_etc(line, match.start())]
    return sorted({(start, end) for start, end in found if not any(
        (other, last) != (start, end) and other <= start and end <= last for other, last in found)})


# Initials only: one letter and its period each ("R. E.", "R.D."), with spaces, commas and "&" between
# them; and what may stand between an unreadable part and the determination marker after it.
_ONLY_INITIALS = re.compile(r"(?:[\s,&]|(?<![^\W\d_])[^\W\d_]\.)*")
_ONLY_SPACES = re.compile(r"[\s,]*")


def _after_a_name(kind: str, line: str, at: int, end: int) -> bool:
    """Whether an unreadable part of a line of a label of `kind`, from `at` to `end`, stands where that kind's
    own content goes. For a determination label, inside the determiner's name, judged by the determination
    markers (date_lines._determination: det., determ. and the others; their spans from date_lines' tokens):
    - after a marker, with nothing but initials between them (_ONLY_INITIALS: "det. [unreadable]",
      "det. R. E. [unreadable]"; never "det. J. Smith [unreadable]"); or
    - before a marker, with nothing but spaces or a comma between them (_ONLY_SPACES) and one or more
      initials and nothing else from the line's start to the part ("J. [unreadable] det. 2021"; never
      "[unreadable] det. 2021" or "Substrate: Q. [unreadable]; det. R. E. Lewis").
    For a catalogue-number label, right after the heading or the museum's name (CATALOGUE_HEADING) or a
    digit of the number, spaces aside; never at the line's start."""
    from .date_lines import _TOKEN, _determination_ends, _word, _DETERMINATION_WORDS

    if kind == "catalogue":
        before = line[:at].rstrip()
        return bool(before) and (before[-1].isdigit()
            or any(found.end() == len(before) for found in CATALOGUE_HEADING.finditer(before)))
    ends = set(_determination_ends(line))
    markers = [token for token in _TOKEN.finditer(line) if token.end() in ends and _word(token.group())
        in _DETERMINATION_WORDS]
    return any(marker.end() <= at and _ONLY_INITIALS.fullmatch(line, marker.end(), at) for marker in markers) or any(
        end <= marker.start() and _ONLY_SPACES.fullmatch(line, end, marker.start())
        and line[:at].strip() and _ONLY_INITIALS.fullmatch(line, 0, at) for marker in markers)


def _code_label_unreadable(run, readings: Sequence[Reading], code: str) -> bool:
    """Whether part of a label that writes the morphocode `code` is
    unreadable, by rule A's test (_whole_label_read) on that label (B2 of
    #289's third review): a label any of whose readings, readers' texts or
    transcripts writes the code (checks.writes_code) has a reader's
    unreadable span, a transcript marked unreadable, or a placeholder for an
    unread word (checks.shows_placeholder) in a reader's, a reading's or a
    transcript's text. An unreadable word on the label may be the code's
    genus. True also when no text of the run writes the code."""
    from .checks import shows_placeholder, writes_code

    texts = [*((r.region_id, r.text) for r in readings), *((o.region_id, o.literal_text) for o in run.observations),
        *((t.region_id, t.text or "") for t in run.transcripts)]
    regions = {region for region, text in texts if writes_code(text, code)}
    return (not regions or any(o.unreadable_spans for o in run.observations if o.region_id in regions)
        or any(t.value_state == ValueState.UNREADABLE for t in run.transcripts if t.region_id in regions)
        or any(shows_placeholder(text) for region, text in texts if region in regions))


def _settled_places(run) -> tuple[str, ...]:
    """The literals of the run's place fields (country, province or state,
    county, city) settled on a place source's record: supported, with a
    literal and an authority_id. The qualifier doubt sign reads them
    (checks._qualifier_sign: "near Chicago" beside the settled city
    "Chicago"). apply_outcomes settles the places before the taxon, so
    _unmatched_taxon sees them, as the re-check (taxon_unmatched) does."""
    from .agreement import PLACE_ORDER

    values = [run.fields.get(key) for key in PLACE_ORDER]
    return tuple(value.literal for value in values if value is not None and value.state == ValueState.SUPPORTED
        and value.literal and value.authority_id)


def _doubt_on_the_labels(run, readings: Sequence[Reading]) -> tuple[str, ...]:
    """The signs of a doubtful or unreadable name (checks.DOUBT_SIGNS) that
    show anywhere on the specimen (B3 of #289's fourth review): in a
    reading's, a reader's or a transcript's text of any label, whether or
    not it writes the code; or a reader's unreadable span, or a transcript
    marked unreadable, on any label. The qualifier sign reads the run's
    settled places (_settled_places). Rule B refuses when any shows."""
    from .checks import doubt_signs

    texts = [*(r.text for r in readings), *(o.literal_text for o in run.observations),
        *(t.text or "" for t in run.transcripts)]
    unreadable = (any(o.unreadable_spans for o in run.observations)
        or any(t.value_state == ValueState.UNREADABLE for t in run.transcripts))
    return doubt_signs(texts, unreadable=unreadable, places=_settled_places(run))


# A Roman numeral I to XII, as the ontology's notations write a month in a date or a slide code
# ("IX -3- 66-10"): no genus.
_ROMAN = re.compile(r"(?:XII|XI|X|IX|VIII|VII|VI|V|IV|III|II|I)")


# A word the genus scan reads: a maximal run of letters, of any case (_genus_on_a_label).
_LETTERS = re.compile(r"[^\W\d_]+")


def _one_apart(first: str, second: str) -> bool:
    """Whether two words are equal or one character apart: one character changed, added or
    dropped ("grassland" and "Grassland", "McKinley" and "Mckinley"; "Mckinley" and "McKimley", two
    apart, are not)."""
    if first == second:
        return True
    if abs(len(first) - len(second)) > 1:
        return False
    if len(first) == len(second):
        return sum(a != b for a, b in zip(first, second)) == 1
    short, long = sorted((first, second), key=len)
    return any(long[:i] + long[i + 1:] == short for i in range(len(long)))


def _same_words(first: str, second: str) -> bool:
    """Whether two readers' texts at a unit write the same words, as many and in the same order,
    each at most a spelling variant of the other's (_one_apart): the genus scan carries one
    reader's accounted text to the other's only then (the coordinator's ruling on G51's round 3:
    "<female sign>" does not carry to "Epipsocus <female sign>")."""
    words, others = first.split(), second.split()
    return len(words) == len(others) and all(_one_apart(a, b) for a, b in zip(words, others))


def _genus_on_a_label(run, readings: Sequence[Reading]) -> str | None:
    """On the units path, for owner decision B (WP 2.T, the coordinator's rulings on rounds 1 and 2
    of #438's review): a word that may be a genus that some reading of some label of the specimen
    writes, the first found, or None. A word is a maximal run of letters, of any case
    ("Epipsocus", "epipsocus", "CYNOMYS", the "C" and the "pipiens" of "C. pipiens"), and any word
    may be a genus unless it is a word of checks.NOT_GENERA ("legs"), a Roman numeral I to XII in
    capitals, or lies wholly inside a span the specimen accounts for:
    - a settled field's occurrence where its provenance places it: each label row the supported
      value of another field cites, at the literal offsets its locator names in the reading it
      names (organiser.parse_locator), else where that reading's label writes the row's excerpt in
      the readings the row cites; and each reader's verbatim of that value, where that reader's
      text writes it. The same text elsewhere is not accounted for. A habitat settled on text
      read from the transcript over consecutive lines (_over_lines) accounts for nothing: its
      words may be a genus as on origin/main 3eb37c11, which refused that answer (lane H4,
      round 2 of #464);
    - a whole token of an ontology notation ("CNHM", "Prov.", "det.", the sex signs; "C." accounts
      for "C" alone), a code with no genus (checks.NO_GENUS), a catalogue number with its prefix
      (field_validators.CATALOG: "FMNHINS 4486784"), or a keyed line's key (one of the 20 fields'
      keys and a colon at a line's start, as Workflow.parse reads "habitat: Mossy forest").
    A word is accounted for only when one single span holds all of it: a word only partly inside
    one, or inside two that meet ("Epi" and "psocus" of two fields), is not. A unit
    (Reading.units) some reader's text of which one span holds whole is accounted for in every
    reader of it whose text there writes the same words, each at most one character apart
    (_same_words). A word no
    span accounts for, on any label, may be the specimen's genus, as "Epipsocus" on a label of its
    own beside a label writing "Sp.30": then decision B does not apply."""
    from specimen_digitization.application.field_validators import CATALOG
    from specimen_digitization.application.organiser import parse_locator
    from specimen_digitization.ontology import ontology

    from .checks import NO_GENUS, NOT_GENERA

    profile = declared_profile_of(run)
    if profile is not None:
        return None
    rows = {item.id: item for item in run.evidence}
    # Each reading's accounted spans, kept apart: a word is accounted for only inside one of them.
    spans: dict[str, list[tuple[int, int]]] = {reading.name: [] for reading in readings}
    # A keyed line's key (Workflow.parse reads "habitat: Mossy forest"): one of the 20 fields' keys.
    keys = re.compile(r"^[^\S\n]*(?:" + "|".join(map(re.escape, FIELD_TOOLS)) + r")[^\S\n]*:", re.MULTILINE)
    patterns = [NO_GENUS, CATALOG, keys,
        *(pattern for notation in ontology().notations for pattern in notation.patterns)]

    def mark(reading: Reading, start: int, end: int) -> None:
        start, end = max(start, 0), min(end, len(reading.text))
        if end > start:
            spans[reading.name].append((start, end))

    def inside(reading: Reading, start: int, end: int) -> bool:
        return any(low <= start and end <= high for low, high in spans[reading.name])

    def mark_text(reading: Reading, text: str) -> None:
        words = text.split()
        if words:
            for match in re.finditer(r"\s+".join(map(re.escape, words)), reading.text):
                mark(reading, *match.span())

    for reading in readings:
        for pattern in patterns:
            for match in pattern.finditer(reading.text):
                mark(reading, *match.span())
    human = human_keys(run)
    for key, value in run.fields.items():
        # A habitat settled on text read over consecutive lines accounts for nothing (_over_lines).
        if key == "taxon" or value.state != ValueState.SUPPORTED or _over_lines(run, key, value, human):
            continue
        for item in (rows[i] for i in value.evidence_ids if i in rows and rows[i].kind == "literal"):
            location = parse_locator(item.locator)
            named = [r for r in readings if location is not None and r.name == location.label
                and r.observation_id == location.observation_id]
            if named and named[0].text[location.literal_start:location.literal_end].strip():
                mark(named[0], location.literal_start, location.literal_end)
                continue
            for reading in readings:
                if reading.region_id == item.region_id and reading.observation_id in item.observation_ids:
                    mark_text(reading, item.excerpt)
        for observation, text in value.verbatim_by_observation.items():
            for reading in readings:
                if reading.observation_id == observation and text:
                    mark_text(reading, text)
    for reading in readings:
        for unit in (reading.units.units if reading.units is not None else ()):
            texts = [(other, span) for other in readings for observation, span in unit.readers.items()
                if other.observation_id == observation and other.region_id == reading.region_id
                and span.end <= len(other.text)]
            covered = [other.text[span.start:span.end] for other, span in texts
                if span.end > span.start and inside(other, span.start, span.end)]
            for other, span in texts:
                if any(_same_words(text, other.text[span.start:span.end]) for text in covered):
                    mark(other, span.start, span.end)
    for reading in readings:
        for match in _LETTERS.finditer(reading.text):
            word = match.group()
            if inside(reading, *match.span()) or word.casefold() in NOT_GENERA or _ROMAN.fullmatch(word):
                continue
            return word
    return None


def _organiser_texts(task: FieldTask, readings: Sequence[Reading]) -> list[tuple[str, frozenset]]:
    """What the organiser found for the field, each text with where it stands
    in the readings: its candidates' literals, where their quotes stand in
    their readings (_candidate_spans); its value's literal, wherever the
    readings of its label write it as whole tokens (_occurrences); and each
    reader's verbatim, wherever that reader's reading writes it so."""
    by_name = {reading.name: reading for reading in readings}
    found = []
    for candidate in task.candidates:
        reading = by_name.get(candidate.reading)
        found.append((candidate.literal, _candidate_spans(reading, candidate) if reading is not None else frozenset()))
    current = task.current
    if current.literal:
        found.append((current.literal, _occurrences(current.literal,
            [r for r in readings if current.source_region_id in (None, r.region_id)])))
    for observation, text in current.verbatim_by_observation.items():
        found.append((text, _occurrences(text, [r for r in readings if r.observation_id == observation])))
    return [(text, spans) for text, spans in found if text and text.strip()]


def _over_lines(run, key: str, value: FieldValue, human: frozenset[str]) -> bool:
    """Whether a stored value IS the habitat research settled on text its expert read from the
    transcript over consecutive lines (agreement.GIVES_WAY; lane H4), as research left it. A test
    of the stored value (the coordinator's ruling R5 of 2026-11-21 on round 6 of #464's review):
    the field is not in `human` (the caller's set: a decision carried into the run), the literal
    holds a line break, and research's mark for the field (run.dependencies[OVER_LINES], written
    by _settled where it settles such a literal) holds the digest of this value, its literal and
    each reader's verbatim of it (_value_digest).

    So: a value a person confirmed or changed at the decision endpoint is the person's, not such
    a value, whatever its text (second_opinion.decided withdraws the mark for the decided field);
    a habitat research settles so after that, in a Retry or after a re-parse, is
    research's again, whatever Run.person_decided_fields still holds (_settled writes the mark
    anew); and a mark left behind by a value that was replaced with no withdrawal names no stored
    value unless literal and every verbatim are the same text again. Two records kept per FIELD
    decided this before and each outlived the value it was written for: the finding
    transcript_literal:<field> (through round 4; round 5's sequence, a one-line value a person
    extended) and second_opinion.authority (round 5's ruling R4', replaced by R5; round 6's
    sequences, a decision of an earlier value). Neither takes part now. The finding keeps
    origin/main's meaning, a literal the field's expert read from the transcript on this run.
    Pinned through the workflow and the decision endpoint in
    tests/field_research/test_habitat_over_lines_is_the_stored_value.py.

    origin/main 3eb37c11 read a habitat from the
    transcript within one line only; a habitat with a line break settled there only as a whole
    organiser candidate, which _settled does not mark and which is not such a value. In the readers
    found where a settled value's text relaxes another field's decision, such a habitat counts for
    nothing, the whole value (its literal, each reader's verbatim of it, its label rows): the
    coordinator's rulings of 2026-11-21 on review rounds 2 and 3 of #464. The readers found:
    _settled_claims (rule A's mark), _unplaced_text (a line of places), _genus_on_a_label
    (owner decision B) and ontology_checks.stage (the precise location's extent check) call this
    function. The guard, _taken, does not: within an attempt it goes by the answer (`silent`),
    and a stored habitat claims its text there as any stored value does."""
    from .agreement import GIVES_WAY

    return (key in GIVES_WAY and key not in human and bool(value.literal) and "\n" in value.literal
        and _over_lines_marks(run).get(key) == _value_digest(value))


def _settled_claims(run, readings: Sequence[Reading]) -> list[tuple[str, str, frozenset]]:
    """Each settled value's field and literal, with where the literal stands
    (_claims_text, _value_spans): the text the run's settled values hold. A
    habitat settled on text read from the transcript over consecutive lines
    (_over_lines) holds none here: rule A marks no other field absent because
    of it, as on origin/main 3eb37c11, which refused that answer (lane H4, the
    coordinator's ruling of 2026-11-21 on review round 1 of #464)."""
    evidence = {item.id: item for item in run.evidence}
    human = human_keys(run)
    return [(key, value.literal, _value_spans(value, readings, evidence)) for key, value in run.fields.items()
        if _claims_text(key, value, human) and not _over_lines(run, key, value, human)]


# Punctuation and spaces at the start and at the end of a text, which rule A's
# comparison of an organiser text with a settled literal leaves aside (_bare).
LEADING, TRAILING = re.compile(r"^[\W_]+"), re.compile(r"[\W_]+$")


def _bare(text: str) -> str:
    """A text compared without letter case or the punctuation around it:
    "Trampa de luz." and "trampa de luz" are one text."""
    return TRAILING.sub("", LEADING.sub("", text)).casefold()


def _held_by_another_kind(key: str, text: str, spans: frozenset,
        claims: Sequence[tuple[str, str, frozenset]]) -> str | None:
    """The field of another kind (agreement.may_share_text) whose settled
    literal is the organiser's text for this field, letter case and the
    punctuation around it aside (_bare), where it stands: every place the
    text stands (`spans`; at least one), less that punctuation, lies inside
    where that literal stands, in the same reading. A settled value that
    only holds the text inside a longer literal ("cloud forest nr. Finca
    Moca" beside the organiser's precise location "nr. Finca Moca") does
    not. None otherwise."""
    from .agreement import may_share_text

    if not spans or not _bare(text):
        return None
    # Where the text stands, less the punctuation around it (each span is the
    # text's whole length).
    first = len(text) - len(LEADING.sub("", text))
    last = len(TRAILING.sub("", text))
    spans = frozenset((name, start + first, start + last) for name, start, _ in spans)
    for other, literal, theirs in claims:
        if other != key and not may_share_text(key, other) and _bare(text) == _bare(literal) and all(
                any(name == theirs_name and theirs_start <= start and end <= theirs_end
                    for theirs_name, theirs_start, theirs_end in theirs)
                for name, start, end in spans):
            return other
    return None


def _inside_a_settled_place(run, key: str, text: str) -> bool:
    """Whether the text names part of another supported place field's
    literal, word for word: its words, by the place comparison key
    (agreement.place_name: case, accents and punctuation aside, "Mt." read as
    "mount"), are a run of whole words of that literal's ("Mt. McKinley" in
    "E. slope Mt. McKinley"; never "Lee" in "Leesburg"). A text that writes a
    unit word of its own ("Cook County", "Davao Prov.", "Chimaltenango Dept.",
    "Mun. Yepocapa"; georef_locality.UNIT_WORDS) names a place of its own
    field and never counts."""
    from specimen_digitization.application.georef_locality import UNIT_WORDS, fold

    from .agreement import place_name

    words = place_name(text).split()
    if not words or any(word in UNIT_WORDS for word in fold(text).split()):
        return False
    for other in PLACE_TEXT_FIELDS:
        value = run.fields.get(other)
        if other == key or value is None or value.state != ValueState.SUPPORTED or not value.literal:
            continue
        within = place_name(value.literal).split()
        if any(within[start:start + len(words)] == words for start in range(len(within) - len(words) + 1)):
            return True
    return False


def _elevation_written(run, readings: Sequence[Reading]) -> bool:
    """Whether any reading writes an elevation: as the place tool reads one
    (georef_locality.read_locality), in its whole text or in any one line;
    a number in metres above sea level (SEA_LEVEL_METRES: "2000 msnm",
    "1200 masl", "1200 m.s.n.m.", "1200 m snm"), which the place tool does
    not read when written as one word; or a number and a unit it does not
    read (NUMBER_AND_UNIT: "1200 mts.", "1200 metros", "1200 msm", "6400
    pies", "6400 p.s.n.m.", and "1200 m" or "1200 m." too)."""
    from specimen_digitization.application.georef_locality import read_locality

    texts = dict.fromkeys([*(r.text for r in readings), *(o.literal_text for o in run.observations)])
    return any(SEA_LEVEL_METRES.search(text) or NUMBER_AND_UNIT.search(text) for text in texts) or any(
        read_locality(part).elevations for text in texts for part in (text, *text.splitlines()) if part.strip())


def _place_settled_below_province(run) -> bool:
    """A city or county is supported: a precise location the label does not
    state then adds nothing finer than the places settled."""
    return any((run.fields.get(key) or FieldValue()).state == ValueState.SUPPORTED for key in ("city", "county"))


def _settled_place_texts(run) -> list[tuple[str, str]]:
    """The texts of the settled country, province or state, county and city
    (agreement.PLACE_ORDER; settled as _claims_text says), each with its
    field: each value's literal, its value (normalized and parsed) and each
    reader's verbatim it keeps."""
    from .agreement import PLACE_ORDER

    human = human_keys(run)
    texts: list = []
    for key in PLACE_ORDER:
        value = run.fields.get(key)
        if value is not None and _claims_text(key, value, human):
            texts += [(key, text) for text in (value.literal, value.normalized, value.parsed,
                *value.verbatim_by_observation.values())]
    return [(key, text) for key, text in dict.fromkeys(texts) if isinstance(text, str) and text.strip()]


def _beside_places(text: str, places: Sequence[tuple[str, tuple[str, ...]]]) -> tuple[list[str], list[frozenset]]:
    """The text's words (georef_locality.fold: letter case, accents and
    punctuation aside) and, for each, the settled place fields whose whole
    text (`places`: each field with its text's words) is a run of words
    holding it; none for a word no settled place's text holds."""
    from specimen_digitization.application.georef_locality import fold

    words = fold(text).split()
    owners: list[frozenset] = [frozenset()] * len(words)
    for key, place in places:
        for start in range(len(words) - len(place) + 1):
            if tuple(words[start:start + len(place)]) == place:
                for i in range(start, start + len(place)):
                    owners[i] = owners[i] | {key}
    return words, owners


def _marks_a_settled_place(words: Sequence[str], owners: Sequence[frozenset], i: int) -> bool:
    """Whether word `i` is an administrative marker standing next to the
    settled place of the level it marks (admin_markers.ADMIN_MARKERS): the
    word right before it, or right after it, is that place's. One of
    AFTER_A_NAME ("Co.") counts only after the name ("Cook Co.", never "Co.
    Chirripo", a hill). "Boulder, Co." beside the settled city "Boulder"
    marks no settled county, and "Ionia Twp." marks nothing (a township is no
    marker)."""
    from .admin_markers import ADMIN_MARKERS, AFTER_A_NAME

    levels = ADMIN_MARKERS.get(words[i], frozenset())
    before = owners[i - 1] if i > 0 else frozenset()
    after = owners[i + 1] if i + 1 < len(words) and words[i] not in AFTER_A_NAME else frozenset()
    return bool(levels & (before | after))


def _only_markers(words: Sequence[str], owners: Sequence[frozenset]) -> bool:
    """Whether the words that are no settled place's (at least one) are all
    administrative markers next to the settled place of their level
    (_marks_a_settled_place)."""
    left = [i for i, inside in enumerate(owners) if not inside]
    return bool(left) and all(_marks_a_settled_place(words, owners, i) for i in left)


def _misread_marker(word: str, marker: str) -> bool:
    """Whether a reader's word may be a misreading of a marker: letters only,
    as long as the marker, one letter different ("mum" for "mun"), and no
    word or abbreviation for a place's feature (admin_markers.
    PLACE_FEATURE_WORDS: never "mtn", a mountain, "run", a stream, "cr" or
    "ck", a creek, or "mt" for "kt")."""
    from specimen_digitization.application.georef_locality import letters_apart

    from .admin_markers import PLACE_FEATURE_WORDS

    return (word.isalpha() and len(word) == len(marker) and letters_apart(word, marker) == 1
        and word not in PLACE_FEATURE_WORDS)


def _admin_markers(run, texts: Sequence[str]) -> str | None:
    """The administrative markers, as the texts write them ('"Mun."'), when
    they are all that these texts of a precise location give beyond the
    settled places; None otherwise. Each text's words are taken less every run of words
    that is a settled country's, province's or state's, county's or city's
    whole text (_settled_place_texts, _beside_places). What is left of at
    least one text is administrative markers only, each next to the settled
    place of the level it marks (_only_markers: "Mun." of "Yepocapa, Mun.
    Chimaltenango" beside the settled city "Yepocapa" and province
    "Chimaltenango", "Kreis" of "Kreis Ahrweiler" beside the settled county
    "Ahrweiler", "Pref." of "Nagano Pref."); what is left of every other
    text is nothing, markers only, or the same words with, in a marker's
    place, a word that may be a misreading of it (_misread_marker:
    105526328's 3B "Yepocapa, Mum." beside 3A's "Yepocapa, Mun.", but never
    "Yepocapa, Mtn."). Any other word left ("E. slope Mt. McKinley", "5 km
    N of", "Finca Moca", "Twp.") gives None: that text names a place of its
    own, or readers that differ on more than a marker."""
    from specimen_digitization.application.georef_locality import fold

    places = [(key, place) for key, place in dict.fromkeys((key, tuple(fold(text).split()))
        for key, text in _settled_place_texts(run)) if place]
    if not places:
        return None
    read = [(text, *_beside_places(text, places)) for text in texts]
    marked = [(text, words, owners) for text, words, owners in read if _only_markers(words, owners)]
    if not marked:
        return None
    for text, words, owners in read:
        if all(owners) or _only_markers(words, owners):
            continue
        if not any(len(words) == len(theirs) and all(word == their or (not inside and _misread_marker(word, their))
                for word, their, inside in zip(words, theirs, their_owners, strict=True))
                for _, theirs, their_owners in marked):
            return None
    shown = []
    for text, words, owners in marked:
        markers = {word for word, inside in zip(words, owners, strict=True) if not inside}
        written = [token.strip(",;:") for token in text.split() if fold(token) in markers]
        shown += written or sorted(markers)
    return ", ".join(f'"{marker}"' for marker in dict.fromkeys(shown))


# Why a county or a city whose every text on the label is the text of a
# settled place above it has no value (_only_a_place_above), and its reason
# when it clears as not on the label (mark_not_on_label). The place above is
# named as the app names it (prompts.FIELD_LABELS).
BELOW_A_PLACE = {"county": "county", "city": "city"}
PLACE_ABOVE = 'The readings write no {key} of their own: "{text}" is the text of the {field} field.'
PLACE_ABOVE_NOT_ON_LABEL = ('Not on the label: the readings write no {key} of their own; "{text}" is the '
    "text of the {field} field.")


def _places_above(run, key: str, readings: Sequence[Reading], evidence: Mapping[str, Evidence],
        human: frozenset[str]) -> list[tuple[str, frozenset, tuple[str, ...]]]:
    """Each place field above `key` (agreement.PLACE_ORDER), nearest first,
    whose value claims its text (_claims_text), with where that text stands
    and the names it goes by: its literal where it stands as whole tokens in
    the readings of its labels (_value_spans), and each reader's verbatim it
    keeps where that reader's reading writes it (_occurrences), each only in
    a reading that writes it once: in "Chimaltenango, Chimaltenango" which
    one is the province's is unknown. A verbatim counts only when it names
    the place: by the place comparison key it is the literal, the value or
    an expansion it settled through, or one letter from one (93e61763's
    "Chimaltenago" for "Chimaltenango"), and never another reader's other
    text the field keeps (48a71d53's 1B "Mindanao" beside the literal
    "Davao Prov."). A field whose text stands nowhere so is left out. Its
    names are those texts, its value and the expansions it settled
    through."""
    from specimen_digitization.application.georef_locality import one_letter_apart

    from .agreement import PLACE_ORDER, place_name

    def once(spans):
        return {span for span in spans if sum(name == span[0] for name, _, _ in spans) == 1}

    found = []
    for other in reversed(PLACE_ORDER[:PLACE_ORDER.index(key)]):
        value = run.fields.get(other)
        if value is None or not _claims_text(other, value, human):
            continue
        own = [name for name in (value.literal, value.normalized, value.parsed, *_expansions(other, value, evidence))
            if name]
        verbatims = {observation: text for observation, text in value.verbatim_by_observation.items()
            if text and any(place_name(text) == place_name(name) or one_letter_apart(text, name) for name in own)}
        spans = once(_value_spans(value, readings, evidence))
        for observation, text in verbatims.items():
            spans |= once(_occurrences(text, [r for r in readings if r.observation_id == observation]))
        if not spans:
            continue
        found.append((other, frozenset(spans), tuple(dict.fromkeys([*own, *verbatims.values()]))))
    return found


def _within(text: str, spans: frozenset, theirs: frozenset) -> bool:
    """Whether every place the text stands (`spans`; at least one), less the
    punctuation around it (_bare), lies inside one of `theirs`, in the same
    reading."""
    if not spans or not _bare(text):
        return False
    first, last = len(text) - len(LEADING.sub("", text)), len(TRAILING.sub("", text))
    return all(any(name == theirs_name and theirs_start <= start + first and start + last <= theirs_end
            for theirs_name, theirs_start, theirs_end in theirs)
        for name, start, _ in spans)


def _words_written(text: str, readings: Sequence[Reading]) -> bool:
    """Whether some reading writes the text's words, by the place comparison
    key (agreement.place_name), as a run of its own words."""
    from .agreement import place_name

    want = place_name(text)
    return bool(want) and any(f" {want} " in f" {place_name(reading.text)} " for reading in readings)


def _held_above(run, key: str, task: FieldTask, answer: FieldAnswer, readings: Sequence[Reading], *,
        evidence: Mapping[str, Evidence], human: frozenset[str]) -> tuple[str, str] | None:
    """(a text, the place field above that holds it) when every text the label
    gives this county or city is the text of a place field above it that
    claims its text (_places_above), or None. The texts are the organiser's
    (_organiser_texts) and the answer's literal and options, each where it
    stands in the readings as whole tokens (_occurrences). A text that stands
    somewhere is held where every place it stands, less the punctuation
    around it, lies inside that field's text (_within): 93e61763's
    "Chimaltenago," inside reader 2B's verbatim "Chimaltenago" of the
    province, never the second "Chimaltenango" of "Chimaltenango,
    Chimaltenango". An option no reading writes is held when it is one of
    that field's names, or one letter from one (agreement.place_name,
    one_letter_apart: 9cc24b07's "Chimaltenango Department" for the
    province "Chimaltenago"); one whose words a reading writes otherwise is
    the label's own text, which no place above holds; any other is a
    source's name for a place the label does not write (f35af3a5's "Davao
    City"), which the label gives no field, and is left aside. At least one
    text must be held."""
    from specimen_digitization.application.georef_locality import one_letter_apart

    from .agreement import place_name

    above = _places_above(run, key, readings, evidence, human)
    if not above:
        return None
    texts = list(_organiser_texts(task, readings))
    texts += [(text, _occurrences(text, readings))
        for text in dict.fromkeys((answer.literal, *answer.options)) if text and text.strip()]
    held = None
    for text, spans in texts:
        holder = next((field for field, theirs, _ in above if _within(text, spans, theirs)), None)
        if holder is None and not spans:
            want = place_name(text)
            holder = next((field for field, _, names in above if want and any(
                want == place_name(name) or one_letter_apart(text, name) for name in names)), None)
            if holder is None and not _words_written(text, readings):
                continue
        if holder is None:
            return None
        held = held or (text, holder)
    return held


def _only_a_place_above(run, tasks_by_key: Mapping[str, FieldTask], applied: Mapping[str, FieldOutcome],
        added: Mapping[str, Sequence[str]], readings: Sequence[Reading], *, evidence: dict,
        decisions: dict[str, dict],
        received: Mapping[str, Sequence[SourceAnswer]] | None = None) -> dict[str, tuple[str, str]]:
    """A county or a city researched in this attempt whose expert's answer
    left it ambiguous or unresolved (an answer and no failure, not
    label_lacks_value, not finalized without a model call), when every text
    the label gives it is the text of a settled place above it
    (_held_above), names no place of its own: one
    written place is one field's (agreement.IS_THE_PROVINCE: a province is
    never also the county), so 93e61763's "Chimaltenango," on the line its
    province settled on, as the department, is no county, however many
    second-level units of that name the sources hold. The resolver's
    fallback counts too, when its expert asked at least one source: the
    name each of its lookups asked about (sources.place_name, the query's
    first comma-separated part) is taken as one of its answer's options, so
    each must be the settled place's text or a name no reading writes.
    f35af3a5's city in the second rerun of 2026-10-18 asked about "Davao",
    cut from the settled province "Davao, Prov.", and "Davao City"; a
    fallback whose expert asked about a town the label writes ("Tagum")
    keeps the field. It is not present, as
    label_lacks_value makes it, citing the sources the answer cites, with a
    reason naming the field that holds the text (PLACE_ABOVE), whether or not
    every source its expert asked answered, since the text is the settled
    place's either way; the rows its value added and its transcript_literal
    finding are dropped. Its trace keeps the code of a check that refused
    the expert's resolved answer, else names "place_above_text_only". The county
    first, so a city never counts a county made so. Rule A then judges it as
    a field whose expert found none (mark_not_on_label). Returns {key: (the
    text, the field holding it)} for rule A. Checked once every place is in."""
    from .prompts import FIELD_LABELS
    from .sources import place_name

    human = human_keys(run)
    received = {} if received is None else received
    found: dict[str, tuple[str, str]] = {}
    for key, named in BELOW_A_PLACE.items():
        task, outcome, value = tasks_by_key.get(key), applied.get(key), run.fields.get(key)
        answer = outcome.answer if outcome is not None else None
        if (task is None or answer is None or key in human or outcome.failure is not None
                or answer.outcome == "label_lacks_value" or outcome.finalized_without_model
                or value is None or value.state not in (ValueState.AMBIGUOUS, ValueState.UNRESOLVED)):
            continue
        if outcome.fallback:
            # The fallback keeps no answer of the expert's: what it asked the
            # sources about stands for what it tried.
            asked = [place_name(item.query) for item in received.get(key, ())
                if item.query and not item.query.lstrip().startswith("{")]
            if not asked:
                continue
            answer = answer.model_copy(update={"options": list(dict.fromkeys(asked))})
        held = _held_above(run, key, task, answer, readings, evidence={item.id: item for item in run.evidence},
            human=human)
        if held is None:
            continue
        dropped = set(added.get(key, ()))
        run.evidence[:] = [item for item in run.evidence if item.id not in dropped]
        for item_id in dropped:
            evidence.pop(item_id, None)
        run.findings[:] = [finding for finding in run.findings if finding.reason_code != transcript_code(key)]
        cited = [e for e in answer.source_evidence_ids if e in evidence and evidence[e].kind != "literal"]
        text, field = held[0], FIELD_LABELS.get(held[1], held[1])
        run.fields[key] = _unsettled(task, ValueState.NOT_PRESENT, cited=cited,
            reason=f"{PLACE_ABOVE.format(key=named, text=text, field=field)} {answer.explanation}")
        # A check that refused the expert's answer first keeps its code.
        decisions.setdefault(key, {}).setdefault("refusal", "place_above_text_only")
        found[key] = (text, field)
    return found


def not_on_label_excerpt(key: str, readings: Sequence[Reading], *, markers: bool = False,
        place: bool = False, above: bool = False) -> str:
    """The excerpt of a field's not-on-the-label check row: the readings it
    names, by name and observation. For a county or a city whose every text
    is a settled place's above it (`above`: _only_a_place_above), it says so
    instead. The old first pass's research also wrote a precise location's
    row, whose readings write only an administrative marker beside the places
    settled (`markers`) or no finer place (`place`): not_on_label reads such a
    row on a run of that path."""
    names = ", ".join(r.name for r in readings)
    said = (f"beside the places settled, the readings {names} write only an administrative marker" if markers
        else f"beside the places settled, the readings {names} write no finer place" if place
        else f"the readings {names} write only the text of a settled place above it" if above
        else f"none of the readings {names} states it and its expert found none")
    return (f"{key}: not on the label; {said}\n"
        + "readings: " + "; ".join(f"{r.name} {r.observation_id}" for r in readings))


def mark_not_on_label(run, profile: CollectionProfile, tasks: Sequence[FieldTask],
        outcomes: Sequence[FieldOutcome], *, readings: Sequence[Reading] | None = None,
        asset_id: str | None = None, blobs=None, why: dict[str, str] | None = None,
        above: Mapping[str, tuple[str, str]] | None = None) -> list[str]:
    """Owner decision A (2026-10-09): a field on the profile's list
    (not_on_label_keys) that a person has not decided, researched in this
    attempt, is marked "not on the label" when all of these hold:
    1. its expert answered label_lacks_value, with no failure, and the field
       was not finalized without a model call (a fallback answer is
       sources_cannot_resolve, so it never qualifies); or, for a county or a
       city, its every text was a settled place's above it (`above`:
       _only_a_place_above), with no failure and not finalized without a
       model call;
    2. its value is still not present (a value derive.fill derived is kept);
    3. label coverage is confirmed, every label has two or more readings and
       every reading has text (_whole_label_read);
    4. no part of any label is unreadable (_whole_label_read); for the
       Habitat (READ_WHOLE_BY_KIND), no part of any label but a
       catalogue-number or a determination label's own content
       (_unreadable_inside_its_kind), every other field's reason code staying
       "label_not_read_whole" where only that holds;
    5. the organiser found no text for it (_organiser_texts), judged after
       every value of this attempt is made: a text counts as absent when it
       is, where it stands, the literal a field of another kind settled
       (_held_by_another_kind: letter case and surrounding punctuation
       aside; this attempt's, an earlier attempt's or a person's value;
       _claims_text), so 105526328's "trap", which the organiser offered as
       the habitat, is absent once the collecting method settles on "trap"
       (and the method's "trap" once the habitat settles on it); text only
       inside a longer settled literal still counts; for a county, a city
       or a precise location, a text also counts as absent when its whole
       words, by the place comparison key, are a run of the words of
       another supported place field's literal, and it writes no unit word
       of its own (_inside_a_settled_place); for a county or a city, also
       when every place it stands, less the punctuation around it, lies
       inside the text of a place above it that claims its text
       (_places_above, _within: 48a71d53's "Davao Prov." under its settled
       province "Davao Prov."); and
       for a precise location, the texts left count as absent when, beside
       the places settled, they write only an administrative marker, or
       readers differ only in one (_admin_markers);
    6. for an elevation, no reading writes an elevation (_elevation_written);
    7. it is not the precise location: a label that names a town has a
       precise location, its locality as written (the ontology's rule
       precise_location_extent), so a precise location is never marked.
    The value then cites one check row (kind "derived", locator
    "check:not_on_label") naming every reading of the run, and its reason
    starts "Not on the label:" (for a county or a city in `above`, the row's
    excerpt and record and the reason say the readings write only a settled
    place's text, the record and the reason naming that place's field:
    PLACE_ABOVE_NOT_ON_LABEL). The row has no
    observation_ids: one row may not cite readings of several labels
    (integrity.verify_evidence), so its excerpt and stored record name them
    (not_on_label_excerpt). A row an
    earlier attempt wrote is dropped from a field researched again. Returns
    the keys marked; ``why`` collects, as a code, why each field whose
    expert answered label_lacks_value was not marked (trace_fields)."""
    readings = run_readings(run) if readings is None else readings
    tasks_by_key = {task.key: task for task in tasks}
    by_key = {o.key: o for o in outcomes if o.key in tasks_by_key}
    human = human_keys(run)
    why = {} if why is None else why
    above = {} if above is None else above
    lacking = {key for key, o in by_key.items() if key not in human and o.failure is None and o.answer is not None
        and (o.answer.outcome == "label_lacks_value" or key in above) and not o.finalized_without_model}
    rows = {item.id: item for item in run.evidence}
    for key in by_key:
        value = run.fields.get(key)
        if key in human or value is None:
            continue
        for stale in [i for i in value.evidence_ids if i in rows and rows[i].locator == NOT_ON_LABEL_CHECK]:
            value.evidence_ids.remove(stale)
            value.evidence_relations.pop(stale, None)
    allowed = not_on_label_keys(profile)
    whole = bool(allowed) and _whole_label_read(run, readings)
    # Read whole label by label (READ_WHOLE_BY_KIND): only those fields may be marked.
    by_kind = (allowed & READ_WHOLE_BY_KIND if allowed and not whole and allowed & READ_WHOLE_BY_KIND & lacking
        and _whole_label_read(run, readings, by_kind=True) else frozenset())
    if not allowed or not (whole or by_kind):
        why.update(dict.fromkeys(lacking, "label_not_read_whole" if allowed else "not_listed"))
        return []
    if not whole:
        why.update(dict.fromkeys(lacking - by_kind, "label_not_read_whole"))
    elevation = claims = None
    places_above: dict[str, list] = {}
    marked = []
    for key in field_keys(profile):
        if not whole and key not in by_kind:
            continue
        outcome, value = by_key.get(key), run.fields.get(key)
        if key not in allowed or key in human or outcome is None or value is None:
            if key in lacking:
                why[key] = "not_listed"
            continue
        answer = outcome.answer
        if key not in lacking:
            continue
        if value.state != ValueState.NOT_PRESENT or any((value.literal, value.parsed, value.normalized,
                value.authority_id, value.authority_identity, value.verbatim_by_observation)):
            why[key] = "value_present"
            continue
        claims = _settled_claims(run, readings) if claims is None else claims
        if key in BELOW_A_PLACE and key not in places_above:
            places_above[key] = _places_above(run, key, readings, rows, human)
        found = [text for text, spans in _organiser_texts(tasks_by_key[key], readings)
            if not (key in INSIDE_A_PLACE and _inside_a_settled_place(run, key, text))
            and not any(_within(text, spans, theirs) for _, theirs, _ in places_above.get(key, ()))
            and _held_by_another_kind(key, text, spans, claims) is None]
        if found and not (key == "precise_location" and _admin_markers(run, found) is not None):
            why[key] = "organiser_found_text"
            continue
        if key in ELEVATION_FIELDS:
            elevation = _elevation_written(run, readings) if elevation is None else elevation
            if elevation:
                why[key] = "elevation_written"
                continue
        if key == "precise_location":
            why[key] = "precise_location_extent"
            continue
        held = above.get(key)
        record = json.dumps({"field_key": key, "check": "not_on_label", "readings": [
            {"name": r.name, "region_id": r.region_id, "observation_id": r.observation_id,
             "input_source": r.input_source} for r in readings],
            **({"place_above": held[1]} if held is not None else {})}, sort_keys=True).encode()
        row = Evidence(kind="derived", asset_id=asset_id, source=SOURCE, locator=NOT_ON_LABEL_CHECK,
            excerpt=not_on_label_excerpt(key, readings, above=held is not None),
            raw_ref=blobs.put(record) if blobs is not None else None,
            digest=hashlib.sha256(record).hexdigest() if blobs is not None else None)
        run.evidence.append(row)
        value.evidence_ids.append(row.id)
        value.evidence_relations[row.id] = "supports"
        said = (PLACE_ABOVE_NOT_ON_LABEL.format(key=BELOW_A_PLACE[key], text=held[0], field=held[1])
            if held is not None else NOT_ON_LABEL_REASON)
        value.reason = f"{said} {answer.explanation}".strip()
        marked.append(key)
    return marked


def not_on_label(key: str, value: FieldValue, run, evidence: Mapping[str, Evidence],
        allowed: frozenset[str]) -> bool:
    """Whether a field clears as "not on the label" (mark_not_on_label),
    checked on the stored value: the key is on the profile's list
    (`allowed`); the value is not present, with no literal, parsed,
    normalized or authority value and no reader's text; it cites as support
    a not-on-the-label check row whose readings are the run's current
    readings (not_on_label_excerpt; for a precise location, any of its three,
    and for a county or a city, either of its two);
    and, for a precise location, the run is one the old first pass's
    research marked (units_path false), which marked a precise location only
    while a city or a county was supported, and one still is: mark_not_on_label
    never marks a precise location. An older not-present value, with no such
    row, never clears."""
    if key not in allowed or value.state != ValueState.NOT_PRESENT:
        return False
    if any((value.literal, value.parsed, value.normalized, value.authority_id, value.authority_identity,
            value.verbatim_by_observation)):
        return False
    if key == "precise_location" and (units_path(run) or not _place_settled_below_province(run)):
        return False
    readings = run_readings(run)
    variants = ({}, {"markers": True}, {"place": True}) if key == "precise_location" else (
        ({}, {"above": True}) if key in BELOW_A_PLACE else ({},))
    expected = {not_on_label_excerpt(key, readings, **variant) for variant in variants}
    for evidence_id in value.evidence_ids:
        row = evidence.get(evidence_id)
        if (row is not None and value.evidence_relations.get(evidence_id) == "supports" and row.kind == "derived"
                and row.source == SOURCE and row.locator == NOT_ON_LABEL_CHECK and row.excerpt in expected):
            return True
    return False


# ---- each field's trace ---------------------------------------------------

# agreement's reasons for refusing a resolved answer, by constant name.
REFUSALS = ("DIFFER", "LABELS_DIFFER", "PERSON_DECIDED", "NOT_CANDIDATE", "PART_OF_NAME", "DOUBTFUL_GENUS",
    "HOST_NAME", "NO_PLACE", "EXPANSIONS_DIFFER", "NO_PARENTS", "NO_COUNTRY", "NOT_IN_COUNTRY", "NOT_IN_PROVINCE", "NEAR_UNFIT",
    "PART_OF_RANGE", "UNIT_DIFFERS", "NO_UNIT", "A_DISTANCE", "HOLDS_AN_ELEVATION",
    "HOLDS_A_DATE", "HOLDS_A_RANGE", "FIRST_LEVEL_TOO", "NO_PROVINCE", "IS_THE_PROVINCE", "ONE_READER",
    "TEXTS_CONTESTED", "TIED", "ROLE_ONLY", "HOST_HEADING", "LOCALITY_HEADING")
# A lookup's status as a field's trace names it. Logfire's default scrubber
# replaces any attribute whose value holds "auth" or "credential", so the two
# refusals (HTTP 401 and 403) are renamed.
TRACE_STATUS = {LookupStatus.AUTHENTICATION: "login_refused", LookupStatus.AUTHORIZATION: "access_refused"}


def refusal_code(reason: str) -> str:
    """A refusal's reason (one of agreement's fixed texts) as its code, the
    constant's name in lower case ("no_place"); "other" for any other text."""
    from . import agreement

    return next((name.lower() for name in REFUSALS if getattr(agreement, name) == reason), "other")


def trace_fields(run, tasks: Sequence[FieldTask], outcomes: Sequence[FieldOutcome], calls: Sequence[SourceCall],
        decisions: Mapping[str, Mapping[str, str]]) -> None:
    """One FIELD_SPAN span per field of this attempt, inside the step's SPAN:
    what the step decided after the field's expert, beside the expert's own
    agent run, so a person can build evals from the traces. Codes only: the
    field key; the expert's outcome, its failure, whether the answer is the
    resolver's fallback and whether the field was finalized without a model
    call; the value's state and layer and the run's reason codes for it; the
    check that refused a resolved answer (or "place_above_text_only", that a
    county's or a city's every text is a settled place's above it, when no
    check refused its answer first: _only_a_place_above) and
    the rule that decided the field (``decisions``: apply_outcomes); each
    lookup as source and status, the sources that answered and those that
    could not be reached. The literal, the value, the authority and the
    reason, which may quote the labels, are added only when the process
    captures approved content (provider_privacy.approved_content_configured)."""
    from specimen_digitization.application.domain import OPERATIONAL
    from specimen_digitization.provider_privacy import approved_content_configured

    content = approved_content_configured()
    by_key = {outcome.key: outcome for outcome in outcomes}
    made: dict[str, list[SourceCall]] = {}
    for call in calls:
        made.setdefault(call.field_key, []).append(call)
    for task in tasks:
        outcome = by_key.get(task.key)
        if outcome is None:
            continue
        value = run.fields.get(task.key) or FieldValue()
        decision = decisions.get(task.key, {})
        lookups = made.get(task.key, [])
        attributes = {
            "field_key": task.key,
            "expert_outcome": outcome.answer.outcome if outcome.answer is not None else "none",
            "failure": outcome.failure or "none",
            "fallback": outcome.fallback,
            "finalized_without_model": outcome.finalized_without_model,
            "model_calls": outcome.model_calls,
            "state": str(value.state),
            "layer": value.layer or "none",
            "reason_codes": [reason for reason in run.reasons if reason.endswith(":" + task.key)
                or (task.key == "taxon" and reason == "taxonomy_unresolved")],
            "refusal": decision.get("refusal", "none"),
            "rule": decision.get("rule", "none"),
            "lookups": [f"{call.source_id}:{TRACE_STATUS.get(call.answer.status, call.answer.status.value)}"
                for call in lookups],
            "sources_answered": sorted({call.source_id for call in lookups if call.answer.status not in OPERATIONAL}),
            "sources_unreachable": list(outcome.unreachable),
        }
        if content:
            # "source_record" is the value's authority id, under a name the
            # scrubber keeps (TRACE_STATUS).
            attributes.update(literal=value.literal or "", value=value.normalized or value.parsed or "",
                source_record=value.authority_id or "", reason=value.reason or "")
        with logfire.span(FIELD_SPAN, **attributes):
            pass


# ---- the scientific rules -------------------------------------------------

def _text(value: FieldValue | None) -> str:
    """A field's value as the range and order rules read it; "" when it has none."""
    return "" if value is None else (value.normalized or value.parsed or value.literal or "")


def _date_bounds(value: FieldValue) -> tuple[date, date]:
    """research_harness/canonical_materialization.py 90-102, unchanged."""
    text = value.normalized or value.parsed or value.literal or ""
    if not re.fullmatch(r"\d{4}(?:-\d{2}(?:-\d{2})?)?", text):
        raise ValueError("date_precision_unproved")
    parts = [int(part) for part in text.split("-")]
    precision = ("year", "month", "day")[len(parts) - 1]
    if value.precision is not None and value.precision != precision:
        raise ValueError("date_precision_mismatch")
    year, month = parts[0], parts[1] if len(parts) > 1 else 1
    lower = date(year, month, parts[2] if len(parts) > 2 else 1)
    upper = (date(year, 12, 31) if len(parts) == 1 else
             date(year, month, calendar.monthrange(year, month)[1]) if len(parts) == 2 else lower)
    return lower, upper


def _raw_grounded(value: FieldValue, run) -> bool:
    """research_harness/canonical_materialization.py 105-114, unchanged."""
    readings = {reading.id: reading for reading in run.observations}
    verbatim = value.verbatim_by_observation
    if not verbatim or not value.settled_observation_ids or not set(value.settled_observation_ids) <= set(verbatim):
        return False
    return all(identifier in readings and text and text in readings[identifier].literal_text
        and readings[identifier].raw_ref and readings[identifier].raw_sha256
        and (value.source_region_id is None or readings[identifier].region_id == value.source_region_id)
        and value.input_source_by_observation.get(identifier, value.input_source) == "raw_reading"
        for identifier, text in verbatim.items())


def taxon_decided(taxon: FieldValue, tool_calls, evidence: Mapping[str, Evidence],
        lookups: Sequence[Lookup] = (), *, profile=None) -> bool:
    """Whether the taxon is GBIF's decision for its literal, as the expert's check
    requires (experts._Expert._validate_taxon): a successful GBIF call it cites
    whose query is the name the literal writes (checks.taxon_query_grounded),
    and whose evidence names, as its locator, the candidate the value and
    authority_id are ("name | authority_id | ..." in sources.excerpt).

    Or a reviewer chose it (taxon_chosen)."""
    from .checks import taxon_query_grounded

    tools = (contracts.field_tools(profile, "taxon") if profile is not None and "taxon" in field_keys(profile)
        else ()) if profile is not None and profile.declares_fields else FIELD_TOOLS["taxon"]
    settled = taxon.normalized or taxon.literal
    if not taxon.authority_id or not taxon.literal or not settled:
        return False
    if taxon_chosen(taxon, settled, evidence, lookups):
        return True
    for call in tool_calls:
        item = evidence.get(call.evidence_id)
        if (item is None or "taxon" not in call.field_keys or call.evidence_id not in taxon.evidence_ids
                or call.outcome.value != "success" or call.source not in tools):
            continue
        if (taxon_query_grounded(str(call.arguments.get("query", "")), taxon.literal)
                and item.locator == taxon.authority_id
                and f"{settled} | {taxon.authority_id} | " in item.excerpt):
            return True
    return False


def taxon_chosen(taxon: FieldValue, settled: str, evidence: Mapping[str, Evidence],
        lookups: Sequence[Lookup]) -> bool:
    """Whether a reviewer chose the taxon from GBIF's candidates, as
    policy.evaluate accepts an ambiguous lookup with a selection: the taxon
    cites the authority_selection row that api.apply_decision's
    taxonomy_resolution records (its source a stored success or ambiguous
    lookup, the lookups the decision chooses from; its locator "candidate:"
    and the authority_id), and that lookup returned the candidate, whose key
    is the authority_id and whose scientificName is the value, as the decision
    copies them. Nothing else is a person's choice of taxon."""
    found = {lookup.id: lookup for lookup in lookups
        if lookup.status in (LookupStatus.SUCCESS, LookupStatus.AMBIGUOUS)}
    for evidence_id in taxon.evidence_ids:
        item = evidence.get(evidence_id)
        if (item is None or item.kind != "authority_selection" or item.source not in found
                or item.locator != "candidate:" + taxon.authority_id):
            continue
        for candidate in found[item.source].candidates:
            usage = candidate.get("usage", candidate) if isinstance(candidate, Mapping) else None
            if (isinstance(usage, Mapping) and str(usage.get("key", "")) == taxon.authority_id
                    and usage.get("scientificName") == settled):
                return True
    return False


def taxon_unmatched(taxon: FieldValue, evidence: Mapping[str, Evidence], lookups: Sequence[Lookup] = (), *,
        run) -> bool:
    """Whether the taxon is owner decision B's unmatched name
    (_unmatched_taxon), checked on the stored value: supported, its literal a
    name with no genus (checks.names_no_genus) that the label, the `run`'s
    readings (run_readings), writes with no genus beside it
    (checks.label_names_no_genus), with no part of a label that writes it
    unreadable (_code_label_unreadable) and no sign of a doubtful or
    unreadable name anywhere on the specimen (_doubt_on_the_labels), as
    written (parsed is the literal or empty), with no normalized value or
    authority, in the settled layer,
    citing as support the check row for that literal and the GBIF no-name
    lookup of the run that the row names; and no GBIF lookup the run stores
    shows a genus (_lookup_found_a_genus: candidates, or a query that names
    a genus) or asked anything but the code itself
    (_lookup_asked_another_name; the step's own no-name lookup aside), so a
    value stored before those rules does not clear either. A taxon with a
    genus never is."""
    from .checks import label_names_no_genus, morphocode

    literal = taxon.literal
    code = morphocode(literal)
    readings = run_readings(run)
    if (taxon.state != ValueState.SUPPORTED or code is None
            or not label_names_no_genus(code, [r.text for r in readings]) or _code_label_unreadable(run, readings, code)
            or _doubt_on_the_labels(run, readings)
            or any(_lookup_found_a_genus(lookup) or _lookup_asked_another_name(lookup, literal) for lookup in lookups)
            or taxon.layer != "settled" or taxon.parsed not in (None, literal)
            or any((taxon.normalized, taxon.authority_id, taxon.authority_identity))):
        return False
    rows = [evidence[i] for i in taxon.evidence_ids if i in evidence and taxon.evidence_relations.get(i) == "supports"
        and evidence[i].kind == "derived" and evidence[i].source == SOURCE and evidence[i].locator == NO_GENUS_CHECK]
    return any(row.excerpt == no_genus_excerpt(literal, lookup.id)
        for row in rows for lookup in lookups if _no_name(lookup, literal))


def scientific_reasons(run, latest_work: Mapping[str, str], *, mandatory: Iterable[str],
        qualified: frozenset[str], today: date, allowed: frozenset[str] = frozenset()) -> list[str]:
    """canonical_materialization_v2._scientific_reasons (182-295), ported.

    The same G1/G6/G42/G43 rules on the same run fields, evaluated on the
    fields whose work is terminal; no blanket human approval (G1: 195-197 retire
    policy.py 31-34 and 138-139). Where field research differs, it says so:
    - 194: a field waiting on a person is not given research_human_question:
      the app has no text for it, and mandatory_unresolved:{field} (233-235)
      already names the field.
    - 222-236: the published profile's optional fields (identified_by_irn) are
      checked only when they hold a value, as policy.py checks only mandatory
      fields; the research profile made all twenty mandatory.
    - 227-231: a field with no approved authority keeps the nonblocking
      exception (contracts.NO_APPROVED_AUTHORITY, the profile's configured
      treatment; evidence.emu_irn_exception).
    - 254-260: the taxon's settling call is the stored GBIF lookup's producing
      ToolCallRecord, which field research records for every source answer;
      its query is the name the literal writes and its decided candidate is
      the value (taxon_decided), as research_harness/evidence.py 665-722 holds
      the native deciding query; or a reviewer chose the value from a stored
      lookup's candidates, as policy.py accepts (taxon_chosen).
    - ``qualified`` (the native lineage proof) is the derived values: their
      lineage is their derivation, and they have no literal by definition (G37).
    - 232-236: a field on the profile's "not on the label" list (``allowed``,
      not_on_label_keys) that research marked so (not_on_label) is not
      mandatory_unresolved (owner decision A, 2026-10-09).
    - 254-260: a taxon that names no genus, cleared as written and unmatched
      (taxon_unmatched), is not taxonomy_unresolved (owner decision B).
    - 203-217: a label whose first pass the workflow gave up on
      (first_pass.given_up_regions) is unresolved_transcription however its
      fields settle, and whether or not its readers agree, until a person
      transcribes it: no first pass compared its readings.
    - 282-291, on the units path: a determination date is before the
      collecting date only on the parts both dates have (the rule date_order,
      ontology_checks.determined_before), so "1946" and "1946-09-06" agree.
    - On the units path, a field that waits for a held source
      (ontology_checks.waiting_fields) adds no reason of its own: its source's
      reason routes the record.
    - Not in canonical_materialization_v2: the code of each marked finding
      (marked_reasons), until a person approves the record, as the labels'
      review_required reasons above.
    - 203-217, a strict duplicate only (plan WP S1, C3): a label whose every drawn
      field already has a review reason of its own (_reason_fields: held or
      marked) is not also unresolved_transcription, since a person is sent to
      each of those fields anyway; any drawn field without one keeps the
      label's reason, as does every label no field is drawn from.
    - Every reason is returned, an optional field's doubt among them: which of them
      hold the record is split_reasons' decision (plan WP K1).
    """
    reasons: list[str] = []
    # 198-199
    if not run.coverage_confirmed or not run.regions:
        reasons.append("label_coverage_unconfirmed")
        # A declared profile's photo in which the label finder separated no label, read
        # whole (label_coverage.whole_frame_region): one more code, so a count can tell
        # this hold from any other unconfirmed coverage. Never on an insect run.
        from specimen_digitization.application.label_coverage import WHOLE_FRAME_REASON, whole_frame_read

        if whole_frame_read(run):
            reasons.append(WHOLE_FRAME_REASON)
    # 200-202
    for label in run.label_language_handling.get("labels", []):
        if label.get("review_required") and not run.human_approved:
            reasons.extend(f"{reason}:{label['region_id']}" for reason in label["reasons"])
    # The labels with fields drawn from them whose readings hold them, each with where its
    # reason goes and those fields: decided once every field's reasons are in (below).
    drawn_labels: list[tuple[int, str, frozenset[str]]] = []
    # 203-217
    given_up = given_up_regions(run)
    for region in run.regions:
        readings = [item for item in run.observations if item.region_id == region.id]
        if len({item.route_id for item in readings}) < 2 or len({item.model_id for item in readings}) < 2:
            reasons.append(f"independent_observations_missing:{region.id}")
        if any(not item.raw_ref or not item.raw_sha256 for item in readings):
            reasons.append(f"raw_provenance_missing:{region.id}")
        transcripts = [item for item in run.transcripts if item.region_id == region.id]
        # A label whose first pass was given up on (workflow, first_pass.give_up)
        # was never compared: it goes to a person however its fields settle, an
        # agreed label too, unless a person has transcribed it since.
        if region.id in given_up and not (transcripts and all(
                getattr(item, "actor", None) and item.resolved and item.text for item in transcripts)):
            reasons.append(f"unresolved_transcription:{region.id}")
        elif not transcripts or any(not item.resolved or not item.text for item in transcripts):
            ids = {reading.id for reading in readings}
            drawn = [key for key, value in run.fields.items() if key != IRN and (
                value.source_region_id == region.id or any(identifier in ids for identifier in value.verbatim_by_observation)
                or any(item.id in value.evidence_ids and item.region_id == region.id for item in run.evidence))]
            if not drawn:
                reasons.append(f"unresolved_transcription:{region.id}")
            elif any(run.fields[key].state != ValueState.SUPPORTED
                    or not _raw_grounded(run.fields[key], run) and key not in qualified
                    for key in drawn if latest_work.get(key) in TERMINAL):
                drawn_labels.append((len(reasons), region.id, frozenset(drawn)))
    evidence = {item.id: item for item in run.evidence}
    # 219-220: an identity collision is an integrity failure, never a review reason.
    if len(evidence) != len(run.evidence):
        raise EvidenceIntegrityError("evidence_integrity_failure")
    mandatory = frozenset(mandatory)
    # A field that waits for a held source adds no reason of its own: its source's reason
    # routes the record (WP 2.3b, ontology_checks.waiting_fields). Only research on the units
    # path makes a field wait (ontology_checks.wait_for_sources).
    from .ontology_checks import waiting_fields

    waits = waiting_fields(run)
    for key in sorted(latest_work):
        if latest_work[key] not in TERMINAL or key in waits:
            continue
        value = run.fields.get(key) or FieldValue()
        # 227-231
        if (key in NO_APPROVED_AUTHORITY and value.state != ValueState.SUPPORTED
                and not any((value.parsed, value.normalized, value.authority_id, value.authority_identity))):
            continue
        if key not in mandatory and value.state != ValueState.SUPPORTED:
            continue
        # Owner decision A: a listed field no reading states, with its check row.
        if not_on_label(key, value, run, evidence, allowed):
            continue
        # 232-236
        settled = value.normalized or value.parsed or value.literal
        if (value.state != ValueState.SUPPORTED or not settled
                or settled.strip().casefold() in PLACEHOLDERS
                or (value.literal is None and key not in qualified and not _raw_grounded(value, run))):
            reasons.append(f"mandatory_unresolved:{key}")
            if why := catalogue_hold(run, key):
                reasons.append(why)
            continue
        # 237-239
        if not value.evidence_ids or any(item not in evidence for item in value.evidence_ids):
            reasons.append(f"evidence_missing:{key}")
            continue
        citations = [evidence[item] for item in value.evidence_ids]
        # 241-242
        if value.literal is not None and not any(value.literal in item.excerpt for item in citations):
            reasons.append(f"evidence_does_not_support_value:{key}")
        # 243-244
        if value.verbatim_by_observation and key not in qualified and not _raw_grounded(value, run):
            reasons.append(f"raw_reading_grounding_unproved:{key}")
        # 245-251
        for layer in ("parsed", "normalized", "authority_id"):
            text = getattr(value, layer)
            if key not in qualified and text and text != value.literal and not any(
                item.kind in {"authority", "authority_selection", "derived", "lookup"}
                and text in item.excerpt for item in citations
            ):
                reasons.append(f"unsupported_{layer}:{key}")
        # 252-253
        if key == IRN and (not value.authority_identity or value.authority_identity.get("module") != "eparties"):
            reasons.append("identified_by_irn_identity_unproved")
    # 254-260
    profile = declared_profile_of(run)
    taxon = run.fields.get("taxon") or FieldValue()
    if latest_work.get("taxon") in TERMINAL and not (taxon_decided(taxon, run.tool_calls, evidence, run.lookups,
            profile=profile)
            or taxon_unmatched(taxon, evidence, run.lookups, run=run)):
        reasons.append("taxonomy_unresolved")
    # 261-271
    # An empty elevation is mandatory_unresolved above; only a value that is
    # no number is invalid, and the range needs both ends.
    for unit in ("m", "ft"):
        if any(latest_work.get(f"elevation_{end}_{unit}") not in TERMINAL for end in ("from", "to")):
            continue
        texts = [_text(run.fields.get(f"elevation_{end}_{unit}")) for end in ("from", "to")]
        try:
            values = [Decimal(text) for text in texts if text]
        except InvalidOperation:
            reasons.append(f"elevation_invalid:{unit}")
            continue
        if any(not v.is_finite() for v in values) or (len(values) == 2 and values[0] > values[1]):
            reasons.append(f"elevation_range:{unit}")
    # 272-281
    for end in ("from", "to"):
        if any(latest_work.get(f"elevation_{end}_{unit}") not in TERMINAL for unit in ("m", "ft")):
            continue
        try:
            metric, imperial = (run.fields[f"elevation_{end}_{unit}"] for unit in ("m", "ft"))
            metres, feet = (Decimal(v.normalized or v.parsed or v.literal or "") for v in (metric, imperial))
            if metres.is_finite() and feet.is_finite() and abs(metres * Decimal("3.28084") - feet) > Decimal("1"):
                reasons.append(f"elevation_units_conflict:{end}")
        except InvalidOperation:
            pass  # The mandatory/range checks above retain missing data.
    # 282-291
    # An empty date is mandatory_unresolved above: precision is reviewed only
    # for a date that has a value, and the order only between dates that do.
    dates = ("date_visited_from", "date_visited_to", "date_identified")
    if profile is not None:
        dates = tuple(key for key in dates if key in run.fields)
    if all(latest_work.get(key) in TERMINAL for key in dates):
        bounds = {}
        try:
            for key in dates:
                value = run.fields.get(key)
                if _text(value):
                    bounds[key] = _date_bounds(value)
        except (ValueError, OverflowError, OSError):
            reasons.append("date_precision_requires_review")
        else:
            start = bounds.get("date_visited_from", (None,))[0]
            end = bounds.get("date_visited_to", (None, None))[1]
            identified = bounds.get("date_identified", (None,))[0]
            if units_path(run):
                # The rule date_order (ontology_checks.determined_before): the determination is
                # compared with the collecting date on the parts both have, so "1946" and
                # "1946-09-06" agree. A run of the old path, refinalized with no research,
                # keeps that path's whole-date comparison.
                from .ontology_checks import date_parts, determined_before

                parts = [date_parts(run.fields.get(key)) for key in ("date_visited_from", "date_identified")]
                early = bool(identified and start and parts[0] and parts[1] and determined_before(*parts))
            else:
                early = bool(identified and start and identified < start)
            if (start and end and start > end) or early or (identified and identified > today):
                reasons.append("date_order")
    # 292-294
    if profile is not None:
        key = contracts.catalogue_field(profile)
        identifier = run.fields.get(key) or FieldValue()
        if latest_work.get(key) in TERMINAL and (
                profile.catalogue_number.read(identifier.literal or "") is None
                or _text(identifier) != profile.catalogue_number.read(identifier.literal or "")):
            reasons.append(f"identifier_format:{key}")
    else:
        identifier = run.fields.get("fmnh_ins_number") or FieldValue()
        if latest_work.get("fmnh_ins_number") in TERMINAL and not CATALOG.fullmatch(
                identifier.normalized or identifier.parsed or identifier.literal or ""):
            reasons.append("identifier_format")
    if not getattr(run, "human_approved", False):
        reasons += marked_reasons(run)
    # A label's reason that only repeats its drawn fields' own reasons (plan WP S1, C3, the
    # strict duplicate): when every field drawn from it is held or marked by a reason of its own,
    # a person goes to each of them anyway; otherwise the label's reason stays, in its place.
    held = {key for reason in reasons for key in _reason_fields(reason, run.fields, profile=declared_profile_of(run))}
    for at, region_id, keys in reversed(drawn_labels):
        if not keys <= held:
            reasons.insert(at, f"unresolved_transcription:{region_id}")
    return list(dict.fromkeys(reasons))


# The record-level reasons that name a field, or fields, of their own (_reason_fields).
RECORD_REASON_FIELDS = {
    "taxonomy_unresolved": ("taxon",),
    "identifier_format": ("fmnh_ins_number",),
    "date_order": ("date_visited_from", "date_visited_to", "date_identified"),
    "date_precision_requires_review": ("date_visited_from", "date_visited_to", "date_identified"),
}


def _reason_fields(reason: str, fields: Mapping[str, FieldValue], *, profile=None) -> tuple[str, ...]:
    """The fields a review reason holds: `<code>:<field>` and `marked:<field>:<label>:<why>`
    name theirs; the taxon's, the catalogue number's and the dates' record-level reasons
    (RECORD_REASON_FIELDS) and an elevation's (`elevation_<code>:<unit or end>`) name theirs
    too. Any other reason names none."""
    if profile is not None and profile.declares_fields:
        if reason == "identifier_format":
            return (contracts.catalogue_field(profile),)
        if reason in RECORD_REASON_FIELDS:
            return tuple(key for key in RECORD_REASON_FIELDS[reason] if key in fields)
    if reason in RECORD_REASON_FIELDS:
        return RECORD_REASON_FIELDS[reason]
    code, _, rest = reason.partition(":")
    if code.startswith("elevation_"):
        return tuple(key for key in fields if key.startswith("elevation_") and rest in key.split("_"))
    key = rest.split(":", 1)[0]
    return (key,) if key in fields else ()


# Which reasons hold the record (plan WP K1, the owner's ruling of 2026-11-18: "As long as the
# mandatory ones are filled it should be cleared"; the classification is the coordinator's rulings
# of that date). Only these hold: the catalogue number not settled, marked, failing its format,
# without evidence, or drawn from a label whose reading is in doubt and the slide's QR code does not
# confirm it (a declared profile's labels have no code: read_alike); label coverage; the record's evidence lineage and the profile's policy gates (the
# ordinary path); research given up for the run as a whole (field_research_given_up, derived); and a person's pending
# decision, approval or reassessment; and, failing closed, any code no rule below names. Every other
# reason is an optional field's doubt, kept in run.open_reasons.
FIELD_DOUBTS = frozenset({
    "mandatory_unresolved", "unsupported_parsed", "unsupported_normalized", "unsupported_authority_id",
    "identified_by_irn_identity_unproved", "taxonomy_unresolved", "elevation_invalid", "elevation_range",
    "elevation_units_conflict", "date_precision_requires_review", "date_order", "marked",
    "taxonomy_lookup_missing", "evidence_missing", "evidence_does_not_support_value",
    "raw_reading_grounding_unproved", "pixel_lineage_missing", "research_incomplete",
})
# The field-doubt reasons with no field in their code that _reason_fields does not name: the
# determiner's EMu identity, and the ordinary path's taxon lookup (policy.evaluate).
DOUBT_FIELDS = {"identified_by_irn_identity_unproved": (IRN,), "taxonomy_lookup_missing": ("taxon",)}
# The label reasons (`<code>:<label>`) about the label's reading; a label's language rule
# (label_language_handling) is one too. They name the fields drawn from the label (label_fields).
LABEL_DOUBTS = frozenset({"unresolved_transcription", "independent_observations_missing"})
# A label reason about a reading's stored provenance: the slide's QR code does not stand in for it.
LABEL_PROVENANCE = frozenset({"raw_provenance_missing"})


def label_fields(run, region_id: str) -> frozenset[str]:
    """The fields drawn from a label, as scientific_reasons draws them: a field whose source is
    the label, that a reading of the label wrote, or that cites a row of the label (the
    determiner's IRN aside, which no label writes)."""
    ids = {item.id for item in run.observations if item.region_id == region_id}
    rows = {item.id for item in run.evidence if item.region_id == region_id}
    return frozenset(key for key, value in run.fields.items() if key != IRN and (
        value.source_region_id == region_id or any(identifier in ids for identifier in value.verbatim_by_observation)
        or any(item in rows for item in value.evidence_ids)))


def language_codes(run) -> frozenset[str]:
    """The codes a label's language rule gives (label_language_handling: `<reason>:<label>`)."""
    return frozenset(reason for label in (getattr(run, "label_language_handling", None) or {}).get("labels", [])
        for reason in label.get("reasons", ()))


def code_confirmed(run) -> frozenset[str]:
    """The catalogue number, when the slide's QR code confirms it, recomputed on the run as it is now
    (never from a stored relation alone): the run's one stored code row is of this run's image and
    one of its labels; the field is supported, settled or as written, with a literal that writes the
    code's number whole and a value whose number is the code's (catalogue_code.written_whole and
    number, #452's own comparison); and no mark is on the field. A number the code itself gave
    (catalogue_code, rules 1 and 2) is such a value: its literal is the code's digits. Else nothing."""
    from specimen_digitization.application.barcode import FIELD, stored_code
    from .catalogue_code import SETTLED, number, written_whole

    if declared_profile_of(run) is not None:
        return frozenset()
    code = stored_code(run)
    value = run.fields.get(FIELD)
    regions = {region.id: region for region in run.regions}
    if (code is None or value is None or value.state != ValueState.SUPPORTED or value.layer not in SETTLED
            or code.row.region_id not in regions or code.row.asset_id != regions[code.row.region_id].asset_id
            or not written_whole(value.literal or "", code.payload)
            or number(value.normalized or value.parsed or value.literal) != code.payload
            or any(code_.startswith(f"marked:{FIELD}:") for code_ in marked_reasons(run))):
        return frozenset()
    return frozenset({FIELD})


def read_alike(run, region_id: str, reasons: Sequence[str]) -> frozenset[str]:
    """A declared profile's fields that a label's unresolved transcription does not reach,
    recomputed on the run as it is now. These labels carry no QR code and most specimens have one
    label, so a difference between readers anywhere on it held the record whatever its catalogue
    number and name showed (paid sample of 2026-12-03: the only hold on three records whose number
    was settled and unmarked). The owner's words of 2026-11-18: "As long as the mandatory ones
    are filled it should be cleared", and of reader differences, "we shouldnt be paralysed by it,
    our harness helps in clarifying anyway so the goal is to self resolve".

    The doubt does not reach a field drawn from the label when all of this holds: the label's
    first pass was not given up on, and two routes and two models read it; the field is
    supported, settled or as written, and grounded in a raw reading; the label's settlement of
    the field is cleared (cleared_code: the image or an approved source backs the text, never
    the readers' agreement alone) and cites a literal row of the label that the value cites as
    supporting it; no reason of this finalize names the field (a mark, an unsettled or
    unsupported value, the number's format); and the label's readers wrote the value:
    - every reading of the label has such a supporting row, and the first pass's units show
      every reader writing the value's text, the same text at each unit it covers
      (agreement.written_alike: a row alone does not, its quote holds "Oil Shale" where the
      reader wrote "Oil Shales"), so the readers differ elsewhere; or,
    - for a field other than the catalogue number, most of the label's readings, and at least
      two, have such a supporting row, and at each of them the first pass names that reader's
      own text on the image over the whole value (agreement.image_names). So one reader of
      three who misspells a name ("Coradylus" beside two "Cordylus", paid sample 2b) does not
      hold the record once the image, the expert and the second opinion (no mark) settled
      it; one reader of two does, and so does any difference on the catalogue number, which
      names the specimen and has no code here to confirm it.
    Where one of them fails, the doubt reaches the field as before. Nothing on an insect run:
    its number has the QR code (code_confirmed)."""
    profile = declared_profile_of(run)
    readings = [item for item in run.observations if item.region_id == region_id]
    if (profile is None or region_id in given_up_regions(run) or len({item.route_id for item in readings}) < 2
            or len({item.model_id for item in readings}) < 2):
        return frozenset()
    from .agreement import image_names, written_alike

    named = {key for reason in reasons for key in _reason_fields(reason, run.fields, profile=profile)}
    rows = {item.id: item for item in run.evidence}
    # The label's readings as its first-pass units name them (a reading the units do not name
    # is no reader of theirs).
    units = [reading for reading in run_readings(run) if reading.region_id == region_id
        and reading.units is not None and reading.units.units
        and reading.observation_id in reading.units.units[0].readers]
    named_in_units = {reading.observation_id: reading for reading in units}
    everyone = {item.id for item in readings}
    number = contracts.catalogue_field(profile)
    cleared = {finding.field_key: finding for finding in getattr(run, "findings", None) or ()
        if finding.rule_id == SETTLEMENT and finding.field_key
        and finding.reason_code == cleared_code(finding.field_key, region_id)}
    found = set()
    for key in label_fields(run, region_id) - named:
        value, finding = run.fields[key], cleared.get(key)
        if (finding is None or value.state != ValueState.SUPPORTED or value.layer not in ("settled", "verbatim")
                or not _raw_grounded(value, run)):
            continue
        own = {identifier for identifier in value.evidence_ids if (row := rows.get(identifier)) is not None
            and row.kind == "literal" and row.region_id == region_id
            and value.evidence_relations.get(identifier) == "supports"}
        wrote = {observation for identifier in own for observation in rows[identifier].observation_ids}
        if not own & set(finding.evidence_ids) or not everyone <= set(named_in_units):
            continue
        literal = value.literal or ""
        if everyone <= wrote:
            alike = written_alike(units, literal)
        else:
            alike = (key != number and wrote <= everyone and len(wrote) >= 2 and 2 * len(wrote) > len(everyone)
                and all(image_names(named_in_units[observation], literal) for observation in wrote))
        if alike:
            found.add(key)
    return frozenset(found)


# A field drawn from a label whose doubt is open, and a habitat for which _over_lines is true
# that is drawn from a label whose transcription is unresolved (label_attention):
# `label_unsettled:<field>`.
LABEL_UNSETTLED = "label_unsettled"


def _unread_labels(run) -> frozenset[str]:
    """The labels whose transcription is unresolved, by scientific_reasons' two tests of a label
    (203-217), whether or not that function then gives the label's code: a label whose first pass
    was given up on and no person has transcribed since, and a label with no transcript or with a
    transcript that is not resolved or has no text."""
    given_up = given_up_regions(run)
    found = set()
    for region in run.regions:
        transcripts = [item for item in run.transcripts if item.region_id == region.id]
        if region.id in given_up and not (transcripts and all(
                getattr(item, "actor", None) and item.resolved and item.text for item in transcripts)):
            found.add(region.id)
        elif not transcripts or any(not item.resolved or not item.text for item in transcripts):
            found.add(region.id)
    return frozenset(found)


def label_attention(run, open_reasons: Sequence[str]) -> list[str]:
    """`label_unsettled:<field>` for each field drawn from a label whose doubt is an open reason
    (a label's reading doubt, its language rule, its raw provenance), in field order: the label's
    doubt holds no record, and each field it reaches needs a person's attention all the same. Every
    consumer reads the field from the code itself (review_summary, the app's field rows), so the
    server and the app cannot map it differently. The label's own code stays beside them.

    And, whether or not the label's code is an open reason, for a habitat research settled on text
    read from the transcript over consecutive lines (_over_lines) that is drawn from a label whose
    transcription is unresolved (_unread_labels), on a run no person approved (lane H4, the
    coordinator's ruling R3' of 2026-11-21 on round 3 of #464's review). _over_lines is a test of
    the stored value: a Habitat a person confirmed or changed at the decision endpoint, or one
    carried into the run, gets no code from this rule; one research marks again (_settled)
    after a person's decision comes under it again (ruling R5 of the same day, round 6, which replaces R4').
    For a label that is not in scientific_reasons' given-up
    branch (its first pass was not given up on, or it has a transcript and every transcript of it
    is a person's, resolved and with text) and whose transcription is unresolved, scientific_reasons gives no label's code
    where a field is drawn from the label and every drawn field whose work is terminal is supported
    and is grounded in a raw reading or a derived value (its branches in full:
    docs/execution/autonomy/PLAN.md, "H4", "The label's code"), so such a
    habitat, the only field drawn from its label or drawn beside settled fields, got no flag where
    its readers differ, a value origin/main 3eb37c11 refused and flagged; only this field's code is added, no
    label's and no other field's. Rule A lifts it as it lifts any `label_unsettled:<field>`, and
    for the habitat only where every reading of its labels holds the value's text
    (second_opinion.agreed)."""
    language = language_codes(run)
    reached: set[str] = set()
    for reason in open_reasons:
        code, _, rest = reason.partition(":")
        if code in LABEL_DOUBTS or code in LABEL_PROVENANCE or code in language:
            reached |= label_fields(run, rest)
    if not getattr(run, "human_approved", False):
        human = human_keys(run)
        over = {key for key, value in run.fields.items() if _over_lines(run, key, value, human)} - reached
        if over:
            reached |= {key for region in _unread_labels(run) for key in over & label_fields(run, region)}
    return [f"{LABEL_UNSETTLED}:{key}" for key in run.fields if key in reached]


def split_reasons(run, reasons: Sequence[str], *, mandatory: Iterable[str]) -> tuple[list[str], list[str]]:
    """The reasons that hold the record, and the optional fields' doubts that do not (plan WP K1).

    A reason of a kind in FIELD_DOUBTS names its fields: `<code>:<field>` and `marked:<field>:...`
    theirs, the record-level ones theirs (_reason_fields), the determiner's identity and the
    ordinary path's taxon lookup theirs (DOUBT_FIELDS); it holds when one of them is mandatory and
    is an optional field's doubt otherwise; one that names no field holds (fail closed). A label's
    reason (LABEL_DOUBTS, a language rule's, LABEL_PROVENANCE) names the fields drawn from the
    label (label_fields): it holds when a mandatory field is drawn from it, less, for a doubt about
    the reading, a catalogue number the slide's QR code confirms (code_confirmed) and, for an
    unresolved transcription, a declared profile's fields that the label's readers wrote
    (all of them alike, or for a field other than the catalogue number most of them) and the
    image or a source backs (read_alike); a label no field
    is drawn from gives the record nothing, so its doubt holds nothing, and a label whose first pass
    was given up is a label like the others. Every other code holds. The fields are not touched: an
    open optional field keeps its state, value, marks, findings and reason."""
    mandatory = frozenset(mandatory)
    language = language_codes(run)
    holds, open_ = [], []
    for reason in reasons:
        code, _, rest = reason.partition(":")
        if code in LABEL_DOUBTS or code in LABEL_PROVENANCE or code in language:
            keys = label_fields(run, rest)
            if code not in LABEL_PROVENANCE:
                # The catalogue number the slide's QR code confirms or gives is not the readers'
                # doubt: the code, read from the image, decides it (catalogue_code, rules 1 to 3).
                keys -= code_confirmed(run)
            if code == "unresolved_transcription":
                # A declared profile's field the label's readers wrote and the image or a source
                # backs is not the readers' doubt either (read_alike).
                keys -= read_alike(run, rest, reasons)
        elif code not in FIELD_DOUBTS:
            holds.append(reason)
            continue
        elif code in DOUBT_FIELDS:
            keys = frozenset(DOUBT_FIELDS[code])
        else:
            keys = frozenset(_reason_fields(reason, run.fields, profile=declared_profile_of(run)))
            if not keys:
                holds.append(reason)
                continue
        (holds if keys & mandatory else open_).append(reason)
    return holds, open_


def work_states(run, profile: CollectionProfile, outcomes: Sequence[FieldOutcome]) -> dict[str, str]:
    """Each profile field's work state after this attempt.

    A field this attempt did not research (settled earlier, or a person's) and
    a derived value are resolved; an outage, a model failure or a timeout is
    operational, except on the step's last attempt (last_attempt), which no
    retry would follow, a source still unreachable and a field that ran out
    of time (REVIEW_ON_LAST_ATTEMPT); a model failure is operational on every
    attempt. A field with no approved authority is its nonblocking exception;
    anything else that did not settle waits on a person (a spent budget, and
    that last unreachable source or timeout too: failures are graceful).
    """
    by_key = {outcome.key: outcome for outcome in outcomes}
    final = last_attempt(run)
    states = {}
    for key in field_keys(profile):
        outcome, value = by_key.get(key), run.fields.get(key) or FieldValue()
        if outcome is None or (value.state == ValueState.SUPPORTED and value.layer == "derived"):
            states[key] = RESOLVED
        elif outcome.failure in RETRYABLE and not (final and outcome.failure in REVIEW_ON_LAST_ATTEMPT):
            states[key] = FAILED
        elif key in NO_APPROVED_AUTHORITY:
            states[key] = NONBLOCKING
        elif value.state == ValueState.SUPPORTED and value.layer in RESEARCHED:
            states[key] = RESOLVED
        else:
            states[key] = WAITING_HUMAN
    return states


def finalize_fields(run, profile: CollectionProfile | None, outcomes: Sequence[FieldOutcome], *,
        specimen=None, blobs=None, today: date | None = None) -> str | None:
    """Set the run's reasons, disposition and stage; the blocker when it is blocked.

    The retained evidence is verified first, as the workflow's finalize does
    (EvidenceIntegrityError propagates). All mandatory fields settled and the
    rules satisfied: cleared. Anything for a person: needs human review, with a
    reason per field. An optional field's doubt (split_reasons) goes to
    run.open_reasons and does not hold the record. Any outage or model failure: processing_blocked with the
    retryable blocker the workflow schedules a retry on, every settled field
    kept; on the step's last attempt a source still unreachable and a field
    that ran out of time are for a person instead (work_states), and only a
    model failure blocks.
    """
    from specimen_digitization.application.standing_holds import adopt_legacy, derived_holds

    profile = profile_of(run) if profile is None else profile
    adopt_legacy(run)
    if specimen is not None and blobs is not None:
        verify_evidence(specimen, blobs)
    # The QR code rule's note of the readers' number it replaced goes once the catalogue number is
    # no longer the number the code gave (a person decided the field since).
    from .catalogue_code import forget_stale

    forget_stale(run)
    from ..application.lane import settle_approval

    # An approval stands only on the values it was given for (lane.settle_approval).
    settle_approval(run)
    today = datetime.now(timezone.utc).date() if today is None else today
    work = work_states(run, profile, outcomes)
    qualified = frozenset(key for key, value in run.fields.items()
        if value.state == ValueState.SUPPORTED and value.layer == "derived")
    # Every field a label writes is checked, mandatory or optional (the determiner's IRN, which no
    # label writes, only when it holds a value); which of the reasons hold the record is
    # split_reasons' decision, below (plan WP K1).
    checked = tuple(key for key in field_keys(profile) if key in profile.mandatory_fields or key != IRN)
    human = scientific_reasons(run, work, mandatory=checked, qualified=qualified, today=today,
        allowed=not_on_label_keys(profile))
    # canonical_materialization_v2 447-450: a person's carried decision is
    # reviewed again, until a person approves the record (on the native path the
    # approval's ordinary finalize no longer names it).
    if not run.human_approved:
        human += [f"preserved_human_decision:{key}" for key in sorted(human_keys(run) & set(work))]
    # The second opinion's marks from its stored result and the current values; an open intent ends first.
    # They join the other reasons before the split, so a mark on an optional field is that field's doubt.
    from .second_opinion import at_finalize as second_opinion_reasons

    human += second_opinion_reasons(run)
    # An optional field's doubt does not hold the record (plan WP K1): it is kept beside the
    # reasons, and the field keeps its state, value and marks.
    earlier = (*run.reasons, *run.open_reasons)
    human, run.open_reasons = split_reasons(run, list(dict.fromkeys(human)), mandatory=profile.mandatory_fields)
    run.open_reasons = [*run.open_reasons, *label_attention(run, run.open_reasons)]
    by_key = {outcome.key: outcome for outcome in outcomes}
    # An optional field research could not finish is that field's doubt (plan WP K1).
    run.open_reasons = [*run.open_reasons, *incomplete_reasons(run, profile, work, by_key, earlier)]
    # An agreed value and an agreed blank carry no flag (plan WP F2): derived from the second opinion's
    # stored result and the fields as they are, on the optional fields' doubts only.
    from .second_opinion import unflagged

    run.open_reasons = unflagged(run, run.open_reasons, mandatory=profile.mandatory_fields, held=human)
    # The holds derived from the run's own state, never from an earlier reasons list: what a person
    # must still review, research given up for the run (application/standing_holds.py).
    human = [*human, *derived_holds(run)]
    # A blank field for which the second opinion gives a value is flagged (lane H3): derived from its
    # stored result and the fields as they are, an optional field's doubt only, once per field.
    from .second_opinion import filled

    run.open_reasons = [*run.open_reasons, *filled(run, (*human, *run.open_reasons), mandatory=profile.mandatory_fields)]
    failures = [by_key[key].failure for key in work if work[key] == FAILED]
    if failures:
        operational = [f"{RETRYABLE[by_key[key].failure][0]}:{key}" for key in work if work[key] == FAILED]
        blocker = next(code for failure, (code, _) in RETRYABLE.items() if failure in failures)
        run.stage, run.disposition, run.blocker = "processing_blocked", None, blocker
        run.reasons = list(dict.fromkeys((*operational, *human)))
        return blocker
    run.blocker = None
    run.reasons = list(dict.fromkeys(human))
    run.disposition = Disposition.REVIEW if run.reasons else Disposition.CLEARED
    run.stage = "finalized"
    return None


# An optional field research could not finish (incomplete_reasons): an optional field's doubt.
INCOMPLETE = "research_incomplete"


def incomplete_reasons(run, profile: CollectionProfile, work: Mapping[str, str],
        by_key: Mapping[str, FieldOutcome], earlier: Sequence[str] = ()) -> list[str]:
    """`research_incomplete:<field>` for each optional field research could not finish, in the
    profile's order: this attempt left it for a person after a failure (a limit, a spent budget,
    a request too large, or a source still unreachable or a deadline on the step's last attempt,
    FIELD_REASONS) or on its expert's fallback (FieldOutcome.fallback); and a field an earlier
    finalize named so, which this attempt did not research again, while it is still not supported
    and no person has decided it (`earlier`: the reasons before this finalize). An optional field's doubt (split_reasons): it is kept in
    run.open_reasons so the app can say why the field is open, and holds nothing. A mandatory
    field research could not finish holds the record by its mandatory_unresolved reason."""
    if run.human_approved:
        return []
    mandatory = frozenset(profile.mandatory_fields)
    now = {key for key, outcome in by_key.items()
        if work.get(key) == WAITING_HUMAN and (outcome.failure is not None or outcome.fallback)}
    before = {reason.partition(":")[2] for reason in earlier if reason.startswith(INCOMPLETE + ":")}
    persons = human_keys(run)
    kept = {key for key in before - set(by_key) if key not in persons
        and (run.fields.get(key) or FieldValue()).state != ValueState.SUPPORTED}
    return [f"{INCOMPLETE}:{key}" for key in field_keys(profile) if key in now | kept and key not in mandatory]


def refinalize(run, *, specimen=None, blobs=None, today: date | None = None) -> None:
    """The clearance rules again, on a run field research has completed.

    Nothing is researched or paid for and a reviewer's value stays exactly as
    the reviewer made it, and finalize_fields' rules decide the record on the
    fields as they are. One change on the units path: a field that waits for
    its source (ontology_checks.wait_for_sources) and whose source is no
    longer held is derived from it by its rule, or, where its rule cannot
    derive it, takes back the not-present value it had before it waited
    (ontology_checks.follow_sources). As on the native path, where every
    review decision ends in the ordinary finalize: a run with a blocker (the
    decision's integrity check) stays blocked with it, a person's decision
    waits for their approval until they give it (recorded where the decision
    entered, api.py apply_decision: standing_holds.person_acted), and an
    approval clears what the rules clear. A later pass keeps a pending approval.
    """
    from specimen_digitization.application.standing_holds import adopt_legacy

    adopt_legacy(run)
    if run.blocker:
        # policy.finalize: a blocked run is not decided.
        run.stage, run.disposition, run.reasons = "processing_blocked", None, [run.blocker]
        return
    # A field that waited for its source follows it once a person settles it (WP 2.3b). Only
    # research on the units path makes a field wait (ontology_checks.wait_for_sources).
    from .ontology_checks import follow_sources

    follow_sources(run, asset_id=run.regions[0].asset_id if run.regions else None, blobs=blobs)
    finalize_fields(run, None, (), specimen=specimen, blobs=blobs, today=today)


# ---- the workflow step ----------------------------------------------------

def record_cost(run, route_id: str, *, reserved: int, spent: int | None, outcome: str, model_calls: int = 0,
                tokens: dict | None = None) -> None:
    """The step's one paid-call entry, in lane_costs' shape (LANE.md T2c).

    ``spent`` is the meter's settled spend; None when the spend is unknown,
    and then the whole reservation stays held (cost_basis "reserved").
    ``tokens`` are the tokens of the requests that reported their usage
    (CostMeter.reported: ``reported_requests`` of the ``model_calls``), cached
    input included, so the cost meter can see what the provider was asked to bill.
    """
    prices = run.profile.execution.price_list
    if prices is None:
        return
    known = spent is not None
    usage = {"model_calls": model_calls}
    if tokens is not None:
        usage.update(reported_requests=tokens["requests"], input_tokens=tokens["input_tokens"],
                     cached_input_tokens=tokens["cached_input_tokens"], output_tokens=tokens["output_tokens"])
    run.paid_calls.append({
        "step": STEP,
        "attempt": run.attempts.get(STEP, 1),
        "kind": "model",
        "route_id": route_id,
        "reserved_micros": reserved,
        "usage": usage if known else None,
        "outcome": outcome,
        "cost_micros": spent if known else reserved,
        "cost_basis": "computed" if known else "reserved",
        "price_list": {"version": prices["version"], "as_of": prices["as_of"]},
        "at": now(),
    })
    if any(call["cost_basis"] == "reserved" for call in run.paid_calls):
        run.usage.actual_cost_micros = None
    elif known:
        run.usage.actual_cost_micros = (run.usage.actual_cost_micros or 0) + spent


def _route_price(profile: CollectionProfile, route_id: str | None):
    prices = profile.processing.price_list if profile.processing else None
    if route_id is None or prices is None or route_id not in prices.models:
        raise OperationalBlock("field_research_price_unavailable")
    return prices.models[route_id]


def cost_meter(cap_micros: int, price):
    from .budget import CostMeter

    return CostMeter(cap_micros, input_micros_per_million=price.input_micros_per_million,
        output_micros_per_million=price.output_micros_per_million,
        cached_input_micros_per_million=getattr(price, "cached_input_micros_per_million", None))


def one_request_micros(price, profile: CollectionProfile | None = None) -> int:
    """The worst case of one expert request at the route's price: the meter's
    input bound and its chat template, and the output cap of the profile's
    experts (experts.max_output_tokens; budget.MeteredModel reserves the same)."""
    from .budget import DEFAULT_MAX_INPUT_TOKENS, TEMPLATE_TOKENS
    from .experts import max_output_tokens

    return cost_meter(0, price).cost(DEFAULT_MAX_INPUT_TOKENS + TEMPLATE_TOKENS, max_output_tokens(profile))


# The step's work after research (closing the sources, applying the outcomes,
# the integrity check, the clearance rules), measured by
# test_field_research_e2e.test_the_work_after_research_fits_well_inside_the_margin
# on 2026-10-08: a slide-sized record (1,780 x 590 px image, 63 evidence rows,
# 42 source calls) with a 50 ms Cloud Storage round trip on every blob read and
# write took 4.3 s, 4.0 s of it the integrity check's 73 reads. Research stops
# max(60 s, three times that) before the step's deadline.
POST_RESEARCH_SECONDS = 4.3
MARGIN_SECONDS = max(60.0, 3 * POST_RESEARCH_SECONDS)


@dataclass
class FieldResearchStep:
    """The workflow's ``field_research`` step for one run, in memory.

    ``resolver_factory(run, profile, meter)`` returns the run's FieldResolver,
    ``tools_factory(run, profile, blobs)`` an async context manager that yields
    its SourceTools, and ``meter_factory(cap_micros, price)`` the meter every
    expert's model call reserves from (budget.CostMeter).
    """

    resolver_factory: Callable
    tools_factory: Callable
    meter_factory: Callable = cost_meter
    # Every field's expert at once (FIELD_RESEARCH.md, step 3).
    concurrency: int = len(FIELD_TOOLS)
    # Research stops this long before the step's own deadline: unfinished
    # fields become timeouts, settled ones are kept, and the step applies them
    # and the workflow saves them inside its effect timeout.
    margin_seconds: float = MARGIN_SECONDS

    def handles(self, run) -> bool:
        from specimen_digitization.research_harness.committed_pins import (
            committed_harness_route,
        )

        return committed_harness_route(run.profile_snapshot) is not None

    def reservation(self, workflow, principal, specimen, headroom: int) -> int:
        """What the step reserves: the run's headroom under its ceiling, or what
        the program's allowance has left when that is less (its ledger is read
        here, never written; lane_allowance.reserve_step reserves). A program
        allowance with less left than one expert request keeps the headroom, so
        reserve_step blocks the record as it always has; otherwise the meter's
        cap is what is left, and a field that does not fit goes to review.
        A monthly cap of the organization or the collection that applies
        (TENANT_BUDGETS.md) limits it the same way, by the least any of their
        ledgers has left this month (tenant_budget.room, read only). An
        attempt that already holds on one of those ledgers, never sent because
        a refusal later in the chain blocked it, reserves that same amount
        again: recomputed, the room would be smaller by its own hold, and the
        hold could never replay."""
        from specimen_digitization.application.domain import Scope
        from specimen_digitization.application.lane_allowance import (
            LegacyLedgerUnavailable,
            ProgramLedger,
        )
        from specimen_digitization.application.tenant_budget import (
            TenantBudgetUnavailable,
            recorded_micros,
            room,
        )

        policy = specimen.run.profile.execution
        if headroom <= 0:
            return headroom
        held = recorded_micros(specimen.run, FIELD_RESEARCH)
        if held is not None:
            return held
        try:
            tenant_left, held = room(workflow.repository, principal, specimen, FIELD_RESEARCH, workflow.clock)
        except (OperationalBlock, TenantBudgetUnavailable):
            # tenant_budget.reserve_step reports it with its own code.
            return headroom
        if held is not None:
            return held
        if policy.program_allowance_micros is None and tenant_left is None:
            return headroom
        try:
            profile = profile_of(specimen.run)
            price = _route_price(profile, profile.harness_route)
            left = [] if tenant_left is None else [tenant_left]
            if policy.program_allowance_micros is not None:
                ledger = ProgramLedger(workflow.repository, Scope(organization_id=principal.scope.organization_id,
                    collection_id=policy.program_ledger_collection), clock=workflow.clock)
                reserved = ledger.read()["reserved_total_micros"]
                left.append(max(0, policy.program_allowance_micros - reserved))
        except (OperationalBlock, LegacyLedgerUnavailable, ValueError, TypeError, KeyError):
            # The step and reserve_step report these with their own codes.
            return headroom
        left = min(left)
        return headroom if left < one_request_micros(price, profile) else min(headroom, left)

    def recheck(self, workflow, principal, specimen) -> None:
        """A run field research has completed reaches the handover again (a
        retry or resume, or a correction saved before the API knew field
        research): the clearance rules again, nothing researched or paid
        (refinalize)."""
        try:
            refinalize(specimen.run, specimen=specimen, blobs=workflow.blobs, today=workflow.clock().date())
        except EvidenceIntegrityError as error:
            raise OperationalBlock(str(error)) from error

    def give_up(self, workflow, principal, specimen, code: str) -> None:
        """Give field research up unsent: the run's own limits other than money
        (``code``, workflow.RESEARCH_LIMITS) leave no room for another attempt.

        No expert, source or meter is started and nothing is reserved, paid
        for or recorded as a paid call; the fields an earlier attempt settled
        are kept. Every field still to research is unresolved, with the
        run_limit reason, and the step's own rules decide the record
        (finalize_fields): a field the harness could not check waits on a
        person, so the record goes to review. One warning finding records the
        limit. The identified-by IRN keeps its nonblocking exception, as when
        research runs.
        """
        from .location_reassessment import KEY as REASSESSMENT

        run = specimen.run
        try:
            profile = profile_of(run)
            if REASSESSMENT in run.dependencies:
                # The workflow can give up before incrementing the attempt.
                # No explicit reassessment was sent: leave every field intact,
                # rather than falling back to ordinary unresolved-field work.
                run.dependencies.pop(REASSESSMENT, None)
                finalize_fields(run, profile, (), specimen=specimen, blobs=workflow.blobs,
                    today=workflow.clock().date())
                self._retained_reassessment(run, {f"run_limit:{code}"})
                return
            prepared = build_tasks(run, profile)
            outcomes = [
                FieldOutcome(task.key, FieldAnswer(outcome="sources_cannot_resolve", explanation=IRN_EXPLANATION),
                    finalized_without_model=True)
                if task.key in NO_APPROVED_AUTHORITY else FieldOutcome(task.key, None, failure="run_limit")
                for task in prepared[1]
            ]
            run.findings = [f for f in run.findings if f.rule_id != GIVEN_UP] + [
                RunFinding(rule_id=GIVEN_UP, rule_version=GIVEN_UP_RULES, severity="warning",
                    reason_code=f"{GIVEN_UP}:{code}")]
            decisions: dict[str, dict] = {}
            apply_outcomes(run, profile, prepared[1], outcomes, blobs=workflow.blobs, calls=(),
                asset_id=specimen.asset.id, decisions=decisions)
            finalize_fields(run, profile, outcomes, specimen=specimen, blobs=workflow.blobs,
                today=workflow.clock().date())
        except EvidenceIntegrityError as error:
            raise OperationalBlock(str(error)) from error
        trace_fields(run, prepared[1], outcomes, (), decisions)

    def run(self, workflow, principal, specimen, *, cap_micros: int, deadline_seconds: float) -> None:
        from .location_reassessment import KEY as REASSESSMENT, commit, working_run

        run = specimen.run
        reassessment_marker = copy.deepcopy(run.dependencies.get(REASSESSMENT))
        # This attempt researches: an earlier give-up of the run's research no longer stands. Removed
        # before the reassessment's working copy is made, so its commit cannot copy it back.
        run.findings = [finding for finding in run.findings if finding.rule_id != GIVEN_UP]
        research_run = working_run(run)
        route = None
        try:
            # Nothing is sent before the research below: an error here is the
            # step's setup, never an unknown outcome, and costs nothing.
            profile = profile_of(run)
            route = profile.harness_route
            meter = self.meter_factory(max(0, cap_micros), _route_price(profile, route))
            prepared = build_tasks(research_run, profile)
            resolver = self.resolver_factory(research_run, profile, meter)
        except OperationalBlock:
            record_cost(run, route, reserved=cap_micros, spent=0, outcome="failed")
            raise
        except Exception as error:
            record_cost(run, route, reserved=cap_micros, spent=0, outcome="failed")
            raise OperationalBlock("field_research_unconfigured") from error
        calls: list[SourceCall] = []
        outcomes = None
        unused: list[SourceCall] = []
        decisions: dict[str, dict] = {}
        # Research, then each field's decision (trace_fields), in one span.
        with logfire.span(SPAN) as span:
            try:
                outcomes, unused = asyncio.run(self._research(research_run, profile, prepared, resolver,
                    workflow.blobs, calls, self._bound(deadline_seconds), span, asset_id=specimen.asset.id))
            finally:
                # Research cut short by an error still settles to what the meter
                # spent: once asyncio.run returns no request is in flight, and each
                # one that ended early kept its worst case (MeteredModel). Only a
                # reservation still outstanding leaves the spend unknown.
                known = outcomes is not None or meter.outstanding_micros == 0
                record_cost(run, route, reserved=cap_micros,
                    spent=meter.spent_micros if known else None,
                    outcome="completed" if outcomes is not None else "failed" if known else "unknown",
                    model_calls=sum(o.model_calls for o in outcomes or ()),
                    tokens=getattr(meter, "reported", None))
            try:
                apply_outcomes(research_run, profile, prepared[1], outcomes, blobs=workflow.blobs, calls=calls,
                    asset_id=specimen.asset.id, decisions=decisions, unused=unused)
                retained = commit(run, research_run, decisions=decisions) if research_run is not run else set()
                blocker = finalize_fields(run, profile, outcomes, specimen=specimen, blobs=workflow.blobs,
                    today=workflow.clock().date())
                # This reassessment settles its family: only now that its finalize has succeeded do the
                # fields it still leaves unproved replace the family's earlier entries (an integrity
                # failure above leaves them exactly as they were).
                self._retained_reassessment(run, retained, replace=research_run is not run)
                if blocker is not None and research_run is not run and not last_attempt(run):
                    # The ordinary bounded operational retry keeps this explicit
                    # family's scope; it must not expand to unrelated fields.
                    run.dependencies[REASSESSMENT] = {
                        **reassessment_marker, "attempt": run.attempts[STEP] + 1}
            except EvidenceIntegrityError as error:
                raise OperationalBlock(str(error)) from error
            trace_fields(run, prepared[1], outcomes, calls, decisions)
        if blocker is not None:
            if run.paid_calls and run.paid_calls[-1]["step"] == STEP:
                run.paid_calls[-1]["outcome"] = "failed"
            raise AdapterFailure(blocker, BLOCKER_STATUS[blocker])

    @staticmethod
    def _retained_reassessment(run, retained, *, replace: bool = False) -> None:
        """Record the fields a reassessment leaves unproved on the run, so every later finalize derives
        them (application/standing_holds.py). `replace`: a reassessment that ran, after its finalize:
        its entries replace the family's earlier ones, which the finalize just derived."""
        from specimen_digitization.application.standing_holds import (
            REASSESSMENT_UNCONFIRMED, note_pending, replace_reassessment)

        codes = [f"{REASSESSMENT_UNCONFIRMED}:{key}" for key in sorted(retained)]
        if replace:
            replace_reassessment(run, codes)
            run.reasons = [reason for reason in run.reasons
                if reason.partition(":")[0] != REASSESSMENT_UNCONFIRMED or reason in codes]
        elif codes:
            note_pending(run, *codes)
        run.reasons = list(dict.fromkeys((*run.reasons, *codes)))
        if run.blocker is None and (codes or replace):
            run.disposition = Disposition.REVIEW if run.reasons else Disposition.CLEARED

    def _bound(self, deadline_seconds: float) -> float:
        from specimen_digitization.application.worker_deadline import current_deadline

        bound = deadline_seconds - self.margin_seconds
        deadline = current_deadline()
        if deadline is not None:
            bound = min(bound, deadline.remaining() - self.margin_seconds)
        return max(1.0, bound)

    async def _research(self, run, profile, prepared, resolver, blobs, calls, bound, span=None, *, asset_id=None):
        """Every field's expert (research_fields), then, on the units path, the one re-ask of a field
        a check of the stage marks (reask.again), within the time research left of `bound`: the
        outcomes, and the lookups of the re-asks whose answers were not kept."""
        loop = asyncio.get_running_loop()
        started = loop.time()
        async with self.tools_factory(run, profile, blobs) as tools:
            outcomes = await research_fields(run, profile, resolver=resolver, tools=tools,
                concurrency=self.concurrency, deadline_seconds=bound, prepared=prepared, calls=calls, span=span)
            from .reask import again

            return await again(run, profile, prepared, outcomes, resolver=resolver, tools=tools, calls=calls,
                blobs=blobs, asset_id=asset_id, seconds=bound - (loop.time() - started))


def _production_resolver(run, profile, meter):
    """The harness route's model through the Hugging Face gateway, as the
    ordinary extraction call builds its model (production.py _extract_direct).
    Under PrivateProviderModel, ClientTimeouts keeps the gateway's own
    timeout (MODEL_TIMEOUT_SECONDS) a TimeoutError, so a request it stops is
    the field's timeout."""
    if os.getenv("SPECIMEN_APPROVED_INFERENCE") != "true":
        raise OperationalBlock("provider_data_policy_and_spending_approval_required")
    from specimen_digitization.model_gateway import HuggingFaceModelGateway
    from specimen_digitization.provider_privacy import PrivateProviderModel

    from .experts import ClientTimeouts, make_resolver

    gateway = HuggingFaceModelGateway(timeout_seconds=MODEL_TIMEOUT_SECONDS)
    route = profile.harness_route
    gateway.route(route)  # An unknown route fails here, before any request.
    if getattr(profile, "declares_fields", False):
        return make_resolver(model_factory=lambda: PrivateProviderModel(ClientTimeouts(gateway.model_for(route))),
            meter=meter, date_rules=profile.date_rules, profile=profile)
    return make_resolver(model_factory=lambda: PrivateProviderModel(ClientTimeouts(gateway.model_for(route))),
        meter=meter, date_rules=profile.date_rules)


@asynccontextmanager
async def _production_tools(run, profile, blobs):
    """The record's approved sources over one HTTP client. A taxon request never
    carries the record's place text (verify_taxon; workflow's lookup step)."""
    import httpx

    from .sources import ApprovedSources

    places = [run.fields[key].literal for key in PLACE_FIELDS if key in run.fields and run.fields[key].literal]
    async with httpx.AsyncClient() as client:
        if profile.declares_fields:
            from .declared_sources import TABLE, DeclaredSources
            from .sources import SOURCES

            collection = tuple(dict.fromkeys(source for spec in profile.fields
                for source in spec.sources if source in TABLE))
            sources = DeclaredSources(blobs=blobs, client=client, place_text=places,
                sources=(*SOURCES, *collection), gbif_scope=profile.gbif_scope)
        else:
            sources = ApprovedSources(blobs=blobs, client=client, place_text=places)
        try:
            yield sources
        finally:
            sources.close()  # A GBIF verification still running ends now.


def production_step() -> FieldResearchStep:
    return FieldResearchStep(resolver_factory=_production_resolver, tools_factory=_production_tools)


# The approval hold's code, as the other modules read it here (application/standing_holds.py).
from specimen_digitization.application.standing_holds import APPROVAL  # noqa: E402,F401
