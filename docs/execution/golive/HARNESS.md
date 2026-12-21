# Go-live harness workstream (S4): spec deltas

Stages 6 to 8 of the go-live program ([PLAN.md](PLAN.md) section 4.1): the LLM
first pass, the agentic harness and the queue decision. Each pull request adds
its section here before its tests and implementation.

## 1. Tool calls keep their arguments when the conversation is replayed

The first pass and the harness are Pydantic AI agents on Hugging Face models
(G7), and their structured output and lookups are tool calls. Every model the
gateway returns must resend each earlier tool call with the exact arguments the
model produced, on every later turn: after a tool result, and on a retry after
invalid output (HAR-009). With pydantic-ai 2.40 and huggingface_hub 1.18 the
arguments were dropped, so DeepInfra rejected the second turn with HTTP 422 and
Novita passed an argument-less call to the model (observed 2026-09-23).

## 2. A step that fails after its external effect settled is a known block

Issue #80, G6 and QUE-005. A failure during a step's model or lookup call can
leave the call's outcome unknown. Once the call has returned,
a later deterministic failure in the same step, such as the phase check
`execute_phase` raising `EvidenceIntegrityError` after the extraction call in
`parse`, is a known operational block: the run records the failure's code
(`evidence_integrity_failure`, as `finalize` already does) or
`stage_failed_inspect_private_worker_logs`, releases the lease, does not charge
the provider's circuit, and accepts retry and reprocess. It is never
`external_outcome_unknown`, which retry and reprocess refuse. The exception's
class name is logged to the trace; its message is not, because it may carry
provider headers or label text.

## 3. The LLM first-pass call (stage 6)

The owner's words (PLAN section 1): "LLM does first pass at which final RAW
transcript should run against (it should also give at a VLM level what was
returned to the harness)". G7 runs it on a Hugging Face model; G19 and G20
decide what follows. This section is the call; section 4 schedules it and
records its decision.

