# Approved cumulative budget amendment — September 14, 2026

> 2026-09-23: The owner's decisions in
> [`docs/execution/golive/PLAN.md` section 2.1](golive/PLAN.md#21-owner-decisions-2026-09-23-chat-with-the-coordinator)
> supersede parts of this document for the go-live program. Each superseded
> clause keeps its original text and carries a dated note naming the decision.
> The [go-live amendment](#go-live-amendment-2026-09-23-g9) at the end records
> the USD 25 ceiling; the [amendment of 2026-10-17](#amendment-2026-10-17-g9-and-g30)
> raises it to USD 30 (G9); the [amendment of 2026-11-20](#amendment-2026-11-20-g30-and-the-research-brokers-cap)
> raises the program allowance to USD 40 and the research broker's cap with it.
> The USD 40 allowance the owner approved on 2026-11-20 exceeds G9's USD 30 ceiling of 2026-10-17: the owner approved the allowance and was told the research broker's cap moves with it; he has not restated G9. [`golive/RELEASE.md`](golive/RELEASE.md) lists the code
> that still enforces a superseded clause until a later go-live pull request
> changes it.

The user approved the combined release decision at 2026-09-14T02:03:08.382Z in
integration task `01a07f48-a57c-71b0-9642-c9430886049c`. The unchanged ten original
specimens, every actual region, both readers and human save/reopen acceptance
remain required. The new total and daily ceilings are USD12. Every previous
cost, reservation and unknown liability stays counted across sessions and days.
This is a ceiling, not a price quote or evidence that production is ready.

> 2026-09-23: Superseded for the go-live program by
> [`docs/execution/golive/PLAN.md` section 2.1](golive/PLAN.md#21-owner-decisions-2026-09-23-chat-with-the-coordinator)
> G2 and G9. The ceiling is USD 25, cumulative, infrastructure and models
> together, and the ten pilot specimens are the acceptance cohort, processed one
> at a time in order, while new uploads are processed on demand too.

The exact original user-record SHA256 is
`3303d129e5fde28d828729cd5b034a7981968c5cbbbad882a05367a5c361df2a`.
Private original context and approval bytes remain with the coordinator. A new
source-bound packet, independent review and current complete cost reservation
are still required. No historical packet, capture time or consumed fence changes.

> 2026-09-23: Superseded for the go-live program by
> [`docs/execution/golive/PLAN.md` section 2.1](golive/PLAN.md#21-owner-decisions-2026-09-23-chat-with-the-coordinator)
> G11. Releases need no packet, independent review report or release cost
> reservation; they deploy on merge after the required checks pass and the PR
> steward approves. G30's per-call reservations stand (PLAN 4.3; the
> coordinator's ruling on the mechanism).

## Release inputs

> 2026-09-23: This section is superseded for the go-live program by
> [`docs/execution/golive/PLAN.md` section 2.1](golive/PLAN.md#21-owner-decisions-2026-09-23-chat-with-the-coordinator)
> G11. The release packet, `shared-release-reservations/v2`,
> `release-cost-ledger/v3` and the coordinator snapshot retire with the
> envelopes and the release cost ledgers. G30's per-call reservations stand
> (PLAN 4.3; the coordinator's ruling on the mechanism).

The outer `protected-release/v1` packet and its three evidence keys remain
unchanged. The approved budget explicitly selects
`shared-release-reservations/v2`: the original budget fields plus
`approval_sha256` equal to the fixed user-record digest above. Total and daily
limits are strict positive integers, daily <= total <= 12,000,000 microUSD.
All eleven reservation categories remain mandatory. Legacy reservations/v1
continue to permit at most 5,000,000 and cannot select the new ledger.

The new budget requires `release-cost-ledger/v3`. It has every v2 ledger field
plus `predecessor: {sha256, json}` containing the exact original v2 ledger bytes.
Its fixed original digest is
`4eabef12c337ced7379a26c3cda45ec7546802de8ba4f5f072071deadd5d7a6d`.
Every original workflow and operator row, unknown carry, manifest, accounting
start and coordinator identity must remain unchanged. New liabilities append;
renaming, omission, refunds and resets cannot qualify as this amendment.

The current accounting snapshot selects
`coordinator-cumulative-release-budget/v2`, keeping the v1 fields and adding
`approval_sha256` and `predecessor_snapshot_sha256`. It may use a limit up to
12,000,000. Its predecessor digest must match the unchanged snapshot inside the
original ledger. Original snapshot entries, frozen metadata, accounting identity,
prior evidence and uncertainty remain exact. The original snapshot retains its
v1 schema and <=5,000,000 limit; raising its number is rejected.

The current snapshot still binds each operator and prior hold. Workflow amounts,
operator holds and the prior aggregate count once cumulatively. The prior
aggregate also counts against every represented day because its service-day
allocation remains unknown. Existing replay and exact active-reservation checks
remain in force. A larger shared budget does not enlarge provider/SAM allocations
or permit an extra worker execution.

> 2026-09-23: The single worker execution is superseded for the go-live program
> by
> [`docs/execution/golive/PLAN.md` section 2.1](golive/PLAN.md#21-owner-decisions-2026-09-23-chat-with-the-coordinator)
> G2. The API starts an execution of the worker job whenever work is due, and
> the worker drains it one specimen at a time (PLAN section 4.6).

The source loader must qualify both `scripts/ci/release_admission.py` and its new
pure dependency `src/specimen_digitization/release_budget.py`; importing an
unqualified copy from an ambient environment is insufficient.

## Review evidence

> 2026-09-23: This section is superseded for the go-live program by
> [`docs/execution/golive/PLAN.md` section 2.1](golive/PLAN.md#21-owner-decisions-2026-09-23-chat-with-the-coordinator)
> G1 and G11. `cohort-budget/v2` and its review evidence retire with the
> release and cohort cost ledgers. G30's per-call reservations stand (PLAN
> 4.3; the coordinator's ruling on the mechanism). Both
> `human-review-release-scope` artifacts carry
> `"automated_clearance": "deferred"`, which G1 replaces: a record the harness
> resolves is cleared without a human.

`cohort-budget/v2` retains all v1 fields and adds the fixed `approval_sha256` and
`release_ledger: {path, sha256}`. The relative artifact holds the complete v3
ledger. Its workflow/operator rows must project exactly to review budget entries;
the retained prior aggregate is counted separately, once cumulatively and on every
day. Omitting it, assigning it an invented category, or duplicating it cannot
qualify. The eleven reconciled cost-category artifacts are still required.

Full acceptance requires explicit `--budget-approval-sha256` selection for v2.
Human review instead selects the exact canonical `human-review-release-scope/v2`
artifact and digest. It preserves the original human scope, adds the direct
approval digest, original scope digest and daily limit, and changes only its
version, date and budget limits. Skeleton, evaluation and CLI use that same
selected scope. A v1 report cannot be reused as v2 evidence, or vice versa.
The new human-scope digest is
`5c460d9ca7acc86ee0407584732d0cf1e27b1bc685a968f8094ce7ca133dfc15`.
The original human-scope digest remains
`14f6b1140f7d45e46c022e4a1c4f60cd775bafbef73ca363a677f278e0eafd1a`.

The companion [worker timing contract](APPROVED_WORKER_TIMING.md) specifies the
approved single 3,500-second execution. The complete release remains subject to
[protected deployment](../DEPLOYMENT.md) and the original data/privacy scope.

> 2026-09-23: The single 3,500-second execution is superseded for the go-live
> program by
> [`docs/execution/golive/PLAN.md` section 2.1](golive/PLAN.md#21-owner-decisions-2026-09-23-chat-with-the-coordinator)
> G2; protected deployment now follows G11.

## Go-live amendment, 2026-09-23 (G9)

For the go-live program, the owner's decision G9 in
[`docs/execution/golive/PLAN.md` section 2.1](golive/PLAN.md#21-owner-decisions-2026-09-23-chat-with-the-coordinator)
sets the spending ceiling at USD 25, cumulative, infrastructure and models
together. It replaces the USD12 total and daily ceilings above.

The ceiling covers every paid model call (the readers, the LLM first pass and
the agentic harness) and the project's infrastructure: Cloud Run, Cloud SQL,
Cloud Storage, Artifact Registry, Secret Manager, Logfire and the Google Maps
Platform. PLAN section 4.3 says how it is held: the pipeline records every paid
call's cost on its run and refuses a paid step whose estimate would cross the
configured model allowance, and a Cloud Billing budget alert watches the whole
project. Release runs reserve and reconcile no cost, because the release
ledgers retire under G11. G30's per-call reservations stand (PLAN 4.3; the
coordinator's ruling on the mechanism).

> 2026-10-03 (owner G-geo-1 to G-geo-3): the Google Maps Platform item above is
> superseded by
> [`docs/execution/golive/PLAN.md` section 2.1](golive/PLAN.md#21-owner-decisions-2026-09-23-chat-with-the-coordinator):
> the harness no longer calls Google Maps, and its geography validator,
> GEOLocate, is a keyless public service. The USD 25 ceiling is unchanged.

Until the release workstream retires the envelope admission, the old figures are
still enforced in code: `APPROVED_LIMIT_MICROS` and the v3 ledger checks in
`src/specimen_digitization/release_budget.py`, and the human-review scope digests
in `scripts/ci/mint_release_packet.py`. [`golive/RELEASE.md`](golive/RELEASE.md)
tracks their removal.


## Implementation correction, 2026-10-05 (Lane P)

The standing USD 1 specimen-run ceiling, USD 5 production model allowance and
USD 25 cumulative project ceiling are unchanged. Research requests now reserve
the full documented provider context plus the enforced 4,096-token output cap,
not the local serialized-byte estimate. At the pinned DeepInfra standard rates,
one DeepSeek V4.1 Flash request reserves 212,173 microUSD. At most two specialist
requests run concurrently; each settles before its reservation becomes reusable.
A missing context bound blocks the request before dispatch. Provider usage that
violates the bound is retained in full and halts further work for reconciliation;
it is never capped or presented as evidence that overspending is allowed.

Research attempts reserve on the same persistent production ProgramLedger as
ordinary readers, SAM, first pass and parsing. Durable attempt identities make
replay and settlement idempotent. Historical research actuals and unknown holds
are carried forward, even when they exhaust the allowance. Ordinary ledger
updates preserve these attempt records and every prior liability. Reviewer
corrections reconcile ordinary liability into the research
state; they never reset the original allowance seed or research liabilities.
Ordinary pre-send reservations CAS this same research-state document before
provider calls, so simultaneous ordinary and research steps cannot each spend
the same remaining USD 1 allowance. Step/attempt replay retains one hold; an
unconfirmed canonical save never releases it. A complete computed/billed
paid-call receipt settles only its own attempt; unknown/SAM holds stay intact.

First-pass and parse reservations cover both allowed provider requests at the
full route context. SAM's reservation covers its committed 600-second startup,
8-vCPU startup boost, 300-second request, post-start boost and shutdown bounds.
Explicit warming and idle infrastructure remain part of the USD 25 project
ceiling. Workflow processing restores SAM's service and revision minimums to
zero even after failure. A Cloud Billing alert monitors the cumulative project
budget; it is not represented as an automatic hard billing cutoff.

SAM request-duration telemetry does not measure workflow warm-up, startup CPU
boost, or the complete billed instance lifecycle. Every unbilled SAM call now
retains its full conservative reservation in the run and cumulative program
ledger even when segmentation succeeds; request seconds remain diagnostic. Only
an explicit authoritative billed total can settle that reservation. The optional
processing workflow's warm idle time also remains part of the USD25 cumulative
infrastructure ceiling; it must not be silently called measured model spend.

## Amendment, 2026-10-09 (G30)

The USD 5 production model allowance named in the 2026-10-05 correction above is
USD 15 from 2026-10-09, on the owner's words recorded in
[`golive/PLAN.md` section 2.1](golive/PLAN.md#21-owner-decisions-2026-09-23-chat-with-the-coordinator).
The owner's words contain no "15": it is the schema session's reading of them.
The USD 1 specimen-run ceiling and G9's USD 25 cumulative ceiling are
unchanged. The envelope the owner agreed, as the coordinating session records
it, is USD 30 in total (USD 25 plus USD 5), plus or minus USD 10; the
coordinating session tracks the total and asks the owner before spending passes
USD 30, and no code can enforce it. The research broker (`ProgramEffectBroker`
in `research_harness/program_budget.py`) refuses an allowance above USD 25; no
other code checks that cap.

## Amendment, 2026-10-16 (G30)

The owner explicitly approved "Approve $16 cumulative ceiling" in the Illinois
location-harness session, in response to a proposal to raise the shared model
allowance from USD 15 to USD 16 through a reviewed PR, preserving all recorded
usage. The published allowance is 16000000 micro-units. Cumulative charges and
reservations are retained; the USD 1 specimen-run limit, the research broker's
USD 25 cap and the broader envelope above are unchanged. See the dated approval
in [`golive/PLAN.md` section 2.1](golive/PLAN.md#21-owner-decisions-2026-09-23-chat-with-the-coordinator).

## Amendment, 2026-10-17 (G9 and G30)

The owner raised G9's cumulative ceiling from USD 25 to USD 30 and the shared
model allowance from USD 16 to USD 28, through one reviewed PR, preserving all
recorded usage. The owner's words, sent 2026-10-17 in Claude Code desktop
session 475c3298, each a reply to a question there, quoted exactly:

- "Approve raising the cumulative program allowance from $16 to $28 so the 11-record batch can run. Do it through a reviewed PR, then run Start new run on those 11 and report what settles."
- "I approve raising the G9 ceiling from $25 to $30 (the recorded envelope) and the program allowance from $16 to $28, both through one reviewed PR, then run the 11-record batch."
- "Yes. I know the safety check flagged it. Make the two edits in this session yourself: MAX_PROGRAM_ALLOWANCE_MICROS 25_000_000 to 30_000_000 in research_harness/program_budget.py, and allowance_micros 16000000 to 28000000 in published.json. Then finish the docs, tests and log, review, and open the PR"

The published allowance is 28000000 micro-units and the research broker's cap
(`MAX_PROGRAM_ALLOWANCE_MICROS` in `research_harness/program_budget.py`) is
30000000. The amendments above state the cap, the ceiling and the allowance as
they were on their dates. Cumulative charges and reservations are retained; the
USD 1 specimen-run limit is unchanged. See the dated approval in
[`golive/PLAN.md` section 2.1](golive/PLAN.md#21-owner-decisions-2026-09-23-chat-with-the-coordinator).
Whether the Cloud Billing budget alert is moved from USD 25 to USD 30 is Not
confirmed (owner to check).

## Amendment, 2026-10-17 (cost settlement)

The 2026-10-05 correction above holds every SAM call at its full reservation,
because request seconds do not measure the instance's billed life. `specimen-sam`
is billed by instance, idle time included. SAM 3 now reports each request's
instance time: its own seconds, and the instance's idle seconds before it. A
call settles at that, at Cloud Run's instance-based rates. The instance's start,
its CPU boost and its last idle wait are charged to its first call (PLAN 4.3,
note of 2026-10-17). A call without that report still keeps its full
reservation, and warm idle time past what Cloud Run allows a scaled-to-zero
instance stays with the infrastructure ceiling. Failed model calls whose
provider reported their tokens now settle at those tokens. Reservations, the
USD 1 specimen-run limit and the USD 28 allowance are unchanged.

## Amendment, 2026-11-20 (G30 and the research broker's cap)

The owner raised the production program allowance (G30, the shared model
allowance) from USD 28 to USD 40, through one reviewed PR, preserving all
recorded usage. The cumulative allowance was used up on 2026-11-19: a new run of
one specimen stopped at first pass with `program_allowance_exhausted`, reserved
total 27,695,972 of 28,000,000 micro-units. The raise is so that the 33
production records can be re-run on the released pipeline (about USD 0.10 to
0.25 a run at list, the coordinator's estimate).

On 2026-11-20, in Claude Code desktop session f9614090, the coordinator asked,
in the next-step box, "Raise the production spending allowance from USD 28 to
USD 40?" and in its message, "Raise the production spending allowance from USD
28 to USD 40 so the 33 records can be re-run: yes (USD 40), or not now?". The
owner answered, exactly:

- "Yes, USD 40"

The published allowance is 40000000 micro-units
(`processing.program_allowance.allowance_micros`). The research broker
(`ProgramEffectBroker` in `research_harness/program_budget.py`) refuses a run
whose pinned allowance exceeds `MAX_PROGRAM_ALLOWANCE_MICROS`, so that cap moves
from 30000000 to 40000000, the least value that admits the approved allowance.
The owner approved the allowance at USD 40; moving the cap to the same figure is
the coordinator's necessary consequence, told to the owner in the coordinator's
report, not a separate owner ruling on G9's ceiling. The USD 40 allowance the owner approved on 2026-11-20 exceeds G9's USD 30 ceiling of 2026-10-17: the owner approved the allowance and was told the research broker's cap moves with it; he has not restated G9. The amendments above state
the cap, the ceiling and the allowance as they were on their dates. Cumulative
charges and reservations are retained; the USD 1 specimen-run limit is
unchanged. A run already stored keeps its pinned allowance until it is queued
again: Retry, Resume and Start new run re-pin the run's execution limits from the
published profile (`application/lane.py`, `queue`), so they take USD 40 once this
change is released; a location reassessment keeps the run's old pins. The
blocked run can proceed by Resume after the runtime release, because requeueing
replaces the run's execution limits from the published profile
(`application/lane.py:178` and `:184`; `application/api.py:2868`, `:2951`); a
new run is not required. See the
dated approval in
[`golive/PLAN.md` section 2.1](golive/PLAN.md#21-owner-decisions-2026-09-23-chat-with-the-coordinator).
Whether the Cloud Billing budget alert is moved is Not confirmed (owner to
check).

## Amendment, 2026-12-04 (G30 and the research broker's cap)

The production program allowance (G30, the shared model allowance) goes from
USD 40 to USD 50, through one reviewed PR, preserving all recorded usage. The
allowance is one ledger that the nine geology and zoology collections published
on 2026-12-04 share with Insects. The reason given by the collections program's
coordinator: the last figure readable outside production was "about USD 7.96 is
left" (2026-11-23), the 219 collection photos to be run need about USD 6.30 at
list, and each step reserves its worst case before it runs, so the runs would
likely use the allowance up partway and stop Insects too. Those figures are the
coordinator's and the enable session's; this change did not measure them.

On 2026-12-04, in the collections program's coordinator session (Claude Code
desktop), the coordinator asked the owner, in one message, "Raise the production allowance from USD 40 to USD 50 before you submit? It would go in as a reviewed pull request. (Yes, USD 50 / a different amount / No)" and
"For the four photos over 25 MB: will you export smaller copies, or skip them?". The owner answered, exactly:

- "Ok go head"

His words name no figure. The coordinator's reading, not the owner's words: yes
to USD 50. The second question was not answered.

Later on 2026-12-04, in the same session, the coordinator asked the owner
"Is the new production allowance USD 50? (Yes, USD 50 / a different amount)". The owner answered, exactly:

- "Yes, USD 50"

The words and the reading are
as the coordinator recorded them in the collections program's record and
relayed them to the session that wrote this change, which did not see the
exchange; the coordinator merges this change in the session where the owner
typed.

The published allowance is 50000000 micro-units
(`processing.program_allowance.allowance_micros`, the same figure in each of the
ten published profiles, which the registry requires). The research broker
(`ProgramEffectBroker` in `research_harness/program_budget.py`) refuses a run
whose pinned allowance exceeds `MAX_PROGRAM_ALLOWANCE_MICROS`, so that cap moves
from 40000000 to 50000000, the least value that admits the allowance: a
necessary consequence, as on 2026-11-20, not a separate owner ruling on G9's
ceiling. The USD 50 allowance exceeds G9's USD 30 ceiling of 2026-10-17; the
owner has not restated G9. The amendments above state the cap, the ceiling and
the allowance as they were on their dates. Cumulative charges and reservations
are retained; there is no reset or credit; the USD 1 specimen-run limit is
unchanged. A run already stored keeps its pinned allowance until it is queued
again, as the 2026-11-20 amendment describes. See the dated entry in
[`golive/PLAN.md` section 2.1](golive/PLAN.md#21-owner-decisions-2026-09-23-chat-with-the-coordinator).
Whether the Cloud Billing budget alert is moved is Not confirmed (owner to
check).

## Amendment, 2026-12-05 (G30 and the research broker's cap)

The production program allowance (G30, the shared model allowance) goes from
USD 50 to USD 80, through one reviewed PR, preserving all recorded usage. The
allowance is one ledger that Insects and the nine geology and zoology
collections share: each of the ten published profiles names
`ledger_collection: "insects"`. The reason given by the collections program's
coordinator is an estimate for the 219 collection photos: about USD 7 of model
calls, up to about USD 6 of segmentation, about USD 2.5 of unreleased holds and
up to USD 9 open at peak, against at most about USD 18 left of USD 50 as last
recorded on 2026-11-23 (the "about USD 7.96 is left" of the amendment above,
which was of USD 40). Those figures are the coordinator's; this change did not
measure them, and the live ledger position was not read.

On 2026-12-05, in the collections program's coordinator session, the
coordinator asked the owner
"Raise the production allowance from USD 50 to USD 80 before the 219 photos are submitted?". The owner answered, exactly:

- "Yes, USD 80"

The question and the answer are as the coordinator recorded them and relayed
them to the session that wrote this change, which did not see the exchange.

The published allowance is 80000000 micro-units
(`processing.program_allowance.allowance_micros`, the same figure in each of the
ten published profiles, which the registry requires). The research broker
(`ProgramEffectBroker` in `research_harness/program_budget.py`) refuses a run
whose pinned allowance exceeds `MAX_PROGRAM_ALLOWANCE_MICROS`, so that cap moves
from 50000000 to 80000000, the least value that admits the allowance: the
coordinator's necessary consequence, as on 2026-11-20 and 2026-12-04, not a
separate owner ruling on G9's ceiling. The USD 80 allowance exceeds G9's USD 30
ceiling of 2026-10-17; the owner has not restated G9. The amendments above
state the cap, the ceiling and the allowance as they were on their dates.
Cumulative charges and reservations are retained; there is no reset or credit;
the USD 1 specimen-run limit is unchanged. A run already stored keeps its
pinned allowance until it is queued again, as the 2026-11-20 amendment
describes. See the dated entry in
[`golive/PLAN.md` section 2.1](golive/PLAN.md#21-owner-decisions-2026-09-23-chat-with-the-coordinator).
Whether the Cloud Billing budget alert is moved is Not confirmed (owner to
check).

## Amendment, 2026-12-19 (G30 and the research broker's cap)

The production program allowance (G30, the shared model allowance) goes from
USD 80 to USD 105, through one reviewed PR, preserving all recorded usage. The
allowance is one ledger that Insects and the nine geology and zoology
collections share: each of the ten published profiles names
`ledger_collection: "insects"`. The reason given by the collections program's
coordinator: a Hugging Face credit outage, HTTP 402 on every model call from
2026-12-07 07:46:58 UTC to about 01:30 UTC on 2026-12-08, left 814 failed calls
holding USD 25.36 of the allowance, and nothing in the product releases those
holds. The count and the sum were taken from record rows by the session that
watched the run; the ledger itself was not read. Those figures and that
statement are the coordinator's; this change did not measure them, and the live
ledger position was not read.

On 2026-12-19, in the collections program's coordinator session, the
coordinator proposed three items to the owner. The third had two options:

- "Option A, raise the allowance by about USD 25, the same small reviewed change as before. No production data is edited. The books still show the USD 25 as held."
- "Option B, release the holds with a new script you run once ... It edits the production ledger directly"

The ellipsis is in the text as relayed. The coordinator recommended Option A
and asked the owner
"Which should I build: 'Yes to all three' (with Option A for item 3), 'Only 1 and 2', or something else?". The owner answered, exactly:

- "Yes to all three"

The proposal, the question and the answer are as the coordinator recorded them
and relayed them to the session that wrote this change, which did not see the
exchange. The owner's words name no figure. The coordinator's reading, not the
owner's separate words: the new allowance is USD 105, the USD 80 of the
amendment above plus 25. The other two items are not this change.

Option B is not approved and is no part of this change. No ledger entry is
edited: the holds of the outage stay on the ledger and still count against the
allowance, so the raise adds USD 25 of room beside the USD 25.36, by that
count, that stays held.

The published allowance is 105000000 micro-units
(`processing.program_allowance.allowance_micros`, the same figure in each of the
ten published profiles, which the registry requires). The research broker
(`ProgramEffectBroker` in `research_harness/program_budget.py`) refuses a run
whose pinned allowance exceeds `MAX_PROGRAM_ALLOWANCE_MICROS`, so that cap moves
from 80000000 to 105000000, the least value that admits the allowance: the
coordinator's necessary consequence, as on 2026-11-20, 2026-12-04 and
2026-12-05, not a separate owner ruling on G9's ceiling. The USD 105 allowance
exceeds G9's USD 30 ceiling of 2026-10-17; the owner has not restated G9. The
amendments above state the cap, the ceiling and the allowance as they were on
their dates. Cumulative charges and reservations are retained; there is no
reset or credit; the USD 1 specimen-run limit is unchanged. A run already
stored keeps its pinned allowance until it is queued again, as the 2026-11-20
amendment describes. See the dated entry in
[`golive/PLAN.md` section 2.1](golive/PLAN.md#21-owner-decisions-2026-09-23-chat-with-the-coordinator).
Whether the Cloud Billing budget alert is moved is Not confirmed (owner to
check).