**It names no reading** (WP 1.8 of `docs/execution/units/PLAN.md`). Since WP
1.8 the first pass is the units path's alone
(`docs/product-requirements/FIRST_PASS_UNITS_AND_SPECIMEN_ONTOLOGY.md`;
`first_pass.first_pass_units_direct`): it cuts each label into reading units
and says, per unit, which reader's text the image shows there, or `uncertain`,
or `not visible`; it never picks a reading. The owner's words on the earlier
pick (2026-10-25) still say why: "There an LLM opinion that's put in front
along with actual Raw transcription per model to the harness if needed as then
harness does its thing per field and settles as written or derived and so on",
and "Harness can decide as it goes out and learns more than what the raw
transcriptions are capable of". Each field expert receives the label's units
beside the raw readings, and the harness settles a field by the settlement
rule (the spec's section 4; FIELD_RESEARCH.md step 5): the image, a source and
readers that agree each back a text. The old first pass, which picked a reader
as advice to the harness (`FirstPassOutput.selected_reader`, its verdicts and
the prompt `transcription-disagreement-adjudication`), was removed in WP 1.8;
a run it processed is moved to the units path when it is reopened (section 4).

**Input.** The crop the readers saw and the readings, cut into numbered
segments at the spaces and line breaks they share, a range kept whole
(`first_pass.reading_segments`, `build_units_request`); readers whose texts
differ in whitespace alone share their segments. Readers appear as Reader A,
B, … in the profile's route order, never by model or route name. The first
pass letters up to 26 readers (one letter each; more block as
`first_pass_reading_count_unsupported`), but a profile may name at most 8
readers, the label risk budget (`review_risk.MAX_LABEL_READINGS`, enforced
when the profile is validated), so a label never has more than 8 readings.
Instructions are the pinned managed prompt `first-pass-units` (Logfire
`prompt__first_pass_units`). Its code default
(`prompts._FIRST_PASS_UNITS_DEFAULT`, served when Logfire serves no managed
version) keeps the biodiversity context the owner asked for on 2026-10-25 ("The
LLM system Prompt is to be working with biodiversity data and context should be
around it": "You work with biodiversity data.") and "Never prefer a text
because it reads more fluently", and carries the specimen ontology's brief text
and its rules about reading a label (`prompts.units_ontology`).

**Input binding** (the steward's review of #97, 2026-09-25). The readings must
be the region's own: each names the region and, when it records an input asset,
the run's asset; no reading appears twice; and they come in the profile's route
order. Otherwise the call blocks as `first_pass_contract_invalid` before any
request.

**Model and budget.** The profile's `first_pass_route`, pinned in
`run.dependencies` like the reader routes, provider pinned (no automatic
routing); a route that is not registered is not pinned, so the call blocks. A
call is budgeted like a reading: two requests (the answer and one output retry),
16000 tokens, the stage cost reservation `first_pass`, one key for every region,
and, like every billable step, 16,000 of the run's tokens. Each region's
`first_pass` reservation is sized by PLAN 4.3 in S3's route wiring PR: each
request from the crop, with 20,000 micro-dollars as its floor, and the call
reserves the sum of its two requests. The same PR names the pilot's first-pass
route; until then no lane run has a first pass. Its circuit is the first-pass
route's provider. Every request sends low reasoning and temperature 0
(`first_pass.UNITS_REQUEST_OPTIONS`) over the route's own request options, and
the call records them with its parameters.

**A cap hit.** A first pass stopped by its caps, its token total or an answer
cut off at its output cap (see **Failures**), returns no answer: the label gets
the alignment's units (`first_pass.alignment_units`, each image `uncertain`)
and the decision names no reading, each difference `uncertain`
(`first_pass.CAP_RATIONALE`). The owner's pipeline "can rely on raw for a final
check if LLM decided transcript output fails" (PLAN section 1): each reader's
raw reading goes to the harness. The call keeps the provider's usage up to the
stop and the responses kept before it (`completion_state` `usage_limit`);
Pydantic AI counts a response past the token total but does not keep it.

**Output**, validated before it is used (`first_pass.units_output_problems`,
then `reading_units.problems` on the label's units): units that cover the
segments once each and in order, each unit's image a reader's letter (a reader
that wrote text there), `uncertain` or `not visible`, and its fields field
keys; one output retry names the check that failed. The first pass never writes
text, and its decision names no reading: it lists the alignment's differences
(`first_pass.reading_differences_among`), each with every reading's span and
the verdict `uncertain` (`first_pass.UNITS_RATIONALE`). The call's own
provenance is an `Observation` (route, model, provider, prompt version, the
crop's digest as `input_sha256` like every observation's, the text request's
digest as `request_sha256`, raw responses, tokens, latency, finish state) whose
`literal_text` is empty.

**Materiality, and G19 on records already written** (the coordinator's reading
of the prompt and G19, 12:31Z on 2026-09-25). A difference is material unless
it is capitalization alone, and the code decides it: a difference whose spans
are equal once lower-cased is not material, so a spelling variant such as
"Straße" against "Strasse" stays material (the coordinator's ruling at 14:05Z,
which reads 12:31Z's "case-folded" as lower-cased). The model is not asked. A
new decision picks no reading, so G19's pick rule decides nothing on a new
run; `first_pass.g19_pick` keeps it for the records the old first pass wrote,
whose picks the evidence check holds to it (section 4, **Checked at
finalize**): a pick stood only when every material difference's verdict
supported the picked reader (`first_pass.supports`), and otherwise every
reading became a `raw_reading` handoff.

**Failures** (G6, QUE-005, PRD section 15). Rewritten on 2026-11-21 (lane R2) to
say what the code does; three of its earlier statements were already wrong before
the timeout change and are corrected here: a malformed answer was said to block
and accept Retry, an extraction's cap hit to block as `external_outcome_unknown`,
and the organiser to keep every unknown outcome as a block. Paths are under
`src/specimen_digitization/application/`. For an ordinary first pass
(`first_pass:<region>`) and the organiser's extraction call in `parse`
(`harness.extract_with_agent`), outside the evidence pilot
(`reliability.first_pass_failure_is_recoverable`,
`extraction_failure_is_recoverable`, reliability.py:163-203), a reader's are below:

- A rate limit, a server error (5xx), HTTP 402 or a timeout
  (`failure_is_retryable`, reliability.py:215-231) is retried with backoff
  (`Workflow.schedule_retry`, workflow.py:2278-2296). Each attempt reserves its
  cost again; an attempt whose outcome is unknown (a 5xx, a timeout) keeps its
  reservation in full, and a 429 or (by the change of 2026-12-19) a 402 that answered the
  call's first request is a refusal that costs nothing (DATA_CONTRACT.md). The
  attempt that uses up
  `max_attempts` is given up on (`first_pass_has_no_attempt_left`,
  workflow.py:2314-2346; `extraction_has_no_attempt_left`, workflow.py:2348-2367).
- A first pass whose route names a second provider (`fallback_provider`,
  section 5) can be sent there (added 2026-12-04; `first_pass.turn_provider`,
  `tests/test_first_pass_fallback.py`). The run pins the second provider beside
  the route (`dependencies.first_pass_fallback`). When the route's provider
  answers an attempt with a rate limit, the run's route pin moves to the second
  provider and the step's next attempt goes there, after the ordinary backoff
  and not the rate limit's wait. When an attempt at the second provider fails
  and is retried or given up on, the pin moves back; so it does when that
  attempt's worker stopped before saving its result
  (`Workflow._settle_lost_reading`). A refusal that blocks a run at the route's
  own provider (a request refused as invalid, HTTP 401, HTTP 403) is such a
  failure at the second one, never a block; it and an HTTP 402 there carry the
  status in the failure's code (`first_pass_fallback_http_<status>`), which the
  worker's `Specimen step failed` line shows beside `provider=`. While such an
  attempt waits for its retry the run's blocker is `model_provider_error`, a
  retry cause the app knows. A result the worker could not accept is held
  for a person as before, and leaves the pin where it is. No attempt is added: every attempt counts
  against the same `max_attempts`, reserves the same amount (the price list is
  keyed by route) and counts one step. The pin stays where it is for the run's
  later labels, and the provider circuit is the pinned provider's own. Each
  move is kept in `dependencies.route_repins` (rule
  `first-pass-rate-limit-fallback-v1`). Each attempt's cost row names the
  provider it went to (`served_by`), as does the step's audit event
  (`after.provider`), an attempt settled as lost included; the decision's call names the provider that answered. A
  run pinned before the key existed, a first pass that is not an ordinary one
  (the evidence pilot's) and a route that names no second provider never move.
- An answer still invalid after Pydantic AI's one output retry is
  `model_malformed_response` (reliability.py:397-404) and is given up on at once,
  never retried (workflow.py:2339, 2364).
- An answer cut off at its output cap (an incomplete tool call, or a last
  response whose finish reason is `length`) raises Pydantic AI's own
  `UsageLimitExceeded`, as the run's token and request limits do
  (reliability.py:385-396; agreed with S3, 2026-09-25). A first pass so stopped
  completes with no picked reading and the label's alignment units
  (first_pass.py:818-822); an extraction so stopped raises `ReadingStopped`
  (harness.py:322-326) and is given up on at once (workflow.py:2362-2363). A
  reader so stopped is a failed reading (below).
- The model child that ends at its deadline or exits after it started
  (`deadline_exceeded`, `worker_process_exit`) is an unknown outcome, retried and
  given up on as above (`model_runtime.child_without_answer`,
  model_runtime.py:151-178). A child that fails any other way
  (`worker_call_failed`: an exception it does not map, malformed input, invalid
  IPC; model_runtime.py:243-254) blocks the run as `external_outcome_unknown`,
  held for a person (workflow.py:1727-1735): an operator's Retry is refused
  (api.py:405-414, 2844-2845), and only an administrator's reconcile can run the
  step once more, a first pass only (`RECONCILABLE_READ_PREFIXES`,
  workflow.py:2494); the drain never makes a held block due again
  (`Workflow.recover_blocked`, workflow.py:2158-2161), so nothing lifts such a block
  at `parse`.
- A step the run's own limits leave no room for (`UNAFFORDABLE`,
  workflow.py:390-397) is given up on unsent (workflow.py:966-973).
- An authentication or authorization error, and a request the provider refuses
  as invalid (HTTP 400, 404, 413 or 422: `model_request_rejected`), block at once
  and name their cause, since asking again repeats them. A reader's refused
  request is the one exception since 2026-12-04: it ends that reading and the
  run goes on ("A reader's refused request", below).
- A missing pinned route or prompt blocks a first pass as
  `pinned_model_route_unavailable` or `pinned_prompt_unavailable`
  (first_pass.py:338-353); a changed pinned route blocks the organiser as
  `pinned_model_route_changed_requires_new_run` (production.py:1601-1607).

A first pass given up on records the `first_pass_given_up` finding; the label's
transcript is resolved only where its readers agree on a text that is not empty
and no reader marks an unreadable span, and the label keeps the
`unresolved_transcription` reason either way (below); an extraction given up on records
`extraction_given_up` and `parse` goes on with its deterministic parse and no
model candidates (workflow.py:1414-1440). Either way the run goes on to its queue
decision. A block produces no queue disposition.

**A reader's failures** (G6, 2026-10-09). A reading is a pure read: the parent
saves its observation only after the call returns, so asking again cannot corrupt
data or duplicate an observation, and costs one more reservation. A reader whose
child ends as anything but an answer (a deadline, a kill, a transport error, an
exception the child does not map), or whose provider answers 429, a server error,
a timeout or a malformed answer (HTTP 402 included), is therefore a known
failure and never `external_outcome_unknown`. A reader that answers after its
effect timeout keeps its observation. The workflow retries the step through its
existing retry (`max_attempts`, backing off); each attempt reserves its cost
again, and an attempt whose outcome is unknown keeps its reservation in full
(PLAN 4.3). When the attempts are used up, the step completes with no
observation, as for a cap hit, and the queue decision names
`independent_observations_missing:{region}` among the record's holding or open
reasons (it can still clear by the rule below; the C4 run of 2026-11-21 cleared
slide 105526335 so); a region no reader could read
keeps a transcript with no text and no readings. Every reading that gave no
observation is recorded in `paid_calls` as `failed` with its `failure_code`, and
its reservation stays held in full (`cost_basis: reserved`), except an attempt
the provider refused with HTTP 429 or (by the change of 2026-12-19) HTTP 402 before any
answer, which costs nothing and
releases its reservation (`cost_basis: refused`, DATA_CONTRACT.md), and, since
2026-10-17, an attempt whose provider reported every request's tokens (an answer
that stayed malformed, a reading stopped by its limits), which costs what those
tokens cost and releases the rest (`cost_basis: computed`). An authentication or
authorization error still blocks at once and names its cause, since asking again
repeats it. A reviewer cannot record supported text
for a region no reader read (the decision is refused, 422, and the record is
unchanged: verification would refuse text with no reading to trace to); an
abstention still can be recorded.
The rule is `reliability.reader_failure_is_recoverable`; ordinary first-pass
comparisons and the organiser's extraction have the narrower rules above. Field
research and every effectful step keep their unknown outcome as a block, and so does a
reader of the evidence pilot, whose exact cohort
reservations and zero retries never replay a paid call (a pilot reader that is
stopped by its limits ends as `external_outcome_unknown` too). A run that was
already blocked as `external_outcome_unknown` stays so.

**A reader's refused request** (2026-12-04; the collections run, where 23 of 223
photos ended `processing_blocked` on one reader's refusal while the other
readers had read the label). A reader whose provider refuses the request as
invalid (HTTP 400, 404, 413 or 422: `model_request_rejected`) is given up on at
once, without a retry, since asking again repeats the refusal
(`reliability.reading_request_rejected`; a reader of the evidence pilot keeps
its block). The step completes with no observation, as for a reader whose
attempts are used up, and the run goes on to its queue decision. What records
it:

- a warning finding `reading_request_rejected:{region}:{route}:http_{status}`
  (rule `reading-request-rejected-v1`, `reliability.note_rejected_reading`);
- the reading's `paid_calls` row, `failed`, with `failure_code`
  `model_request_rejected:http_{status}` and its reservation held in full;
- the worker's log line `branch=reading_request_rejected` with `http_status` and
  `provider_message`: what the provider said, kept only for a reader's first
  request (its fixed prompt and the crop; a later request holds the model's
  earlier answer, which is label text), and of it only the words of a fixed
  list of refusal terms, in lower case: every other part is replaced by `_`,
  whatever it is (a key, a number, an address, a name, encoded data), and the
  result ends on a whole word within 200 characters
  (`provider_privacy.provider_message`). Instrumentation still sees only
  `provider_request_failed`.

A label no reader read, with a reader refused, holds the record:
`label_unread_request_rejected:{region}` is a derived standing hold
(`standing_holds.unread_labels`), so the record is held for a person and never
cleared by the system, whatever its other labels give. A label another reader
read keeps the ordinary `independent_observations_missing:{region}` reason. A
misconfigured route (a wrong model id answers 404 on every label) therefore
shows as that finding with its status on every record, and holds every record
it leaves unread. A first pass, the organiser and field research still block on
`model_request_rejected`.

**The crop a reader is sent is bounded** (2026-12-04). A run pins
`dependencies["reader_crop_bound"]` when its dependencies are first pinned
(`ProductionAdapters.pin_dependencies`): version `reader-crop-bound-v1`, long
side 3,072 px, 8,000,000 pixels, 8,000,000 encoded bytes, and no other numbers
(`region_pixels.crop_bound_of` refused any other pin until the second version
below; it compares numbers by value, since the production store returns them
as doubles). The canonical crop
(`region_pixels.region_png`, the bytes whose digest is every observation's
`input_sha256`) of a region within the bound is byte for byte the unbounded
one; a larger one is scaled down (Lanczos, aspect kept, the short side rounded
up) before it is encoded, and scaled again until its PNG is within the byte
bound. A crop carries the photo's colour profile, which scaling does not
shrink: on a crop over the byte bound a profile of more than an eighth of the
bound is left out, so the pixels always have room. The readers, the first pass,
the second opinion and the evidence check all cut the crop under the run's pin,
so the digest still verifies. A run with no pin (every run pinned before the
bound) keeps the unbounded crop and is pinned again without the bound, so its
pins stay the ones it stored (the evidence pilot compares them). A region's
geometry stays in the photo's pixels: no model returns a position inside a
crop. The numbers come from the 882 reader calls of the 223 collection
photos: Nemotron at Baseten refused every crop of 16.44 MB or more and every
crop whose long side, after its own resize to about 3.2 megapixels, was 3,647 px
or more (accepted: 15.34 MB and 3,492 px); Qwen at DeepInfra refused 22.29 MB
and more, and spends one token per 28 by 28 pixels against a 16,000-token limit.

**The crop's aspect ratio is bounded too** (2026-12-19). A new run pins version
`reader-crop-bound-v2`: the first version's numbers and `max_aspect` 32. A crop
whose long side is more than 32 times its short side is padded with white,
centred, on its short side until it is not (after any scaling, so its long side
is unchanged), and is sent with all of the region's own pixels. Baseten
(handwriting-nemotron and first-pass-glm) answers HTTP 400
`media_aspect_ratio_limit: Media aspect ratio exceeds 40:1`; Insects specimen
48a71d53-0ec2-50ff-af47-958c302122e5 was blocked on `model_request_rejected`
by its first pass on a 467 by 10 px region. A probe that day refused 467 by 10
and 10 by 467 and accepted 467 by 12, 400 by 10 and 2,400 by 60; 32:1 leaves
room for a provider's own resize. A crop within 32:1 is byte for byte the first
version's. A run pinned again keeps the version it pinned
(`region_pixels.pinned_crop_bound`), so a run begun under the first version
keeps its crops and digests. The upright step's four panels are cut under the
run's second-version bound too (`upright.panels`), so a sliver is padded there
as well; under the first version or none a panel is cut with no bound, as
before, so a large colour profile stays in it.

**A provider call that times out** (2026-11-21; the coordinator's engineering
ruling, "a timeout is a timeout", not an owner ruling; it adds no adjudication or
queue rule). The HTTP client's own timeout (`httpx.ReadTimeout`, `ConnectTimeout`,
`WriteTimeout`, `PoolTimeout`, none of them a `TimeoutError`) on a reader, a first
pass or the organiser's extraction is made `TimeoutError("provider_request_timeout")`
beneath `PrivateProviderModel` by the field experts' wrapper
(`field_research.experts.ClientTimeouts`, used in
`transcription.build_literal_transcription_agent`, `first_pass` and
`harness.extract_with_agent`), so `reliability.run_agent_bounded` reports it as
`provider_deadline_outcome_unknown`: an unknown outcome, each attempt held at its
full reservation, retried and given up on by the rules above. Before,
`PrivateProviderModel` made it a bare `RuntimeError("provider_request_failed")`
and the isolated child ended `worker_failed`: a reader recorded
`reader_worker_failed` (the same attempts and end), while a first pass or an
extraction ended `worker_call_failed`, blocked as `external_outcome_unknown` and
held for a person. Any other transport error (`httpx.ReadError`, `ConnectError`)
is unchanged. Measured at the published pilot prices through the real child
(`tests/test_provider_timeouts_recoverable.py`): a reader makes 3 attempts held
at 20,000 micro-USD each; the organiser 3 at 58,164. A first pass holds 318,670
per attempt against the specimen's USD 1 limit, so how many attempts go out
depends on what the run already holds: a third attempt goes out only while the
run otherwise holds at most 43,990 micro-USD (1,000,000 less three reservations).
A run that still holds its segmentation reservation (182,321, as when SAM 3
reported no instance time; also a cold start settled at 115,360, the G51
reviewer's probe) sends 2 attempts (about USD 0.64 held, where the block held
one reservation); the third is given up on unsent as `cost_budget_exhausted`. A
run whose segmentation settled at a warm instance's reported time (2,600;
production's adapter records that report, production.py:1783-1797) sends 3
(958,610 held in all, about USD 0.96), the label is given up on
`provider_deadline_outcome_unknown`, and the organiser's extraction is then
given up on unsent as `cost_budget_exhausted`. In both cases every later label's
first pass on that specimen is given up on unsent as `cost_budget_exhausted`.

What such a record shows (the G51 reviewer's probes of 2026-11-21,
`~/specimen-golive/autonomy-program/R2/g51_probes/`: a two-label slide with a real
QR code and the real segment step, the published profile, the real child raising
`httpx.ReadTimeout`; field experts scripted, the second opinion not mounted). It
can end cleared by the system when its catalogue number settles, for example
from the slide's QR code: the clearing rule is the coordinator's ruling of
2026-11-18 under the owner's words recorded in PROGRAM.md section 1 ("As long as
the mandatory ones are filled it should be cleared."). With a first pass given
up on, every field drawn from a given-up label is flagged (`label_unsettled`);
where every label's first pass was given up on, no value shows without a flag,
while a label whose first pass answered shows its values as in a normal run (4
of the reviewer's 24 runs: nine fields, or the catalogue number). With the
organiser given up on, the flags equal a
normal run's; a field only the organiser finds is blank and flagged; where a
label's readers differ, the label's doubt is not raised, though the differing
fields are blank and flagged. No value is shown that no reading or the code
supports. This is not a new end state: before this change the same record
followed an HTTP 504 on every attempt.

**A reading whose worker stopped** (G6, 2026-10-11). The workflow saves a
reading's intent (`external_outcome_unknown` and a lease) before the call and
its result after it. If the worker stops between the two (a job's time limit, a
lost instance), the lease runs out with no result saved. The next drain after
the lease settles that attempt as a failed reading, `reading_result_lost`,
instead of parking the run (`Workflow._settle_lost_reading`):
- On a priced run, it is recorded `failed` in `paid_calls` at its full
  reservation, which stays held.
- One exception: the program ledger may show that the stopped worker had
  already settled that attempt. Then the attempt is recorded at that settled
  cost, and the run's budget is settled to it, so the two agree. That needs
  the ledger's envelope for the attempt to match the run: the same reservation
  and allowance, read back as exact integers. Otherwise the attempt stays held
  in full.
- Its effect timeout counts as spent active time.
- The reading is asked again within `max_attempts`. After the last attempt its
  step completes with no observation and the record goes on to its queue
  decision as above (where it can be held or cleared).

Any other step whose worker stopped after saving its intent, and a reader of
the evidence pilot, still parks as `external_outcome_unknown`. So does a
reading during which the worker's own code (not the child) raises an
unexpected exception. A run already parked that way stays parked until an
administrator reconciles it; reconciling is possible at a reading or a first
pass only (`RECONCILABLE_READ_PREFIXES`, workflow.py:2494). Specimen 105526322 is one: a release before the
reader rules blocked it on 2026-10-09. Reconciling reads the label again, and a
failure of that reading follows the reader rules above, so a reading that keeps
timing out ends and the run goes on.

**A first pass given up on** (G6, 2026-10-11, specimen 105526323, whose first
pass was answered HTTP 429 on all three attempts and dead-lettered the run as
`retry_budget_exhausted:model_rate_limited`). When the last attempt
(`max_attempts`) of a first pass fails with a failure the workflow retries
(`reliability.failure_is_retryable`: a rate limit, timeout or provider error,
HTTP 402 included), the ordinary first pass is given up on as a reader
is: its step completes with no decision and the run goes on through
`adjudicate`, `parse` and field research. At `adjudicate` a label whose readers
agree, on a text that is not empty, with no reader marking an unreadable span,
gets a resolved transcript (workflow.py:1344-1352); otherwise its transcript
stays unresolved. Either way its decision kind is `identical_readings` where
the readers agree (first_pass.py:959). A warning
finding `first_pass_given_up:{region}:{code}` beside the record names the label
and the failure. Field research gives such a label the
`unresolved_transcription:{region}` reason however its fields settle, unless a
person has since transcribed it (`field_research/step.py:4395-4401`): no first
pass compared its readings. Keeping the reason is not holding the record: the
reason holds the record only where the label's fields include a mandatory one,
the catalogue number counting only when the slide's QR code does not confirm or
give it (`split_reasons`, step.py:4664-4686); otherwise it is an open reason,
and with no other holding reason the record is cleared by the system
(step.py:4769-4791). A 429 or (by the change of 2026-12-19) a 402 refused before any
answer still costs nothing
(`cost_basis: refused`); another given-up attempt whose cost is not known stays
reserved in full, and one whose provider reported every request's tokens
settles at them (`cost_basis: computed`); each is
recorded `failed` with its `failure_code`. A malformed answer is given up on
at once (above). An authentication or authorization error,
`model_request_rejected`, an invalid child result, incomplete child cleanup
(model_runtime.py:239-242) and a first pass of the evidence pilot still block
and name their cause. The rule is
`Workflow.first_pass_has_no_attempt_left`; a first pass the run's limits leave
no room for is given up on unsent (above).

**Ordinary first-pass transient recovery** (camera intake, 2026-10-11).
`reliability.first_pass_failure_is_recoverable` permits the existing bounded
retry policy after a provider 5xx or a terminated child's deadline. This
comparison is tool-free: it reads retained observations and a crop; the parent
saves one decision per region. It does not publish or create a specimen.
Uncertain billing still holds the entire original reservation, and each new
attempt reserves again against all existing limits. A known first-request 429
refusal (by the change of 2026-12-19, a first-request 402 too) remains zero-cost even if
the elapsed deadline was exceeded. The
published run cap can stop the retries before all attempts are used: the next
attempt is then given up on unsent as `cost_budget_exhausted` (workflow.py:966-969),
not blocked. An unknown outcome stored by an earlier release is made due again
by the drain only where the attempt is recorded as unanswered, or where no kind
is recorded at all (a legacy row) (`unknown_outcome_recoverable`,
workflow.py:515-529); one recorded as held stays for a person. The organiser's extraction has its own rule
(`extraction_failure_is_recoverable`, above); this exception does not apply to
research, publication, the evidence pilot or a child whose termination cannot be
confirmed. Offline regressions exercise the real
isolated child and dispatched worker; they are not live-device acceptance.

**Stuck first passes go on by themselves** (2026-10-12; replaces the run-cap
and historical-unknown sentences above for an ordinary first pass). The owner:
"the ones stuck in intake should all successfuly end up in the main specimen
queue based on how the pipeline+harness resolve them". Tests:
`tests/test_first_pass_stuck_recovery.py`.
- A pin that names the registered first-pass model at another provider is moved
  to the registered provider before the step's call, and the move (route,
  model, old and new provider, time) is kept in `run.dependencies["route_repins"]`
  (`first_pass.repin_first_pass_route`). A pin of another model is never moved
  and still blocks as `pinned_model_route_unavailable`. The price list is keyed
  by route, so the reservation and the USD 1 cap do not change.
- A first pass the run cannot afford under its own limits (`cost_budget_exhausted`
  and the token, call and active-time budgets) is given up on unsent, with that
  code in its `first_pass_given_up` finding; earlier attempts stay held.
- A first pass whose worker stopped after its intent is settled as
  `first_pass_result_lost`, as a reading is (above); after its last attempt it is
  given up on. An attempt already recorded is not recorded or counted again.
- Each drain execution, when it takes a collection, lists its blocked records
  and makes due a blocked ordinary first pass whose blocker is
  `external_outcome_unknown` (lease ended), `pinned_model_route_unavailable`
  (when the pin can be moved), a budget above, `provider_circuit:*`,
  `lane_run_not_progressing` or `lane_handover_without_progress`; one blocked as
  `retry_budget_exhausted:<code>` is given up on with `<code>`
  (`Workflow.recover_blocked`). At most three recoveries per step, each kept in
  `run.dependencies["automatic_recoveries"]`. It makes no call. Evidence-pilot
  runs, sensitive records and runs with a disposition are left alone. The
  listing is read page by page and the scan ends at a stop signal or at the
  window's close, so the drain keeps its time to release the fence and hand
  the rest on; the next execution scans again.
- What wakes them is the next worker execution: any upload, process request or
  run action starts one (LANE.md T1), and an execution hands left work to the
  next. Nothing new is scheduled, and a deploy alone starts no execution.

**The organiser's extraction, and a malformed first pass** (2026-10-12;
replaces, for these two calls, the sentences above that keep the organiser's
unknown outcome and a first pass's `model_malformed_response` as blocks).
Production, 13:00Z-13:34Z, collection 200d7057: `parse`'s one model call (the
organiser's extraction, agent `insects_bounded_extractor`, on the profile's
first reader route, `handwriting-qwen`) was answered HTTP 504
`provider_request_failed` after 120 s for five of six camera-intake runs, and
each blocked as `external_outcome_unknown` with nothing to carry it on.
Specimen 19f0f1f6's first pass answered malformed after its output retry and
blocked as `model_malformed_response`, also for good. Tests:
`tests/test_extraction_recovery.py`, and in `tests/test_rate_limit_refusal.py`
`test_a_malformed_first_pass_is_given_up_at_once_and_the_record_goes_to_review`
and `test_the_organisers_refused_call_costs_nothing`.
- The extraction is a tool-free model read, as the first pass is
  (`reliability.extraction_failure_is_recoverable`): it reads the run's
  readings, its child writes only content-addressed provenance, and the parent
  applies its candidates after the call returns. A rate limit, a timeout, a
  provider error (an HTTP 5xx's unknown outcome included) or a killed child's
  deadline is retried within `max_attempts`; every uncertain attempt is
  recorded `failed` with its `failure_code` and keeps its whole reservation.
- After its last attempt, on an answer still malformed after the output retry,
  or when stopped by its token limits (`extraction_usage_limit`), the
  extraction is given up on: a warning finding `extraction_given_up:<code>`,
  `parse` completes with the deterministic parse alone, and the run goes on to
  field research and its disposition. An extraction the run cannot afford is
  given up on unsent with the budget's code; a worker that stopped after the
  call's intent settles it as `extraction_result_lost`, retried, then given up.
- A first pass whose answer stays malformed is given up on at once with
  `model_malformed_response` (not asked again).
- `Workflow.recover_blocked` makes due a run left blocked at its extraction as
  `external_outcome_unknown` (the five runs above), which then settles that
  attempt as lost and retries or gives up, and gives up an extraction or a
  first pass left blocked as `retry_budget_exhausted:<code>` or
  `model_malformed_response` (19f0f1f6). It reads the first pass's blocker
  list for the extraction too, a moved pin aside.
- Every `external_outcome_unknown` this code saves at an ordinary first pass
  or extraction says what it is, in
  `run.dependencies["unknown_outcome_kinds"]["<step>:<attempt>"]`
  (`workflow.UNKNOWN_OUTCOME_KINDS`). The call's intent is saved as
  `unanswered`: a worker that stops before the result leaves it so, and the
  lease's end or the drain carries it on. A result the parent could not accept
  (an invalid child result such as `invalid_json_input`, extraction fields
  that do not match the run's, a child whose cleanup is not confirmed, an
  unexpected exception in the parent) is saved as `held` and never recovered
  automatically; it stays blocked for a person. Provider and deadline failures
  of these reads are known failures now, never unknown outcomes.
  A kind is kept only while its attempt is unresolved. When an attempt's
  outcome is known (completed, a known failure that is retried, given up,
  settled as lost) the kinds of that attempt and of every earlier attempt of
  the step go, and a new attempt's intent drops the earlier ones too: an
  attempt starts only after the one before it ended, so a path that replaced
  an unknown blocker without settling its attempt (the active graph's
  size-limit block, then a person's retry) leaves nothing behind. Every
  step that ends passes through `workflow.end_step`, which drops every kind
  of that step (a step that has ended has no unresolved unknown outcome), and
  giving the extraction up drops the kinds of `parse`. An administrator's
  reconcile drops every kind of the reconciled step. The recovery tests check
  every save for a kind left on an ended step (`tests/conftest.py`). So the
  kinds add no drift of their own to the pins of the append-once pipeline-run
  row (#146; `tests/test_projection_writer.py`). Other records already
  change `run.dependencies` after it is written: `ordinary_cost_settlements`
  for priced calls, and `automatic_recoveries` and `route_repins` (#315) for
  recovered or re-pinned runs; not changed here. (Since PR #464 one more:
  `field_research_over_lines`, field research's mark for the habitat
  (`step.OVER_LINES`), written and removed after the row may have been
  written: FIELD_RESEARCH.md, "A host the label writes is the Habitat".)
- Legacy rows (the coordinator's decision of 2026-10-12, the owner having
  delegated technical decisions; replaces the second review round's stricter
  rule). An unknown attempt with no kind was saved by code before this record
  existed, which saved a provider's HTTP 5xx and an invalid child result
  alike, so its cause cannot be read from the run. Logfire (2026-10-12
  13:00Z-13:34Z) shows the known stuck rows, the five runs above, were HTTP
  504s, and the recovery is bounded: the existing path (`max_attempts`, three
  automatic recoveries per step, every attempt reserved in full under the run's
  USD 1 limit), ending at worst with the call given up and the record in
  review. It never publishes. So a legacy row is recovered, and its automatic
  recovery is recorded with `"rule": "legacy_unknown_recovered"`; a rare
  legacy contract failure ends visibly in review instead of stranded. The
  same holds for a first pass saved as unknown after a 5xx before e52503c5.
- Tests (`tests/test_extraction_recovery.py`):
  `test_a_504_left_unknown_at_the_extraction_by_the_old_code_is_recovered_as_legacy`
  (built from a6b72f6f's own save by switching the extraction's
  recoverability off for the first drain),
  `test_an_extraction_result_the_parent_cannot_accept_stays_blocked_after_its_lease`,
  `test_a_call_left_unanswered_by_a_stopped_worker_is_marked_and_carried_on`,
  and `test_every_unknown_outcome_this_code_saves_at_the_extraction_has_a_kind` and
  `..._at_a_first_pass_has_a_kind`, which check every save; in
  `tests/test_first_pass_stuck_recovery.py`,
  `test_a_blocked_unknown_comparison_is_retried_by_the_drain`.
- `parse` parses and extracts into a working copy of the record. When the
  step does not end (a retried extraction, an evidence integrity failure
  after it, a refused human-field check), the run's fields, evidence and
  token usage are put back as they were before the attempt (its reservations
  stay), so a retried or given-up `parse` keeps one evidence row per parsed
  line
  (`tests/test_step_outcome.py::test_a_retried_parse_keeps_one_evidence_row_per_parsed_line`,
  `::test_integrity_failure_after_extraction_is_a_known_retryable_block`, with
  and without a person's preserved fields).
  A first-pass retry adds nothing either: its decision replaces the region's,
  and its tokens are counted only when it answers.
- A first pass or extraction whose attempts are used up (`run.attempts`, which
  the call's intent saves, at `max_attempts`) is given up on unsent when its
  step comes round again, with `max_attempts_used`; it is never sent a fourth
  time. That happens when the last attempt's result is lost to the active
  graph's size limit (which reloads that attempt's intent without the give-up
  it had recorded) and a person retries, or when a person retries a block on
  the last attempt. The lost attempt keeps its whole reservation; nothing is
  released or reserved again
  (`tests/test_extraction_recovery.py::test_a_last_extraction_whose_result_was_lost_is_not_sent_again`,
  `::test_a_last_first_pass_whose_result_was_lost_is_not_sent_again`).
- An authentication or authorization error and a request the provider rejects
  still block with their cause, and the evidence pilot is excluded, as for the
  first pass.
- The route stays on Novita. Two probe rounds on 2026-10-12, sequential, the organiser's real agent and output type on two synthetic
  label readings with production's limits, and a forced-tool image read of one
  label: Novita extraction 0 of 3 (HTTP 504 at 120 s each); DeepInfra, which
  lists the same model cheaper (USD 0.15/0.60 per million tokens against
  0.20/0.70), extraction 3 of 3 (32-101 s, 368-523 output tokens) and then 0 of
  5 (HTTP 504 at 120 s each). Image reads: Novita 3 of 3 at 55-73 s, then 5 of 5
  at 4-5 s; DeepInfra 3 of 3 at 2-4 s, then 5 of 5 at 3-81 s. Neither provider
  was reliably better; the 504 at 120 s is the Hugging Face router's own limit
  on one request, which a slow extraction reaches on either provider.

**Field research at a run limit** (2026-10-12; replaces, for field research,
the block on the run's own limits other than money). Production, about
22:24Z: a camera photo (asset c7e52321bd4b...) failed its first field
research attempt (experts answered `UnexpectedModelBehavior`; the taxon's
expert stopped at its own usage limit) and was scheduled for a retry. The
retry's budget check (`Workflow._step`) found no room for another 16,000
reserved model units under the run's `max_tokens` and saved it
`processing_blocked` as `token_budget_exhausted`, which the app reads "The
run reached its limit on model units. An administrator must review the
approved limit." Nothing carried it on. Tests:
`tests/field_research/test_research_limit_recovery.py`.
- Field research the run has no room for under one of its own limits other
  than money (`workflow.RESEARCH_LIMITS`: the step, external request, model
  unit and active time limits) is given up on unsent
  (`Workflow._give_up_field_research`, `FieldResearchStep.give_up`). No
  expert, source or meter starts, nothing is reserved, attempted or paid,
  and the fields an earlier attempt settled are kept. Every field still to
  research is unresolved with the reason "The run reached one of its
  processing limits before this field could be checked." (failure
  `run_limit`), the step's own rules finalize the record, and it goes to
  review with a warning finding `field_research_given_up:<code>`
  (`test_a_retry_the_model_unit_limit_leaves_no_room_for_goes_to_review_unsent`).
- The run's cost ceiling and the program's allowance are limits on money
  and still block (FIELD_RESEARCH.md, step 8), and they come first: a run
  whose model units (or another limit above) are spent too keeps the money
  block. Before giving up, the step checks the cost settings, the saved cost
  totals and the ceiling, then reads the program's ledger
  (`lane_allowance.admits`, read only, nothing reserved); an allowance that
  cannot pay for one expert request, or a ledger that cannot be read, blocks
  with its own code
  (`test_a_retry_over_the_money_ceiling_still_blocks[money_and_model_units]`,
  `test_the_program_allowance_comes_before_the_model_unit_limit`).
- `Workflow.recover_blocked` makes due a run left blocked at field research
  by one of those limits, within the same three recoveries per step; the step
  then gives it up as above
  (`test_a_run_left_blocked_at_the_model_unit_limit_is_recovered_by_the_drain`).
  Sensitive records, runs with a disposition or a live lease, and the money
  blocks are left alone
  (`test_sensitive_finished_leased_and_money_blocks_are_never_recovered`).

**Waiting after a rate limit** (2026-10-11). A step that fails with an
`AdapterFailure` whose status is `rate_limited` (a model call's HTTP 429 is
`model_rate_limited`) waits at least 30 seconds before its second attempt and at
least 90 before each later one (`reliability.RATE_LIMIT_FLOORS`). The wait's base
is the larger of that floor and the usual backoff, which doubles with each attempt
(2 seconds after the first, up to 256 after the eighth), and jitter adds up to the
base again; so with a profile's later attempts the wait can exceed 90 to 180
seconds. Every other failure keeps the backoff alone (2 to 4 seconds after the
first attempt, 4 to 8 after the second). A later Retry-After is still honoured. The run holds no lease while it
waits and is not sent before `next_retry_at`; the drain works on the next
requested run meanwhile, and waits for the retry when nothing else is due.

**A reader's line breaks** (2026-10-11). An answer whose `verbatim_text` is its
`lines` in order, with each break between two lines written as a newline, a
space or `↵` (U+21B5), or, since the rule written on 2026-11-22, as any run of
those, an empty run included, is not malformed: it is read as its lines joined
with newlines. Novita's Qwen3-VL wrote breaks as spaces or `↵` in all 18 answers of
run 0c7f52e1, so every handwriting-qwen reading of that run failed as
`model_malformed_response` and each label had one reading. Text that differs
from the lines in any other way is still malformed.
`docs/product-requirements/HUGGINGFACE_MODEL_ROUTING.md` ("How a reader's
answer is read") has the rule and the recorded answers.

**Tracing.** The agent carries no instrumentation override; it inherits the
lane's global setting (content on, binary off in approved-content mode, S3 T5).
The pinned managed prompt reaches the call's span through Pydantic AI's
`include_model_request_parameters`: it is static text, and G3 asks for every LLM
level's system prompt to be visible in Logfire.

## 4. The first pass in the workflow, and what each region records

**When.** Every region with at least two stored readings, one of them with
text (TRN-001, TRN-008), identical readings included, gets one external,
billable step `first_pass:{region_id}` (section 3) after its transcribe steps
and before `adjudicate`; a run that already passed `adjudicate` is never given
one (`Workflow.next_step`). A region with one reading gets the alignment's
units at `adjudicate`, with no call, and so does a region whose first pass was
given up on (below); a region whose readings hold no text gets no units. A region
whose text a person wrote, which a run moved to the units path keeps (below), gets
no call either: its text source is the person's text, which `adjudicate` cuts into
its units (`first_pass.source_units`). A decision for another region, one that
names a reading, a verdict other than `uncertain`, `material` flags that differ
from the spans, or units of another label, or units that fail
`reading_units.problems` against the region's readings, blocks as
`first_pass_contract_invalid`. A call that comes back naming another route or
another asset is refused as `external_outcome_unknown`, as a reading's is.

**A run of the old first pass, reopened** (WP 1.8). A run records the path it
took (`Run.first_pass_path`): every new run records `units`
(`reading_units.UNITS`; the API's intake and region review, bulk intake and the
source import create runs so), and a run stored without the key is a run the old
first pass processed (`reading_units.OLD`). When such a run is reopened (a
person's transcript edit, a field decision that reopens it at `lookup`, a
resume, a retry, a location reassessment or a reconcile makes it step again; a
history restore runs nothing, so a restored run moves when it is next resumed
or edited), `Workflow._step` moves it to the units path before it picks its
step (`Workflow._move`, `workflow.move_to_units`): the units prompt is pinned
beside the run's other pins, where it pins prompts (`production.pinned_prompt`);
the first pass and every step after it are scheduled again, so the units first
pass runs before `parse` on each label whose text no person wrote; and its
recorded path becomes `units`. Each step it runs again gets one fresh allowance
of `max_attempts`, counted from the move (`workflow.attempts_used`): the move
records the attempts of those steps once per run
(`run.dependencies["attempts_at_units_move"]`), and a history restore keeps that
record as it keeps the run's attempts, so a run restored to a revision from
before its move and moved again gets no second allowance. The pins
(`pin_dependencies`) keep the record as they keep a carry. `run.attempts` keeps
counting, so each attempt's cost-ledger key `step:attempt`
(`tenant_budget.recorded_micros`, `lane_costs.record_step`) is new. Its old
first-pass decisions, machine transcripts and findings (rule
`first_pass_preference`), its lookups and its disposition go; its readings and
their attempts and costs stay. What becomes of a person's input:

- Transcript edits and abstentions (`review_transcription`) stay. The move keeps
  each such transcript with the person's text, state, name and reason, and
  `adjudicate` applies it again to its label's new transcript; the label's units
  are then the person's text (`first_pass.source_units`, no units call), or after
  an abstention its readings' (the units call runs).
- A field decision (`review_field`) saved after the run's latest transcript
  decision is carried across the move as Start new run (`reprocess`) carries one
  to a new run (`human_field_carry`): `workflow.move_carries` makes each carry as
  `human_field_carry.prepare` makes a new run's, from that module's own parts,
  which are unchanged (its source digest is pinned on native research jobs,
  `human_field_carry.contract_pin`). The carry's transition is the move's audit
  event, a `reprocess` of the run into itself (its source and target run are the
  run; the app's history shows it as "Requested reprocessing", by the worker,
  with the reason "Moved to the current reading process when reopened. Fields a
  person decided were kept."), since `human_field_carry.verify` proves a
  transition from a reprocess event and the server's save audit of the save that
  holds it; the carries are read from the record as saved. `parse` keeps the
  field, field research never researches or changes it, and the lookup leaves a
  carried taxon as the person saved it. A field a new run already carries stays
  carried as it is.
- A field decision saved before the run's latest transcript decision is replaced
  by the re-parse that edit started, as on any run, and is not carried. A person's
  transcript decision on a moved run ends the move's carries in the same way
  (`workflow.end_move_carries`, called by the edit in `application/api.py`): each
  carried field goes back to the value the person saved until the re-parse
  replaces it, and the carry's manifest entry and evidence go. A carry Start new
  run made is not ended so: on main too, a transcript edit on such a run blocks it
  (`preserved_human_field_provenance_unavailable`), which this change leaves as it
  is.
- When the record's audit has no field decision after the run's own latest
  transcript decision, the move has nothing to carry and reads no proofs unless
  the run already holds a carry (`workflow._field_decided_since_edit`; a transcript
  decision of another run, such as one a history restore put aside, does not
  count). A field decision the move must carry and the record cannot prove (the
  synthetic app's local repository holds no save audits; a proof read that fails;
  a record whose proofs the proof reader cannot read within its bound,
  `storage.REVIEW_PROOF_READS`, about 24 review decisions), or that the run no
  longer holds as it was saved, blocks the run
  (`preserved_human_field_provenance_unavailable`) with the person's values kept:
  unmoved when the move cannot read the proofs, or moved, before or after
  `adjudicate`, when a later step's check of the carries cannot, the record
  having grown. A resume tries again. A transcript edit is the way out: it
  replaces those decisions, as on any run; on a moved run before `adjudicate`,
  which holds no machine transcript, the edit gives the label its transcript
  (`application/api.py`, kind transcription).
- Research-candidate selections (`human_review_field_locks`) are not carried; as
  Start new run refuses to drop them, the move blocks the run unmoved. A
  transcript edit drops them first (`application/api.py`, kind transcription),
  and the run then moves.
- Authority and taxonomy selections (`review_authority_resolution`,
  `review_taxonomy_resolution`) are dropped by any reopen, as Start new run drops
  them: the field is looked up or researched again.
- An approval (`review_approve`) goes: the fields are settled again, so the record
  waits for a person's approval again (field research marks a carried field
  `preserved_human_decision:<field>` until then). There is no reject decision.
- A location reassessment the run was queued for goes, since every field is
  researched again; a person's location decisions are carried as above.
- Coverage (`review_coverage`), a capability deferral, reading metadata and a
  reconcile stay: the move does not touch them. A regions decision, a
  classification and Start new run make a new run, which records `units`.

A finalized, paused, cancelled or blocked run steps nowhere and is not moved,
and an evidence-pilot run, whose lane runs no first pass, is never moved. Every
revision the move and the steps after it save passes the integrity check below:
the move keeps a person's transcripts and drops the machine ones `adjudicate`
makes again, and a label whose text a person wrote gets no units from its
readings. Tests: `tests/test_old_path_migration.py`, on a finalized run recorded
in the shape the old path stored one (its module docstring says which), in the
synthetic app; and `tests/test_old_path_migration_carry.py`, the carries, on the
named repository over synthetic proof rows (`tests/test_human_field_carry_api.py`'s).

**Recorded** on the region's `Transcript` (DATA_CONTRACT 4.2): `decision_kind`
`first_pass`, `selected_observation_id` none, `text` none, `first_pass_call`
(the call's provenance), `reason` (the rationale), `differences` (each with
every reading's span and the verdict `uncertain`), and `handoffs`, one per
reading, each a `raw_reading`; `resolved` is false. A region whose readings are
all identical keeps the rule it had (the `adjudicate` step in `workflow.py`):
`decision_kind` `identical_readings`, the first reading as the
`decided_transcript` when the region resolves, and its first pass's call
recorded beside it. The label's units are kept on the run
(`Run.reading_units`). The disagreement score and the alignment fields of stage
5 are unchanged for two readings. With more, every pair is aligned in route
order: the alignment fields report the least-agreeing pair, a pair that cannot
be measured leaves the region unmeasured, and `comparisons` keeps every pair
(`reading_evidence.label_comparison`). The run keeps each region's decision in
`first_pass_decisions`. Synthetic runs use a fixture
(`first_pass.synthetic_units`) whose units are the alignment's; its call names
the input the readers saw.

**Checked at finalize** (the steward's reviews of #98). The evidence check
(`integrity.py`) verifies each first-pass call's raw responses, region and input
(the region's crop, and the bytes at `input_crop_ref`). A machine transcript,
one no reviewer's decision has changed, must have text that is none or one of
its region's readings, verbatim, and none when a machine kind selected nothing.
A machine-selected reading must be one of the region's readings, with `text` its
literal. On a run of the units path every decision names no reading with each
verdict `uncertain`, a region with a decision is recorded as `first_pass` or
`identical_readings` with that decision's call, each label's units pass
`reading_units.problems` against its text source (a person's transcript, keyed
`person`, else its readings), and once `adjudicate` has run every region whose
readings hold text has units. A record the old first pass wrote keeps that
path's checks: a region it holds a decision for is recorded as `first_pass`,
with the pick and call that decision records, and a pick G19 allows
(`first_pass.g19_pick`). The records already written load, show in history and
review, and pass this check (the 181 records of two stored runs' states, checked
for WP 1.8).

**The extraction call is the organiser** (owner, 2026-10-03, relayed by the
coordinator, replacing the earlier rule that this call received the decided text
alone): "maybe the LLM that looks at the raw transcript can organize the data into
field value pairs and share it with the harness along with the transcript.
Because if the data is kinda spread out on different labels it becomes a little
chaotic. taxa can be on multiple else. So the first agent LLM that interfaces with
raw VLM transcripts can do this. The reason raw transcript is important is
because LLM can make mistakes and invent stuff so evidence is always necessary."
The call (`harness.extract_with_agent`, still one text-only call per specimen on
the profile's first reader route) receives every non-empty reading of every
region, named 1A, 1B, 2A ... as the stage-7 harness names them
(`field_harness.labelled`): a resolved transcript's text as the decided
transcript, every other reading as a raw reading, and every reading of a region
with no decided transcript as a raw reading. It does not receive the first-pass
notes, differences or call. It returns candidates, several per field when the
labels or the readers differ or repeat, each naming the one reading it quotes with
a short quote and the literal. `harness.apply_candidates` keeps a candidate only
when the quote is an exact substring of that reading and the literal an exact
substring of the quote, runs the extraction guard on that reading's text, computes
every offset itself and stores one evidence row per candidate; the stored shape
is in `application/organiser.py`. A field's value is settled as
`field_resolution.Resolver` settles a field no tool checks (G19, G27, G32), whatever
the order of the model's answer: a label with a decided transcript has the decided
reading's literal (the other reader's differing literal does not contest it); a label
with no decided transcript has a value only when every one of its readings states the
same literal, so a reader that does not state the field, or readers that differ, leave
it AMBIGUOUS with no literal (none is chosen); labels that all have a value and agree
leave the field SUPPORTED, any other mix of labels AMBIGUOUS with no literal. Every
verified candidate's row stays cited by the field, in every state, for the harness to
check against the raw readings; a candidate quoted from the other reader's reading of
a decided label is evidence beside the value, never the value. The first version of
the organiser did not follow the Resolver on a label with no decided transcript (one
reader's literal was a value; readers that differed gave the first in the model's
order); `tests/test_organiser.py` now runs the Resolver and `apply_candidates` on every
combination of one and two labels and compares. A cut-off answer is still not handled
(the legacy extraction call has no cap handler: it blocks the run as
`external_outcome_unknown`, as section 3 says), and the answer grows with the readings:
about 185 output tokens per reading on average and 297 at most in the replay against the
4,096-token cap, so about seven labels (14 readings at the worst ratio, 22 at the average)
is where a cut-off becomes possible (INFERRED from the nine replayed specimens).

**Lane P hand-over and exact local settlement (source, 2026-10-04).** The
ordinary organiser's verified candidate rows retain a quote from each named
reader, including readers of labels the first pass did not decide. The research
request re-finds each candidate's unique literal span in that reading, presents
at most five candidates per field with an explicit truncation marker, and never
uses stored offsets to place a value. Its five simple literal fields may form
an assembly from a decided reading or unanimous raw readers. An explicit
collection-date or determination-date line may form a date assembly only when
every retained reader of one label quotes the same unambiguous date and no
competing event claim exists. A collection date may settle From and G44's
derived To; it never fills dateIdentified. An explicit Elevation/Elev./Altitude/Alt.
line may form one elevation assembly only for an exact single quantity with a
written metre or foot unit, unanimous readers and no competing measurement.
Ranges, unitless or approximate quantities, ambiguous date order, silent
readers, unreadable spans and collisions remain candidates for review. These
rules do not assign a field from the model's candidate alone.

The temporal and measurement specialists' v6 prompts call scoped local
`settle_temporal` and `settle_elevation` utilities on the accepted event and
assembly IDs. Those utilities return the exact validator-generated
`FieldResolution` objects, including G44/G41 derivations and native evidence
relations. Publication replays the utilities from the immutable request; a
changed relation, authority, value or assembly fails closed. They are local
computations, not outside source authority. Geography and taxonomy still need
their qualified lookups, and fields with no qualified assembly or source remain
unresolved under the pinned missing-policy rule.

## 5. The Hugging Face routes for the first pass and the harness (T1)

G7 runs the first pass and the harness on Hugging Face models through the
existing gateway. Two routes are registered. S4 recommended them in its T1
report to the coordinator at 22:48Z on 2026-09-23, and the coordinator approved
them on that report's figures (its message to S4 at 22:52:14Z;
coordinator.md:58). The first-pass table below recomputes those figures from the
same saved calls (2026-09-25): its seconds are medians, where the report's were
mostly means, and it adds MiniMax-M3's second run, which finished after the
report. Neither pick changes.

| Route | Model | Provider | Input | Use |
|---|---|---|---|---|
| `first-pass-glm` | `zai-org/GLM-5.3-Flash` | `novita`, sent `reasoning_effort: medium` | text, image | the first pass (sections 3 and 4) |
| `harness-deepseek` | `deepseek-ai/DeepSeek-V4.1-Flash` | `deepinfra` | text | the harness; provisional until the acceptance lab re-measures it with the real harness and G29's prompt |

The harness uses DeepInfra, which the `handwriting-muse` reader already uses,
and the first pass uses Novita, which the `handwriting-qwen` reader already
uses, so no new provider enters the data-policy review; neither shares a
model family with a reader. The first pass moved from DeepInfra to Novita on
2026-10-12: DeepInfra refused 22 of 29 live first-pass calls on 2026-10-11 and
2026-10-12 (16 HTTP 429, 6 HTTP 503, each within a second), and a probe of 8
image calls with a forced tool answer got 8 of 8 from Novita, 4 of 8 from
DeepInfra, at the same listed price.
They are a separate stage route set: the reader routes stay the gateway's
initial set, which the pilot launch, its stage list and the release check
compare a profile's readers against; the gateway resolves either set.

**Pinned by model id and provider**, as the readers are. The approval message
said "Pin both routes (provider and model revision) as the readers are pinned";
the coordinator's ruling at 19:21Z on 2026-09-25 (option (a),
coordinator.md:456) corrected "provider and model revision" to "model id and
provider", on S4's finding that Hugging Face routed inference exposes no model
revision. The router's `/v1/models` entries in S4's T1 catalog snapshots
(2026-09-23) give each model's id, owner, creation time and architecture and,
for each provider, its status, pricing, context length, latency, throughput and
tool and structured-output support, but no revision. A chat-completions
response, as `huggingface_hub` 1.18.0 parses it, has `id`, `created`, `model`,
`system_fingerprint`, `choices` and `usage`, and no revision either. Each reader
and first-pass call keeps its provider responses, and in them the response's
`model` (Pydantic AI's `model_name`), so a version string a provider puts there
is on the record without a new field. Pydantic AI 2.40 does not keep
`system_fingerprint`, and no field is added for it (the coordinator's ruling at
19:29Z, coordinator.md:458). The preflight checks each route is live with the
capabilities it needs.

**Each route in its role** (the steward's review of #107). A reader is pinned
from the initial reader set only, as on main, so a profile that names the
first-pass or the harness route as a reader fails the pin step. A reader call
blocks as `pinned_model_route_unavailable` unless its route is a
`handwriting_transcriber` with image input. (`transcribe_label_image`, a helper
with no caller that applied the same refusal to its own route, has been
removed.) The first-pass route is pinned only when it is registered as
`transcription_first_pass` with image input, and the first-pass call checks the
same before its request: any other route, the harness's text-only one or a
reader's included, blocks the step as `pinned_model_route_unavailable`.

**The paid smoke test** (`specimen-huggingface-preflight --live-route`) runs one
synthetic prompt under a reading's caps: 4,096 output tokens a response, two
requests (the answer and one output retry), and a stop once the run passes
16,000 tokens in all (Pydantic AI checks the total after each response). A route
that takes images needs the `--image` fixture and is sent it; a text-only route
is sent a synthetic sentence, never an image, and refuses `--image`.

**Together and Fireworks** (2026-10-18). The owner approved both providers,
in his words typed in the go-live coordinator session on 2026-10-18 and quoted
in the coordinator's brief for this change: "More reliable inference provider
like fireworks together also work" and "Hold. The let's just move to a reliable
provider if novita is a problem for now." Neither can serve these routes yet.
With the production token (Secret Manager `huggingface-runtime-token`, version
2, the one the runtime reads), every request to either was answered HTTP 402
with the router's body `{"error":"Pay-as-you go is not enabled for provider
together yet."}` (`fireworks-ai` the same): through `first_pass_direct` for
`zai-org/GLM-5.3-Flash`, through the reader's `_transcribe_direct` for
`meta-models/Muse-Glimmer-30B` (Together), and in one-token text calls. In the
same text calls Novita, DeepInfra, Baseten, `zai-org` and Featherless answered.
Hugging Face bills a routed request only for a provider integrated with its
pay-as-you-go billing; any other provider needs a custom provider key, set in
the account's Inference Providers settings, and is then billed by that
provider directly (https://huggingface.co/docs/inference-providers/pricing).
That needs a Together or Fireworks account, which only the owner can open.
With the key set, a route moves by changing its `provider` and by measuring its
request options on the new provider again, or clearing them: the options travel
with the route, `reasoning_effort` was measured on Novita only, and a provider
that refuses a field rejects every request (`model_request_rejected`). The repin
rule for runs in flight is below. Why the probe of 2026-10-12 got 8 of 8 from
Together is not confirmed (which token it used is not recorded). So:

- `first-pass-glm` stays on Novita, which has been reliable as a service since
  2026-10-12 (the only errors in its 141 chat spans to 2026-10-18 14:45 UTC
  are three HTTP 504 at the router's 120 s), and sends `reasoning_effort:
  medium` (below). Its two causes of failure in that time were reasoning that reached
  the output cap and a null pick written as text (section 3).
- `handwriting-muse` stays on DeepInfra. Together refuses it the same way;
  DeepInfra answered 4 of 4 real crops through `_transcribe_direct` in 3 to
  15 s. Of its 34 errors in Logfire from 2026-10-11 to 2026-10-18 (all at the
  reader's 60 s request timeout), 29 fell on 2026-10-12 and 5 on 2026-10-17;
  none of its 110 calls on 2026-10-18 failed. Moving a reader also strands
  runs in flight (below).

**The first pass's reasoning bound** (2026-10-18). Novita runs GLM-5.3-Flash
with its reasoning on and counts the reasoning as output tokens: from
2026-10-12 03:00 to 2026-10-18 14:45 UTC, 29 of the route's 141 chat spans
stopped at the 4,096-token cap with finish reason "length", and 26 of its 119
first-pass runs ended with no answer. DeepInfra, on which the route was chosen
(below), runs it with little reasoning: its 13 first-pass chat spans from
2026-10-05 to 2026-10-11 used at most 440 output tokens, and its first passes in
the probe below a median of 254. In one-call text tests on Novita,
`thinking: {"type": "disabled"}`, `enable_thinking: false`,
`chat_template_kwargs.enable_thinking: false` and `reasoning_effort: "none"`
left 68 to 145 reasoning tokens, where the default used 52 to 106;
`reasoning_effort: "low"` used 0 to 19, and "minimal" 6. The
probe then ran the first pass itself, `first_pass_direct` with only the route's
provider and request option overridden, on 12 real labels of 9 recorded runs
(the label crops and readings of saved run graphs, read only; d10333ff's label
3 among them, whose first pass Novita cut off at the cap on 2026-10-17). The
"null rule" column re-reads each recorded malformed answer as section 3 now
reads it; for the first 12 calls of the default and "low" arms the answers
were not recorded, so those are unknown.

| Provider and option | Calls | Answers | At the cap | Malformed | Answers with the null rule | Median s | 90th percentile s | Median output tokens | USD per call |
|---|---|---|---|---|---|---|---|---|---|
| Together, Fireworks | 1 each | 0 (HTTP 402) | | | | 0.3 | | | 0 |
| Novita, default | 22 | 10 | 6 | 6 | 12, 3 unknown | 52.1 | 106.9 | 1,981 | 0.00146 |
| Novita, `reasoning_effort: medium` | 24 | 16 | 0 | 8 | 22 | 19.9 | 42.1 | 567 | 0.00059 |
| Novita, `reasoning_effort: low` | 37 | 24 | 0 | 13 | 32, 5 unknown | 13.3 | 24.9 | 318 | 0.00040 |
| DeepInfra, default | 12 | 12 | 0 | 0 | 12 | 4.2 | 5.1 | 254 | 0.00029 |
| Novita, "low", with the null rule (commit `d729ff10`) | 12 | 12 | 0 | 0 | 12 | 13.2 | 17.4 | 294 | 0.00031 |

Both "low" and "medium" ended the cap stops; with the null rule every recorded
"low" answer and 22 of 24 "medium" answers were usable. That probe did not score
the picks. The review of PR #382 asked for that before relying on "low": on
19f0f1f6, "low" twice picked "Chelotonic" over the reading with "[unreadable]",
and a pick whose verdicts err the same way passes G19 and becomes the decided
transcript.

**The picks, scored** (2026-10-18). A second probe ran `first_pass_direct` on
the branch's code (the null rule in place), on Novita, with the request option
the only difference between arms. Its labels: the eight pilot left labels whose
differences S4's scoring of the T1 measurement covers (below), with those crops
and readings, scored against S4's reading of the full-resolution crops, the
reference that measurement used; and the four pilot labels among the 12
above (9cc24b07 is subject 105526330's barcode label, 01b79931 subject
105526321's, e98a924c subject 105526322's, cb903c0e subject 105526325's right
label), scored against S8's reading of the slides
(`~/specimen-golive/research/S8-pilot-localities.md`) and S4's where they cover
the difference, each checked against the crop. On cb903c0e the crop reads
"Mckimley", which S8's table gives as "McKinley", so the reader who wrote "m"
is right there. No human-checked transcript of these labels exists; both
references are earlier sessions' readings of the images. A pick is right when
the reference supports that reader at every difference that is more than
capitalization, as G19 asks; where neither reader is right, no pick is right,
and a call "ends right" when it picks a right reader or, where none is right,
picks none. S4's own pick rule for T1 was looser (it accepted Muse on 105526323
and 105526330 and any pick on 105526321); under it one more "medium" pick is
right (35 of 45), "low"'s are unchanged, and the choice below stands. "Low" and "medium" ran six times on each of the 12 labels
("medium" once more, a smoke call, on 105526329), the default three times. Six
labels where one reader wrote "[unreadable]" (19f0f1f6, d10333ff's label 3,
two of 2c6ef7b0, ebfc6171, f9d55015) have no reference; each arm ran three
times on each, to count how often it picked the reader whose text stands where
the other wrote "[unreadable]".

| Novita, option | Calls on scored labels | Right picks | Wrong picks | Missed picks | Right with no pick | No answer (cap) | Pick precision | Calls ending right | Fluent-trap verdicts right | Text picked over "[unreadable]" | Median s | 90th percentile s | Median output tokens | USD per call |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| default | 36 | 10 | 3 | 7 | 9 | 7 | 10 of 13 | 19 of 36 | 5 of 6 | 2 of 7 | 48.8 | 100.7 | 3,033 | 0.00162 |
| `medium` | 73 | 34 | 11 | 6 | 22 | 0 | 34 of 45 | 56 of 73 | 16 of 19 | 2 of 18 | 15.8 | 33.6 | 555 | 0.00055 |
| `low` | 72 | 29 | 10 | 11 | 22 | 0 | 29 of 39 | 51 of 72 | 16 of 18 | 4 of 18 | 11.3 | 19.2 | 302 | 0.00038 |

The fluent traps are the two "Chimaltenago" labels (one reader wrote the
correct spelling the label lacks) and cb903c0e's "Mckimley". Seconds, tokens
and cost are over every call of the arm, the "[unreadable]" labels included;
the default stopped at the cap in 18 of its 54 calls, "medium" and "low" in
none of 91 and 90, and no answer of any arm was malformed. "Medium" is the
setting kept: its picks were right as often as "low"'s (76% against 74%), it
left fewer labels undecided that a reader had right (6 against 11), so more
calls ended right (77% against 71%), and it picked text over "[unreadable]"
half as often. Its wrong picks match "low"'s (11 of 73 against 10 of 72); the
difference on every measure is within a few picks. The default's picks were as
precise (10 of 13), but a fifth of its calls on these labels had no answer and
it left more labels undecided that a reader had right. Cost and latency
decided nothing. Every setting still makes wrong picks, about one call in seven
on these labels with "medium" or "low". Most are on three labels: e98a924c (the
reading without the foot mark and the side code), 01b79931 (a slide code) and
105526323 ("+" or the female sign where the label has "&"). "Medium" also picked
the fluent reading of a trap three times (cb903c0e's "Mckinley" once, and
"Chimaltenango" on 105526329 and on 105526330), "low" twice (cb903c0e once,
105526329 once). No answered call of the second probe picked 19f0f1f6's
"Chelotonic"; all seven picked no reader there. On d10333ff's label 3,
"medium" twice and "low" once picked the reading ending "det 2051", where the
print reads 2021. DeepInfra answered fastest and cleanly on the day, but it
refused 22 of 29 live calls a week earlier, and the route stays on the
provider that has been up. The option is a route field
(`HuggingFaceInferenceRoute.request_options`), sent in every request through
Pydantic AI's `extra_body` and recorded in each first-pass call's `parameters`.
Tests: `tests/test_first_pass_reasoning_bound.py`. The harness's gateway counts
a route's options as part of the settings each request must carry
(`research_harness/gateway.py`, `tests/test_harness_route_options.py`), so an
option on `harness-deepseek` would not block its requests; it has none.

**The first pass's second provider (2026-12-04).** Baseten refused first passes
with HTTP 429 in bursts on 2026-12-04 (the run of 223 collection photos, and 2
of 3 probe calls the same day). `first-pass-glm` therefore names a second
provider of the same model, `together`, at the same list price that day (USD
0.15 and 0.50 per million tokens), so the route's one price row holds for both.
Hugging Face never chooses between them: section 3, Failures, says when a run
sends an attempt to the second one. It is sent the route's request options and
the first pass's own (`reasoning_effort`, `temperature`). Probed on 2026-12-04
by the collections program's coordinator session with a local development
token, not the runtime's: `zai-org/GLM-5.3-Flash:together` on the router, with
an image, a forced tool call, `reasoning_effort: "low"` and `temperature: 0`,
answered HTTP 200 with a valid tool answer 3 times of 3, and 152 first passes
in that session's measurement runs the same day met no 402 and no rate limit.
Every answer carried `x-inference-provider: openrouter`. Not established: that
Together answers the production runtime's token, which no agent reads (on
2026-10-18 it was answered HTTP 402 there, above), and how Together's answers
score against the reference readings. How the first is learned: the first
production first pass a rate limit sends there writes a cost row with
`served_by: together`; if the token may not use it, the worker's log shows
`code=first_pass_fallback_http_402 provider=together` for that attempt, and
the label's next attempt goes back to the route's provider. So an unusable
second provider costs a rate-limited label one of its attempts and never
blocks a run. The NVIDIA option's first-pass route names no second provider.

**Runs started before a route changes.** A request option is not part of a
run's pin (`dependencies.routes` keeps model id and provider), so a run started
before this change sends `reasoning_effort: medium` at its next first pass, and
that call records it; nothing blocks. A move of `first-pass-glm` to another
provider of the same model (Together, once its key is set) is carried by the
existing repin rule (`first-pass-same-model-provider-repin-v1`): an ordinary
first pass pinned to the old provider is repinned before it is sent, and one
already blocked as `pinned_model_route_unavailable` is repinned by the drain's
recovery (`tests/test_first_pass_stuck_recovery.py`); the evidence pilot's
runs are excluded. A reader has no such rule: a run whose `handwriting-muse`
pin names the old provider blocks its reading as
`pinned_model_route_unavailable`, and its `parse` refuses with
`pinned_model_route_changed_requires_new_run`, so moving a reader's provider
needs every run not yet past `parse` reprocessed.

**How they were chosen.** The ten pilot slides, cropped by hand to their left
label, were read by both readers (19 of 20 readings; 9 labels disagree). Each
candidate ran the first pass as section 3 specifies (the managed prompt
unchanged, readers shown as A and B with the order alternating). Its verdicts
were scored against S4's full-resolution reading of the crops: 11 material
disagreements, 1 ambiguous span, 2 fluent traps (the label's "Chimaltenago",
which one reader corrected to "Chimaltenango") and 7 capitalization-only
differences. Candidates were ranked by the fewest confidently wrong verdicts
(S4's criterion, which the coordinator agreed), then by the coordinator's
tie-breaks (its message to S4 at 21:45:54Z on 2026-09-23): the fewest failed
traps, then the most correct. The table follows that order on each candidate's
first run. GLM, MiniMax and DeepSeek ran a second time, with the reader order
flipped. Median seconds are over a candidate's valid calls, leaving out calls
that waited on retries after an HTTP 402 (payment required), nine in the table,
seven of them in DeepSeek's first run; USD per call is the mean over its valid
calls.

| First-pass candidate (DeepInfra) | Valid answers | Confidently wrong | Traps failed | Correct | Abstained | Median seconds | USD per call |
|---|---|---|---|---|---|---|---|
| GLM-5.3-Flash | 16 of 16 | 2 and 2 | 0 and 0 | 6 and 6 | 3 and 3 | 11 | 0.00029 |
| Qwen3.5-397B-A17B | 6 of 8 (2 timed out at the router's 120 s) | 2 | 0 of 1 | 5 | 1 | 22 | 0.0057 |
| MiniMax-M3 | 16 of 16 | 3 and 6 | 0 and 2 | 4 and 4 | 4 and 1 | 25 | 0.0018 |
| DeepSeek-V4.1-Flash | 16 of 16 | 3 and 4 | 2 and 1 | 6 and 5 | 2 and 2 | 4 | 0.00040 |
| Qwen3-VL-235B-A22B | 8 of 8 | 6 | 1 | 3 | 2 | 8 | 0.00035 |

Gemma-4-31B produced valid output once in eight calls; Kimi-K2.6 and Inkling
timed out at the router's 120 s limit on every call, which production would
record as an unknown outcome. GLM's two confident errors ("la" for "1a" and
"a" for "2") are in slide-preparation codes, not in fields.

The harness candidates, each served by DeepInfra, ran four real scenarios with
typed tools (live GBIF, a geography tool answering `authentication_error`, a
date parser and a catalog validator), one of them the decided taxon "Epipocous"
with "Epipsocus" as the raw fallback. DeepSeek-V4.1-Flash completed all four,
got all 9 key field literals right, never looped, and took 16 s and USD 0.0017
per run; its misses (three literals joined across label lines, one slide code
taken as a date) are the kinds the harness's deterministic checks turn into
unresolved fields (HAR-019). GLM-5.3-Flash took slide codes as dates three
times; Qwen3-VL-235B was slowest (71 s) and looped once; DeepSeek-V4-Flash-0731
looped to the request limit once; Gemma-4-31B failed every run.

The measurement spent USD 0.106 of the program's USD 25 (G9): readers 0.016,
first pass 0.068, harness probe 0.021.

## 6. The harness's tools, and the taxonomy tool (stage 7, part 1)

HAR-007, HAR-008, HAR-009, HAR-010; owner decisions G23, G25, G26, G28 and G35.
A profile maps each field to tool ids (S3's `CollectionProfile.field_tools`);
the slide pilot maps `taxon` to `taxonomy_verifier`, the five locality fields to
`geography_lookup`, `fmnh_ins_number` to `catalog_number_validator` and the
three date fields to `date_parser`. Every other field is transcribed as seen.

**Every tool** answers with a `ToolResult` (`application/harness_tools.py`):
exactly one HAR-008 outcome, the candidates behind it, and one `SourceCall` per
provider request with the query, the retrieval time, the outcome, the attempt,
the source's licence, the stored response and its digest, and on failure
`retry_after` and a sanitized error. The harness records one S5 `ToolCall` row
per source call. A rate limit, a timeout or a provider error is retried inside
the tool with backoff and jitter, never sooner than the provider's
`Retry-After` (an HTTP-date is rounded up to the next second) and at most three
attempts, every attempt recorded (HAR-009); a `Retry-After` longer than a step
may wait ends the retries at once. No tool writes a field. The types keep G26:
a Google place candidate carries a place ID and no name or components, and a
georeference candidate names at least one source, none of them Google (G35's
openly licensed sources only). A Google source call's stored record is the
tool's own (place ID, outcome and response fingerprint), never Google's body:
that is S4's stated rule for the Google tool (#113), not a type check.

**`taxonomy_verifier`** (`application/taxonomy_tool.py`). The query is the
scientific name the literal writes, read from its leading words. The reader
fails closed (the steward's review of round 3): a word it does not take marks
the name read only in part. It sends only the words it reads as the name, and
each of its lists holds only the words it lists, so what syntax cannot settle
(below) bounds what it keeps out. This is S4's reading of PLAN 4.8 and
`GBIF.md` 109, as the steward's reviews of rounds 1 to 4 tightened it:
- **First** the text is normalized to NFC, and format characters (zero-width
  spaces, soft hyphens and the like) are dropped.
- **The name**: a title-case genus; optionally a parenthesized subgenus, written
  out or abbreviated ("(Pyrobombus)", "(P.)"); epithets in lower case, with any
  accents and inner hyphens ("impatiëns", "c-album"), or an old capitalized
  epithet with a patronym's or a place's ending ("Smithi", "Canadensis") that
  does not begin an author-year authorship ("Rossi, 1790" is an author); and a
  subspecies or variety marker with its epithet ("ssp.", "var."). Trailing
  punctuation is not part of a word. A word ending in a comma, a semicolon, a
  colon or a period is the name's last: only an authorship or a word that ends
  the name may follow it, and any other word marks the name read only in part
  ("Bombus impatiens, Davao").
- **Qualifiers** (the coordinator's reading of G25 and G28 at 01:11Z on
  2026-09-26, coordinator.md:504, with its confirmation of 03:31Z,
  coordinator.md:531). A qualifier right after the genus ("sp. 1", "cf.",
  "aff.", "nr.") makes a genus-level identification: the genus is asked and may
  clear, and the species is never asked. A qualifier before the genus, or a
  question mark on it, leaves the genus in doubt: nothing is sent, and the name
  goes to review as ambiguous ("cf. Bombus impatiens", "Near Davao 1946",
  "Bombus? impatiens").
- **Words that end the name**: nothing after them is read, and the name is not
  marked unless an epithet-shaped word follows (below). They are the words the
  reader lists, and no others:
  - person clauses, by the markers listed in English, Spanish, Latin, French
    and German, abbreviated or spelled out ("det.", "coll.", "determinado",
    "colectado", "determinavit", "lgt.", "vid.", "teste", "dét.", "Sammler"),
    which cut the literal where they stand;
  - the prepositions listed as ends ("in", "en", "por", "prope", "bei", "with"),
    and the particles of an author's name ("de", "van", "du", "la"), which may
    still begin one;
  - the sex, life-stage, type-status and nomenclatural words listed ("female",
    "fem.", "juv.", "imago", "paratype", "alotipo", "nov.");
  - the months listed, in full or abbreviated, in English and Spanish ("June",
    "Aug.", "julio"), and the Roman months I to XII but V and X;
  - a number or a written date ("1946", "13-5-48", "12.v.1948"), and sex signs
    ("♀").
- **An epithet-shaped word after an end word marks the name** (the steward's
  review of round 4), since it may be the name's own: "Coccinella 7 punctata",
  "Bombus ♀ impatiens" and "Xus yus de zus" go to review. A qualifier right
  after the genus is the exception above.
- **Words that change the taxon mark the name** (the steward's review of round
  4): a group, a complex or an aggregate ("group", "gr.", "grupo", "complex",
  "complejo", "agg."), a concept ("sensu", "auct."), and "et" joining two
  names. So "Formica rufa group", "Bombus impatiens auct. nec Cresson" and
  "Bombus impatiens et fervidus" go to review and never clear as the species.
  A "V" or "v." standing alone may be "var.", so it marks the name too
  ("Carabus auratus v. lotharingus").
- **Other listed words mark the name.** The reader also lists other
  prepositions, articles and conjunctions in those languages ("sur", "auf",
  "bajo", "sub", "the", "und"). It never reads one as an epithet, and the name
  does not end on one, so the name is read only in part and nothing after it is
  sent ("Epipsocus bajo corteza, Petén 1987").
- **Authorship**, only in the author-year form and bounded: one to four authors
  (title-case surnames, never a listed month or a Roman month, with particles
  such as "de" and initials such as "F."), joined by "&", "et" or a comma, then
  a year, in parentheses or not ("Linnaeus, 1758", "(de Geer, 1775)", "Smith &
  Jones, 1901"). A joiner needs an author after it, so "Smith & 1900" is no
  authorship (S4's grammar).
- **Place text is never sent** (PLAN 4.8: "The taxonomy tools send the taxon
  name, never place text"). The place text is the reading's place-field
  literals and unassigned locality text, compared as PLAN 4.8 folds them (case,
  diacritics and punctuation set aside), word by word and as whole literals.
  - **It leaves the authorship** (the coordinator's ruling of 02:07Z on
    2026-09-26, coordinator.md:515). Before a taxonomy request is built, every
    token of the authorship that shares a folded word with the place text is
    dropped, and the name is read again until its authorship holds none; what
    remains is sent or refused by the rules above. So "Epipsocus Davao,
    Mindanao 1946", with "Davao" and "Mindanao" in the place text, is asked as
    "Epipsocus", and "Epipsocus corteza, Petén 1987", with "Petén", as
    "Epipsocus corteza": neither pin's request carries a place word. A real
    author who shares a word with the place text loses it ("Xus yus Davao,
    1900" is asked as "Xus yus"): a weaker match, which the ruling accepts as
    failing safely. A drop that changes the genus, subgenus, epithets or rank
    marks the name, which is asked as first read without its authorship
    ("Carabus Smithi Lewis, 1900", with "Lewis County", is asked as "Carabus
    Smithi"; the steward's review of round 4).
  - **A name part equal to it is withheld** (the coordinator's ruling of 03:24Z
    on 2026-09-26, coordinator.md:527, word by word as confirmed at 03:31Z,
    coordinator.md:530). A genus, subgenus or epithet whose folded form equals
    a folded word of the place text, or a whole folded literal, is not sent:
    the name is asked only up to it, marked, and goes to review as ambiguous.
    So with "Davao" or "Davao City" in the place text, "Epipsocus davao 1946"
    and "Epipsocus (Davao) 1946" are asked as "Epipsocus", and "Davao" alone
    sends nothing. A Latinized epithet is still asked ("Epipsocus
    davaoensis"). The stated cost: a real name part equal to a place word of
    the same reading goes to review too.
  - The tool takes the place text from its caller, the harness, as a sequence
    of texts; a bare string is refused. The workflow's `lookup` step passes the
    literals of the run's place fields (`country`, `province_state`, `county`,
    `city`, `precise_location`); it holds no unassigned locality text, so there
    only those count.
- **Bounds**: only the first 40 words are read, a literal with a word over 64
  characters before any person clause writes no name, and authorship is at most
  four authors and 200 characters.
- **A name read only in part never succeeds.** Any other word after the name or
  its authorship marks it, and so do a hybrid sign ("×", "x", "X", "✕"), a
  marker the reader does not take ("ab.", "f.", "forma", "morph") and a marker
  without its epithet ("ssp. Zus"). The query is the name as far as it was
  read, without the rest, and the match can only be `ambiguous`: the result
  warns `taxonomy_name_partly_read`, and the lookup records why in
  `partly_read`: the word it could not read, "hybrid", or `place_word` for
  place text (a doubt on the genus records its qualifier or "?"). So
  "Coccinella 7-punctata", "Bombus impatiens?", "Bombus 'impatiens'", "Bombus
  impa-" at a line's end, "Bombus impatiens / fervidus", "Epipsocus Mt. Apo
  1946", "Apis mellifera L." (an author without a year) and "Epipsocus Hagen,
  1866 Davao" go to review, never clearing at genus or species.
- **What syntax cannot settle** (S4's reading): a word in a name's place reads
  as that part of the name, and a list holds only the words it lists.
  - A lone title-case word such as "Davao" or "Werner" reads as a genus. A
    lower-case word after the genus, such as "corteza", reads as an epithet
    unless a list holds it. A title-case word with a patronym's or a place's
    ending, such as "Hawaii" or "Suzuki", reads as a capitalized epithet, and
    "(Davao)" as a subgenus.
  - After a name, title-case words and a year in the author-year form read as
    authorship ("Genus Word Year": "Epipsocus Davao 1946", "Epipsocus Werner,
    1946", "Epipsocus Davao, Mindanao 1946").
  - A person-clause marker or a month the lists do not hold reads the same
    way. "Epipsocus collegit Werner 1946", "Epipsocus récolté Werner 1946",
    "Epipsocus recogido: Werner 1946", "Epipsocus bestimmt von Werner 1946" and
    "Epipsocus gesammelt von Werner 1946" read the marker as an epithet and the
    rest as authorship; "Epipsocus Juni 1946", "Juin", "Okt." and "Iunius" read
    as authorship.
  - Each is then sent as part of the name, except the reading's place text
    (above), so a place that text does not hold, or a person, can still go out.
    Nothing else is sent: the query holds only the name's parts, as far as they
    were read.

A literal that begins with no genus ("Sp. 30 ♀ Davao", "det. Mockford", "Coll.
F. G. Werner", "collected by Werner 1946") is `no_match` with no request. The
label's rank follows from the name: a genus alone is genus rank (G25), one
epithet a species, a subspecies or variety its own rank. The workflow's `lookup`
step goes through the same reading, so it sends no request for such text
either, and a species label never clears there at genus. A name with nothing it
may send (its genus in doubt, or place text) is `ambiguous` with no request; its
lookup stores a record of what was withheld and why, with its digest, so the
run's evidence check reads it like any other lookup and the name reaches review
(the steward's review of round 5).

GBIF species match v2 against the pinned COL XR checklist decides the outcome
(G23), under the coordinator's ruling that success is `GBIF.md` 126-130's (S4
brief 166-170; coordinator.md:19), as its rulings of 22:46Z on 2026-09-25
refine it for homonyms and correct it for exact synonyms, which the brief sent
to review (coordinator.md:476-478). GBIF is sent the name with its authorship
when written, `taxonRank`, kingdom Animalia and class Insecta from the profile,
and the checklist key (`GBIF.md` 107-114; PLAN 4.8).

- `success` (row 1, `GBIF.md` 126): an exact match whose usage is accepted, has
  a key, has the label's canonical name (`canonicalName`, compared exactly) at
  the label's rank, sits in class Insecta (the compatible classification, as
  the coordinator ruled at 22:46Z), and has no homonym conflict, for a name
  read in full.
- A *homonym conflict* (row 4, `GBIF.md` 129, as the coordinator ruled at
  22:46Z): another exact alternative with the same canonical name and other
  authorship, in class Insecta, whatever its status. Non-exact alternatives,
  alternatives outside the class, and a duplicate of the same name and
  authorship stay in the evidence but do not count. An exact alternative
  missing its class or its canonical name counts, and so does one whose
  authorship, like the usage's, is empty: nothing shows either is another name
  (the steward's review of round 2). The usage itself, by its key, never counts.
  The pilot's "Epipsocus sp. 1" goes to review under it: GBIF's answer lists
  "Epipsocus Badonnel, 1955" beside the accepted "Epipsocus Hagen, 1866".
- An *exact synonym* (row 2, `GBIF.md` 127, as the coordinator ruled at 22:46Z
  from G28 and G1) clears when its accepted usage passes row 1's test: the
  accepted usage GBIF returns, at the label's rank, in class Insecta, and no
  homonym conflict for the label's name (S4's reading of whose conflict
  counts). GBIF v2 gives the accepted usage no status, since it is the accepted
  name by definition, so a missing status counts as accepted and any other
  status sends the match to review (the coordinator's ruling of 23:58Z,
  coordinator.md:492). A pro parte synonym has several accepted usages, which
  `GBIF.md` 129 sends to review, so it never clears. The final value is the
  accepted name, the verbatim stays the label's spelling, and the synonym's
  status and the accepted usage are recorded. Otherwise it is `ambiguous`.
- `ambiguous`: a fuzzy or variant match (row 3), a higher-rank match (row 5), a
  homonym conflict, a usage that is not accepted, another canonical name or
  rank, a usage outside Insecta, an exact synonym that does not clear, and a
  name read only in part.
  `no_match`: GBIF matched nothing. A match type GBIF documents, VARIANT
  included, is never `malformed_response`.
- A body whose parts do not have the types GBIF documents is
  `malformed_response`, never an exception: a usage, an alternative or its
  diagnostics that is not an object; a usage without a name, or whose name is
  only whitespace; a name, canonical name or authorship over 500 characters,
  or with a control, format, surrogate, private-use, unassigned, line-separator
  or paragraph-separator character or a variation selector; a rank or status
  outside the values GBIF and ChecklistBank document; a key that is neither 1
  to 32 letters and digits nor an integer from 0 below 10^12; an alternative's
  match type outside GBIF's; a classification element that is not an object
  with such a name and rank; an object that gives a key twice; nesting deeper
  than 32 levels; or any string, key or value, that cannot be encoded, such as
  a lone surrogate. Each holds in the match body and in the index metadata the
  lookup stores, so every record the lookup keeps can be written (the
  steward's reviews of rounds 3 and 4).

Every GBIF candidate is a usage's documented fields alone (key, name,
canonical name, authorship, rank and status), with `scientificName` always
GBIF's own `name`, never a body's field or a usage nested inside one, so the
reviewer's existing `taxonomy_resolution` decision can select it and stores
GBIF's name. GBIF's usage,
accepted usage, classification and alternatives are kept as `GBIF.md` 134-160's
evidence contract lists them, the coordinator's reading of what may be stored;
G28 itself stores the label's spelling and GBIF's settled name. A lookup keeps
GBIF's usage, its accepted usage and at most its first 20 alternatives as
candidates, so the review step's proposals stay within their bound of 100; the
diagnostics keep every alternative (the steward's review of round 5).

Global Names Verifier (Catalogue of Life and GBIF Backbone sources) and the
Catalogue of Life match API are asked as well, each its own source call with its
licence (CC BY 4.0 for each source), and each is sent the canonical name only.
The Catalogue of Life is pinned to its release COL26.9 (dataset 316321, issued
2026-09-11), not the moving `3LR` alias (PRD 543). They never change the
outcome. When GBIF answered and one of them answers differently (success
against anything else) the result carries the warning
`taxonomy_source_disagreement:{source}`; when one is unavailable after its
retries, or answers a truncated or malformed body (which is not retried),
`taxonomy_support_unavailable:{source}`. An answer of a type its API does not
document is malformed, with the sanitized error `malformed_response`: GNV's
`matchType` outside its list, or a `bestResult` that is not an object or whose
`taxonomicStatus` is not a string; COL's `match` not a boolean, a `type` that
is not a string, or a `usage` that is not an object or whose `status` or
`name` is not a string. A body in an encoding the fetch cannot read is
malformed, with the sanitized error `unsupported_encoding`. Neither is
retried, and neither is a disagreement. BugGuide is not called.

**One deadline.** The tool has 60 seconds in all, half the default external
step timeout (S4's choice), and GBIF comes first: GBIF's attempts, and each
request's own timeout, fit inside it, and the supporting sources get only the
time left. A supporting source with less than 5 seconds left is not asked: its
source call records `timeout` with `tool_deadline`, and the result warns
`taxonomy_support_unavailable:{source}`.

## 7. The geography tool on Google (stage 7, part 2)

G10, G12, G26, G29. `geography_lookup` (`application/geography_tool.py`) is the
first version of the geography tool behind the interface of section 6; an
accepted S8 plan replaces this module, not the interface.

2026-10-03 (owner G-geo-1 to G-geo-3, quoted in PLAN 2.1): this section is
retired, and Google Maps leaves the harness permanently. The research harness's
geography specialist runs the historian prompt `specimen_geography-v2.txt`: it
interprets the label's verbatim locality with historical knowledge and asks the
GEOLocate validator (source `geolocate` in `research_harness/sources.py`) to
check each geography value it proposes. The validator sends one request per
lookup to GEOLocate's `glcwrap.aspx` (`fmt=json`, over HTTPS), with at least
3 s between GEOLocate request starts in one process, and captures the full
response as evidence (coordinator engineering calls of 2026-10-03). The matched point's coordinates are candidate metadata in
the tool result and the trace, not record fields (G39), and the research
thread card does not show them yet; no uncertainty radius is taken from
GEOLocate (D13). A GEOLocate candidate's `authority_id` is `geolocate:` and 16 hex digits of a digest of the match's name, admin unit and point (`sources.geolocate_authority_id`), so the id that `field_candidate.authorityId` and the record's fields carry holds no coordinates; the point stays in the tool result, in the candidate's evidence excerpt (which the public workspace's evidence list shows) and in the trace (coordinator ruling, 2026-10-03, applying G39). Whether the public evidence excerpt list may show the point is an open owner question. 2026-10-03 (coordinator engineering call, ruling 7, citing owner G6): a GEOLocate no_match or ambiguous outcome for a geography field is a scientific result, not an operational block; it reaches Needs human review with that field's GEOLocate receipts (`contracts.HumanQuestion`), the one exception to "human questions need exhausted sources". Every outage stays an operational block. `application/geography_tool.py` stays in the repository with
no production caller (only tests import it); the text below records it as
built.

**One call per reading** carries every locality literal of that reading. The
address is the reading's unassigned locality text when there is any, otherwise
its assigned literals from the most to the least precise field. The key comes
from `SPECIMEN_GOOGLE_MAPS_API_KEY`; a missing or rejected key is
`authentication_error`, an operational block (QUE-005). Retries follow section
6; an HTTP 401 or 403 is final at once. Every call's source is exactly
`google-maps-geocoding`, the string the data contract pins for Google (#88, rule
1.6). This address predates PLAN 4.8's single place filter, which #183 applies
to every request this tool builds; no profile names the harness route before
#183 merges (MERGE_ORDER 5e, confirmed by the coordinator on 2026-09-25).

**The mapping from Google's response to our outcomes is one function**,
`map_geocoding_response`, so that an owner decision changes only it. S8's D1 and
D14, pending when this was written, are decided since (G35 and G27;
GEOREFERENCING.md 555). One result without `partial_match` is `success`; a
partial match or several results is `ambiguous`; `ZERO_RESULTS` is `no_match`.
Per field, a success needs every literal of the field to equal, after folding
(case, accents, punctuation and label notations such as "Prov."), the name of an
address component at one of the field's levels, or a name the profile's aliases
give for it ("P.I." as the Philippines); otherwise that field is `no_match`. The
folding and the aliases are G29 applied to places: PLAN's G29 row makes it the
harness's principle to work through every reading a notation allows, "for dates
and for every other field", from the harness knowledge each subcollection's
profile carries.

**A near spelling** (G34, the owner's answer to S8's D15, 2026-09-24) can clear
a field no name matches, with the place ID and no name. It needs a single result
without `partial_match`, as any success does, and all three of G34's conditions:
(1) a component at the field's levels has a long name within one edit of the
folded literal, never a short name or code: "P.I." is not one letter off "PH",
and only the profile's alias confirms it; (2) it is the only such component; (3)
every other admin field of the reading, and at least one, matched by name or
alias. FMNH 105526330's "Chimaltenago" clears its department this way, because
Google's department is "Chimaltenango" and "GUAT." names its country. A live
check on 2026-09-24 found that Google answers that address with one result and
no partial match. The tool then warns `near_spelling:{field}`; the harness
records it as a warning finding, which never routes the record. The label's
spelling stays the verbatim (G27). Denali still clears nothing: no component
there is one edit from "Davao" or "P.I.".

**`precise_location` is verbatim locality text** (PRD 515). Its literal helps
form the address, but the tool reports no outcome and no place for it, so
nothing it returns can settle or replace it: the coordinator's ruling (b) at
00:08:24Z on 2026-09-24 took it out of the field outcomes, so that no stored
result can read as locality resolution. Where such a phrase actually is was
left to the owner's ruling on S8's D3 (the coordinator, 00:07Z on 2026-09-24).
G36 decided D3 for the places and itinerary entries S8 drafts, the places only
the museum's own records know: a curator confirms each one, and an unconfirmed
one never settles a field. A result for the wrong place settles no field either,
because each admin-level field is checked against its own literal, as ruling
(b) asked: Google puts "E. slope Mt. McKinley" at Denali, Alaska, where no
component is named "Davao" or "P.I.".

**What is kept** (G26, Google's terms): per request only the place ID, our
outcome and the sha256 of the full response. Google's names, address components
and coordinates are read in memory to compute the outcomes and are never
returned to the agent, stored, traced or logged. The key travels as a URL
parameter, the only form the Geocoding API accepts (a header key is refused,
checked 2026-09-23); a filter redacts it from the `httpx` log, and the lane must
not record raw request URLs in traces. An exception's text can quote the
request URL, and the key with it, so no exception leaves the request: a timeout
is `timeout`, any other `httpx` transport error is `provider_error`
(`geocoding_transport_error`), and every other failure, including the `httpx`
errors outside its `HTTPError` family such as `InvalidURL`, is `provider_error`
with the fixed code `geocoding_unexpected_error`.

## 8. The date and catalog-number validators (stage 7, part 3)

HAR-006; owner decisions G24 and G29, and the date rules the coordinator
approved at 21:49Z on 2026-09-23, which G24 revised for two-digit years at
22:07Z. Both tools are deterministic (`application/field_validators.py`), call
no provider and never change the literal; each answers only for a literal that
occurs in the reading it was copied from (otherwise `policy_blocked`,
`literal_not_in_source`).

**`date_parser`** returns every reading a date's notation allows, and the
harness settles which one the evidence supports (G29):

- Notations, a list S4 keeps and not a closed one (the owner's G29 answer: the
  harness works out "all possible cases"): a Roman-numeral month (I to XII,
  only when the profile's `date_rules.roman_numeral_months` is on; lowercase
  only between a day and a year joined by `.` or `-`, so `12 x 46` stays a
  possible measurement) with day and year, with day only, or with a year of
  four digits or of two after an apostrophe (`XI.'46`, pilot 327's date, is
  November 1946 under the century rule: G24 reads '46 as 1946, and G29 a Roman
  numeral in the month position as the month); day, Roman month, year
  (`12.VI.1946`); day, month name, year (`3 sept. '46`, `6-Sept-1946`); month
  name, day, year (`Sept. 3, 1946`); month name and year; a year alone; and a
  numeric date, which gives both the month-day and the day-month reading unless
  a component over 12 fixes the order.
  Added 2026-10-09 (tool version `date-parser-v2`; the rules are in
  FIELD_RESEARCH.md, "How dates are read"): month words of English, Spanish,
  French, German, Portuguese, Italian and Latin (`application/date_months.py`),
  ordinals (`3rd`, `1er`), a year written first (`1946.IX.14`, `1946-04-05`), a
  day and month with no year (`14.IX`), and ranges (`3-5.IX.1946`,
  `VIII-IX.46`, `3.IX-5.X.1946`), whose reading has the start in `iso` and the
  end in `end`. A reading's `order` names the notation rule that matched.
  Added 2026-10-10 (same tool version): a literal of more than one
  `str.splitlines()` line is `no_match` with `literal_spans_a_line_break` (NEL,
  U+2028, U+2029, VT and FF too, not only `\n` and `\r`); a Roman numeral is
  read only in ASCII letters (the dotless i, U+0131, is no `I`); two Roman
  months and a bare two-digit number all joined by hyphens (`III-V-46`) are
  `no_match` with `range_shaped_like_a_code`; and a range that states no year
  takes the year literal only when the caller passes `year_literal_decides`
  (field research), so other callers read ranges as before.
- A two-digit year becomes 19xx only under the profile's
  `date_rules.two_digit_year_century` (G24; `century_rule` records it); without
  the rule the year is missing. A bare number after a month is its day, or under
  the century rule also its year (`IV-25`: April 25, or April 1925). A year
  literal leaves both readings, which the six-specialist harness's pinned
  explicit-event rules (`research_harness/temporal_context.py`) still read, unless
  the caller passes `year_literal_decides` (field research does): `IV-25` beside
  `1948` is then April 25, 1948 only.
- Readings outside the calendar or outside 1750 to the current year are
  dropped (`invalid_calendar_date`, `implausible_year`); identical readings are
  one.
- A letter that matches a Roman numeral only under Unicode case rules, such as
  `İ` (U+0130), is no numeral, and the literal is no date (`no_match`).
- A slide-preparation code (`IV-29-68-4`, `10-6-78-1a`, four or more
  hyphen-joined parts whose first three are date-shaped), or a date-shaped part
  of one, is never a date (`slide_code`); any other part of a hyphen-joined
  token is not read either (`part_of_hyphenated_token`).
- Outcome: `success` for exactly one reading with a year, at the precision
  written (day, month or year; month and year is enough, G24); `ambiguous` for
  several readings (`several_readings`) or one without a year (`year_missing`,
  `century_unresolved`); `no_match` otherwise. A numeric date that leaves day
  against month open also says so (`day_month_order_ambiguous`, after
  `several_readings`). Each reading records the profile rules it used.

**`catalog_number_validator`**: an optional `FMNH INS` prefix (any spacing,
`-` or `#`, including a line break) and five to nine digits, nothing else; the
digits are the catalog number. Anything else is `no_match`.

## 9. Field resolution from recorded outcomes (stage 7, part 4)

G19, G20, G23, G24, G27, G28, G29, G32, G33; the data contract's section 4.3
(#88), with the multi-label shape agreed with S5.
`application/field_resolution.py` decides every field from the recorded
outcomes of its tool calls. The harness agent (the next part) proposes each
field's literal as each reading has it and makes the calls; it never decides a
field, and nothing here invents a value (HAR-019).

**What it reads.** Per region, the decided transcript (the reading the first
pass selected) and the raw readings: every reading when the first pass
selected none (G19), otherwise the unselected ones, for the fallback (G20). Per
field, each reading's literal, which must occur in that reading's text exactly;
any other literal is refused before anything is called, the raw readings' in
the fallback too. A field no reading has stays unknown, and nothing is called
for it.

**With a decided transcript,** its literal is the field's verbatim (G27).

- The field is looked up on that literal, and a `success` settles it.
- Otherwise each raw reading whose literal differs is looked up, one call per
  distinct literal. When the successes agree on one value, that value settles
  the field (G20): the verbatim stays the decided literal, and the confirmed
  reading appears only as the settled value's provenance, through its call, that
  call's evidence and the name the call settled (#88, 4.3).
- Raw successes that disagree leave the field `ambiguous` with
  `readings_conflict`. With no success, the field keeps the decided literal
  with the first lookup's state (`ambiguous`, or `unresolved` for any other
  outcome) and the reason `lookup_{outcome}`, and goes to review.

**Without one (G19),** literals identical in every reading are one lookup and
keep that literal, and every reading's literal is grounded as its own evidence,
so the provenance names each reader that agreed (#124, the single-label
agreement ruling). Differing literals are looked up once each. When the
successes agree on one value, the field clears with no single verbatim:
`verbatim_by_observation` keeps each reader's literal as captured, and
`settled_observation_ids` names the first confirmed reader (G27, G28).
Otherwise the field is `ambiguous` with `readings_conflict`, keeps every
literal and names no reader. Whenever `verbatim_by_observation` is set,
`literal`, `input_source` and the source ids stay empty, and
`input_source_by_observation` gives each reading's own input source.

**A field on several labels** (G32) is settled on each label separately, by
the rules above. It clears only when every label settled the same value: the
same place ID or GBIF usage, or for a field no tool checks the same text. It
then keeps each label's reading in `verbatim_by_observation`, even when the
texts are identical, and lists each label's settled reading in
`settled_observation_ids`: for a label its raw-reading fallback settled (G20),
the confirmed raw reading, while its decided verbatim stays in
`verbatim_by_observation`. Its `normalized` is the one text every label has
for a field no tool checks, and otherwise the first label's settled name.
Differing spellings of the one value record `spelling_disagreement`. Otherwise it is `ambiguous` with `labels_conflict` and
goes to review with each label's reading and only their literal evidence. A
label without the field does not count.

**Only `success` settles.** An operational outcome after retries (rate limit,
timeout, authentication, authorization, provider, malformed response, policy)
blocks the run as `harness_{tool}_{outcome}` (QUE-005). The field stays
`unresolved`, and no fallback call follows.

**The settled value** is `authority_id` (Google's place ID or GBIF's usage key),
`parsed` (a validator's verdict), `normalized`, and a date's `precision` and
`century_rule`. `normalized` is only the name the tool settled: GBIF's name for
a taxon; for a place, the reader's literal the lookup matched exactly, never a
Google name (G26, rule 1.6). Validators leave it empty. Two successes agree
when their `authority_id` and `parsed` are equal.

**Evidence and findings.**

- Every literal a field cites is recorded as `literal` evidence of its reading
  (source `field_harness`). Its record (the region, the reading and the
  excerpt) is stored, and the evidence carries its reference and SHA-256, so it
  projects like any other evidence (#88).
- `evidence_relations` has one entry per evidence id. Literals `support`; a
  success's evidence has the relation the tool reports: GBIF `decides`, Global
  Names Verifier and Catalogue of Life `support` or `contradict` (G23), and
  Google `supports` (rule 1.6). Only a success's evidence is linked.
- A tool's warnings (`taxonomy_source_disagreement:{source}`,
  `taxonomy_support_unavailable:{source}`) and `spelling_disagreement` go to
  `Run.findings` as warnings with their evidence, never to `Run.reasons`.
  `spelling_disagreement` is recorded when a value settles through the
  fallback (G20), or without a decided transcript when the readers' literals
  differ (S8's plan, #94 section 3.3); a decided literal that settles itself
  records none.

**Fields no tool checks** keep the decided literal, or the literal identical in
every reading, as transcribed (`supported`). Differing literals without a
decided transcript are `ambiguous` with `readings_conflict`. `precise_location`
is one of them: it stays verbatim locality text, never replaced or settled by a
geocoder result (PRD 515). Where such a phrase actually is was left to the
owner's ruling on S8's D3. G36 decided D3 for the places and itinerary entries
S8 drafts, the places only the museum's own records know: a curator confirms
each one, and an unconfirmed one never settles a field.

**A numeric date's order** (G29, G33) comes only from the dates in every
model's reading of the specimen, not only the decided transcript. A date with
exactly one reading and a day different from its month, such as 13-5-48, fixes
its order; 5-5-48 fixes none. When the specimen's dates fix exactly one order,
the reading of `4-5-48` in that order is the date. When they fix none, or
disagree, the date stays `ambiguous` with its readings as the candidates: a
misread can block a choice but never make one. A date that settles keeps the
precision its literal writes and the century rule it used (G24).

**Domain.** `FieldValue` gains `input_source`, `source_region_id`,
`source_observation_id`, `verbatim_by_observation`,
`input_source_by_observation`, `settled_observation_ids`, `evidence_relations`,
`precision` and `century_rule`; `Run` gains `findings: list[RunFinding]`, each
with `rule_id`, `rule_version`, `severity`, `field_key`, `reason_code` and
`evidence_ids`. All default to empty, so stored runs load unchanged.

## 10. The tool ledger: every harness request, recorded once (stage 7, part 5)

HAR-007, HAR-010; G23, G26; the data contract's sections 3.1, 4.3 and 4.4
(#88), with the call key agreed with S5. `application/harness_ledger.py` is the
only way the harness reaches a tool. It runs each distinct request once,
records it as the contract reads it, and turns its result into what one field
sees for section 9.

**Only the profile's four tools run.** They are `taxonomy_verifier`,
`geography_lookup`, `date_parser` and `catalog_number_validator`; any other
tool id is refused before anything is called (HAR-007). The implementations are
injected, so tests use fakes. A request is one tool, one reading and its
arguments; the same request again returns the recorded result and records
nothing new.

**A taxonomy request carries its reading's place text.** The caller gives the
reading's place text, and the ledger hands it to the taxonomy tool, which
sends none of it (PLAN 4.8, as the coordinator ruled at 02:07Z and 03:24Z on
2026-09-26). Keeping it in the request is S4's choice: the record's arguments
hold it, so a request with other place text is made anew, never answered from
the record of one made without it, and has its own call key. A bare text is
refused rather than split into letters. The final calls give each reading's
place-field literals; the agent's own check gives none yet.

**Records.** Each source-call attempt is one `ToolCallRecord` in
`Run.tool_calls`. A validator's call is one attempt with no source.

- Phase `lookup` for taxonomy and geography, `validate` for the validators
  (HAR-003).
- Call key `{phase}:{tool}:{source or "-"}:{input_source}:{region_id or
  "-"}:{observation_id or "-"}:{first 16 hex of the SHA-256 of the arguments'
  canonical JSON}:{attempt}`, so GBIF, Global Names Verifier and Catalogue of
  Life calls of one request never collide.
- No call key repeats. A ledger can start from the run's earlier records, as
  a same-run retry needs: they stay, and a repeated request numbers its
  attempts on from them. A tool answer whose attempts would repeat a key is
  refused whole.
- A call on the decided transcript names no reading; its region identifies the
  decision. A call on a raw reading names its observation.
- `field_keys` are the fields the request serves: one geography request serves
  every locality field of its reading.
- `result` is bounded: the sanitized error and Retry-After for a source call;
  GBIF's candidates (G28 allows its names); for Google, place IDs only (G26); a
  validator's verdict and warnings. Candidates and place IDs go only on the
  source's final attempt, the one that answered them.

**Evidence.** Each source's final call is one `Evidence` item, linked from its
record, and earlier attempts link none. A Google call that got no response (a
timeout, for example) has none; its record keeps the outcome (the data
contract's rule 1.6). A Google item's digest is the SHA-256 of Google's full
response, and its stored record keeps only the place ID, the outcome and
that SHA-256 (DATA_CONTRACT.md:79-81), so `verify_evidence` checks it through
the record: exactly those keys, naming the item's digest.

- Kind `lookup` for a source call and `validation` for a validator.
- A lookup's `locator` is set exactly when it succeeded: `place/{place id}`
  for Google, `usage/{key}` for GBIF, `name/{name}` for the supporting sources.
  Otherwise it is empty. A validator's evidence keeps its region, and stores
  its verdict as a record (the tool, the literal, the outcome, the parsed
  value and the warnings) with its reference and SHA-256, as literal evidence
  does, so that every evidence item has its stored record (agreed with S5 for
  #168).
- No Google name, component or coordinate reaches evidence, a record or a
  result: only the place ID, our outcome and the stored fingerprint (G26).
- GBIF's lookup is also kept for the queue decision's taxonomy gate.

**What a field sees** (`Called`, section 9). A field's outcome is its own
outcome in the result when the tool reports one, otherwise the call's.
Only a success names a value:

- Taxonomy: GBIF's usage key and name, with GBIF's evidence `decides`. Global
  Names Verifier's and Catalogue of Life's evidence `supports` unless that source
  disagreed with GBIF (G23), and a disagreement or an unavailable source is a
  warning finding with that source's evidence. A name read only in part
  (`taxonomy_name_partly_read`) names no source, so its warning cites the
  taxonomy tool's own record.
- Geography: the place ID, and as `normalized` the literal the lookup matched by
  name, with Google's evidence only `supporting` (rule 1.6). A near spelling
  (G34) gives the place ID alone, and its `near_spelling:{field}` warning
  becomes a finding with Google's evidence. The ledger refuses to settle a field
  the geography tool reports nothing for, `precise_location`.
- Dates: the single reading's date, precision and century rule (G24).
- Catalog number: its digits.

An operational outcome passes through unchanged, for section 9 to block on.
`Evidence.locator` becomes optional for the failed lookups.

## 11. The harness agent (stage 7, part 6)

G6, G7, G19, G20, G26, G30, G32, G33 and G40; HAR-007 and HAR-019. The owner's rule: "agentic harness takes the finally decided raw
transcript runs lookups (can rely on raw for a final check if LLM decided
transcript output fails, if both fail send to relevant queue)". G40 names the
job: "the harness is looking at everything transcribed for context, the system
prompt should factor in all possibilities and the agents search and try to
figure out what it could be". `application/field_harness.py` runs a Pydantic
AI agent on the profile's harness route (section 5). The agent proposes
literals and checks them with the tools. Field resolution (section 9) decides
every field from the ledger's records (section 10).

**What the agent reads** (G40): everything transcribed on the specimen, as
context for every field. That is each label's decided transcript and its raw
readings with the first pass's note on each (section 4), named by label and
reading (`1A`, `1B`, `2A`), never by model or route. It also reads the
profile's mandatory and optional fields, each with the tool it may use.

**Instructions** are given to the agent: the pinned managed prompt followed by
the harness knowledge the profile names (section 12).

**What it returns.** For every field, the literal exactly as each reading has
it, and for a date the year literal the same label states elsewhere. Code
validates the answer and returns one fault per problem for a retry: a field the
profile does not have, a reading it was not given, a literal that is not
character for character in its reading, or two literals for one field in one
reading.

**Tools.** Only the profile's tools, each run through the ledger:
- `verify_taxon`: GBIF's usage, name, rank and status (G28);
- `geocode`: a reading's locality literals together, returning the outcome and
  each field's outcome, never a Google name (G26);
- `parse_date`: every reading a date's notation allows;
- `check_catalog_number`.

Geography arguments are in field order, so the agent's check and the final
call on the same literals are one request. The agent's tool calls run one at a
time, even several in one response, so a repeated call is answered from the
ledger's record and the caps count exactly.

**Deciding.** After the agent answers, every field is resolved by section 9 from
the ledger's records, and any tool call the agent did not make on its final
literals is made then, once.
- A field with no tool is transcribed as written, and so is
  `precise_location`, which no geocoder settles (PRD 515).
- Every date literal of every reading is parsed first, so the order the dates
  fix can settle an ambiguous numeric date (G33). The date then cites one
  `date_order` evidence item naming the dates that fixed it.
- Each literal's evidence stores its record through the run's blob store.

**Budget (G30).** The `parse` step reserves the harness's worst case before it
starts, and S3 sizes that reservation from these caps together, so they change
together:
- 8 requests per run, each at most 2,048 output tokens;
- 60,000 input tokens per run, checked after each response;
- a prompt of at most 12,000 bytes, instructions, readings and tool definitions
  together;
- at most 12 tool calls by the agent;
- at most 4 geocoding requests per run, the agent's and the final ones
  together, each with at most 3 attempts.

A tool call past its cap returns a refusal and makes no lookup. A final
geocoding request past the cap is refused as `policy_blocked`, which blocks the
run. T1's probe used 3 requests and 1,285 output tokens. The input limit is
checked after each response, so a reservation sized to 60,000 input tokens does
not cover the request that crosses it; S3's profile pull request, which merges
after #183, adds #153's pre-send budget check to the harness call, so a request
the reservation can no longer cover is refused as `harness_usage_limit` (agreed
with S3 on 2026-09-25).

**Failures** (G6, QUE-005):
- A harness failure decides no field and sends the record to review:
  - a prompt over its cap, before any call (`harness_input_too_large`);
  - a run that reaches a usage cap (`harness_usage_limit`);
  - an answer still invalid after its retries (`harness_malformed_output`);
  - a tool that raises, or answers nothing, during the agent's run
    (`harness_tool_failed`);
  - a resolution that raises on its inputs (`harness_resolution_failed`).
- Nothing half-made is kept. The ledger appends a request's records and
  evidence only once all of them are built, and refuses arguments it could
  not store (deeper than 32 levels, or text that is not valid Unicode). A
  failed resolution keeps no field, literal evidence, finding or blocker,
  only the ledger's records of the calls it made.
- A provider error stays an operational block, as for every model call.
- An operational tool outcome blocks the run (section 9).

## 12. The harness's instructions: the managed prompt and the knowledge (stage 7, part 7)

G29, G36, G37 and G40; PLAN's G29 row makes each subcollection's harness
knowledge part of its profile. The harness agent of section 11
(`field_harness.run_harness`) takes its instructions from its caller, and no
step of the pipeline calls it now: field research (FIELD_RESEARCH.md) researches
the fields. Its managed prompt `field-harness`, a Logfire template variable
with its default in code, was removed in WP 1.8 (`docs/execution/units/PLAN.md`,
section 5's `prompt__field_harness` row); its Logfire variable is unused. The
harness knowledge module (`harness_knowledge`, `instructions_for`) went when
WP 1.0 moved the Insects knowledge into the specimen ontology
(`ontology/specimen.yaml`, commit e37ad89a).

**The prompt**, until WP 1.8, stated:
- G40: everything transcribed on the specimen is context for every field;
  keep looking things up and weighing the evidence until a field settles or is
  shown not to;
- G29: work through every reading a notation allows;
- G37: a field the label leaves out is filled only by derivation from settled
  fields, with authority and evidence;
- G36: no conclusion without evidence;
- the copy rule: never invent, complete, correct, expand or translate a literal.

**The Insects knowledge** (until WP 1.0 `harness_knowledge/insects.py`, id
`insects`, version `insects-harness-knowledge-v1`; now the specimen ontology's) is
the pilot's. It lists
the label notations and every reading each allows, each with the fields it can
belong to:
- "P.I.", "Guat.", "Prov.", "Dept.", "Mt.", "Is.", "nr." and the directions
  that qualify a place;
- "leg." and "coll." marking collectors, and "det." marking who identified the
  specimen;
- a Roman or named month, both orders of a numeric date, and a two-digit year
  under the profile's century rule;
- "?" marking an uncertain value.

Reading a notation assigns what is written to the field it names. "m", "ft.",
"'", "alt." and "el." give the unit of the elevation written, and "ca." marks a
value as approximate. The knowledge never fills or converts a value; derived
values are section 13's.

Its place aliases, written as the geography tool folds them, are the only extra
names that tool accepts ("P.I." as the Philippines).

## 13. Layers and derived values (stage 7, part 8)

G37, G38 and G41 (the owner's answers of 2026-09-24; G41 revises G22 in full,
relayed by the coordinator), with the coordinator's readings recorded in #124,
the field names agreed with S5 and the derivation type agreed with S8.

**Every field value records its layer** (G38). The owner's order is image,
transcription, verbatim, the harness's settled answer, then derived, and a
later layer never erases an earlier one:
- `verbatim`: as written and not settled, whether transcribed as seen or a
  lookup that did not settle;
- `settled`: a lookup's success, or the one text every label has (G32);
- `derived`: a field the label leaves out, filled from others, with
  `derived_from` naming the fields it came from.

A reviewer's value is the review decision (S5), not a harness layer.

**A derivation** is a `Derivation` (`harness_tools.py`, section 6): the field, the
value and its unit, the method, the authority (a `SourceRef` whose version pins
the dataset), the settled input fields with their values, and its checks.
- S8's geographic tool emits the derivations that need outside data in the
  `geography_lookup` result (`ToolResult.derivations`): containment for county
  and city, the elevation model where the label states no elevation, and
  gazetteer names. The harness applies qualified derivations in a run's geography
  results. The Google tool carries none, so until S8's tool lands those fields go
  to review, which G37 allows.
- The harness emits G41's elevation rules (`application/derivations.py`). The
  owner chose "The label's own number fills both From and To, and the metre
  fields are converted from it exactly (1 ft = 0.3048 m)". In the coordinator's
  reading the conversion goes both ways, so:
  - a single stated elevation fills both ends of its unit
    (`stated_elevation`), while a stated range keeps its own ends;
  - the label's unit fills the other unit's fields by the exact factor, when
    the label states nothing in that unit (`unit_conversion`);
  - converted values are kept to hundredths, and copied values stay as stated;
  - a stated elevation must settle to exactly one number: its literal, or the
    agreed settled text when several labels retain separate verbatims (G32).
    A complete single quantity is required: unary `+`, `-` and Unicode `−`
    signs and leading decimals retain their magnitude and sign. A hyphen after
    a number separates range endpoints. Ambiguous signs, uncertainty markers
    and unmatched fragments supply no derivation. Nothing is derived while
    any stated elevation is unsettled;
  - a recognized unit suffix must match the field's unit before that quantity
    supplies a derivation. Metre words/`m` and foot words/`ft`/foot primes keep
    their stated unit. A contradictory suffix supplies no derived authority,
    and never remaps the stated field or overwrites its verbatim. A bare
    number, including a separately assigned range endpoint, uses its field's unit;
  - their authority is `apply_derivations` at the rules' version
    (`derivation-rules-v1`), so a G41 value names its stated field, its rule
    and `apply_derivations` (#124).

**Applying derivations** (`apply_derivations`), whoever emitted them:
- A field the label states is never replaced; its verbatim stays as written.
- An external derivation's authority needs a concrete, nonblank version before
  it can fill a field or conflict with a qualified derivation. Missing, empty
  or whitespace-only versions remain readable in the optional `SourceRef` DTO,
  but are not inferred from a tool version, a timestamp or another source.
- A derivation needs nonempty inputs, and applies only when each input field is
  settled to the value the derivation names: a derived value's own value, otherwise the field's
  authority id, else its parsed, normalized or literal value. So a derivation
  from a lookup that did not settle never applies. A value derived earlier in
  the same list counts as an input, so S8's feet follow its metres.
- External derivations need successful producing-call evidence from the result
  that returned them. Only final successful source attempts `support` a derived
  value; failed attempts and responses remain in the ledger and evidence history.
  When the authority's exact name is a recorded source ID, that source's final
  attempt must succeed and have evidence. No authority/source aliases are inferred.
  When it has no recorded source, the current field must succeed and the result
  must have successful producing-call evidence. A failed unrelated field or source
  does not erase a successful recorded producer. Only bare, internally generated
  G41 rules with authority `apply_derivations`, version `derivation-rules-v1` and
  method `stated_elevation` or `unit_conversion` need no outside tool call; an
  externally returned `Found` needs producing-call evidence even with those names.
- Two derivations of one field that disagree fill it with neither, and it waits
  for review.
- A filled value is `supported`, with layer `derived`, `parsed` the value,
  `authority_id` the authority's record id, and `derived_from` its inputs.
- Its evidence is one `derivation` item, which `decides`: its source is the
  authority's name, its locator `derivation:{method}`, and its stored record the
  derivation itself with the evidence ids of the tool call that returned it. The
  input fields' evidence `supports` it, and so does that call's evidence, which
  links its `ToolCallRecord`. A derived value thus names its settled inputs,
  the authority with its version, and the tool call or, for G41's rules,
  `apply_derivations` (#124, PLAN 4.8).
- A value counts as derived only with that record. The model can't assert
  one: the agent proposes only literals its readings contain, and a field the
  label leaves out is filled only by a derivation that applies.
