# Processing lane: specification deltas

Owner: go-live workstream S3, session "Build the on-demand processing lane".
Authority: [`PLAN.md`](PLAN.md) section 2 (owner decisions G1 to G18) and the
existing specification it cites. Each topic below is added by its own pull
request, before the code that implements it, and changes nothing outside what
it names.

## Topics and order

The coordinator approved this order on 2026-09-23: T1 (two pull requests, T1a
and T1b), then T4, T3, T2 and T5. T4 and T3 come before T2 because the
acceptance lab needs the published pilot profile and SAM 3's lab mode to run
real models end to end (issue #79). Production needs all five.

## How the lane applies G13 and G14

| ID | Consequence for the lane |
|---|---|
| G13 | A request is never refused because another specimen of the collection is processing. It waits as `pending`, and the worker, not the API, enforces one active run per collection (T2) |
| G14 | No classification stage and no classifier call in the lane. A request records the existing `ManualSelection` for the intake collection, as synthetic mode already does (`workflow.py` 316-321); a reviewer can still correct it with `POST /specimens/{id}/classification` |

## T1. On-demand trigger and source import in production

Implements G2 and G13, and the selection half of G14. Budget enforcement across
runs, the worker's drain and the one-active-run fence are T2.

### Run states

One stage is added before a run's first step. Everything after the first step is
unchanged, and every status stays one of the run states of `CONTRACTS.md` 209.

| Stage | Status on the wire (`summary().status`, SQL `state`) | Due for the worker | Meaning |
|---|---|---|---|
| `pending` | `pending` | yes, from `queued_at` | Processing was requested and the run waits its turn (G13). The connector's due-work query already treats `pending` as due |

`Run.queued_at` records when the run was requested. The worker takes pending
runs in `queued_at` order (T2), which is "the order requested" of G13. The field
is omitted from a run that was never queued, so older snapshots serialize as
before.

Synthetic mode is unchanged. Its runs are never queued, and synthetic intake
still drains in the request's background task.

### Requesting processing

A request moves a run to `pending`. In the same write it sets the run's budget
from the collection's allowance, records the G14 intake selection, and sets
`queued_at`. After the write commits, the API asks the worker plane to start (see
"Starting the worker").

Processing starts on intake and on request (PLAN 4.1 row 1, G2). Outside
synthetic mode, five things make a request:

1. Upload completion. Every accepted upload becomes a processing job (`PRD.md`
   9.1 step 6), and the uploader is the requesting actor. Uploading already
   requires the operator membership (`CONTRACTS.md` 48-49), so a viewer never
   starts processing this way. A duplicate upload requests nothing.
2. Import from a source. Adding a source photograph to the queue is intake, so
   each eligible specimen an import creates is queued the same way. The worker
   is requested once if at least one newly retained run is pending. This also
   applies if a later object fails immutable-source verification: the import
   keeps its error and earlier retained pending work still gets one start.
   Duplicate-only imports, failures before creation and all-blocked intake start
   no worker. This supersedes, for this program, the rule that an import dispatches
   nothing (`CONTRACTS.md` 654-662), which rested on the budget G9 has since set.
3. `POST /specimens/{specimen_id}/process`, with an `Idempotency-Key`. Starting
   processing is paid work, so it requires the membership that uploads and run
   actions require (`CONTRACTS.md` 48-49 and 63: the `write` check in `api.py`,
   which admits operator, reviewer, manager and admin; the coordinator's
   confirmation of 04:09Z on 2026-09-29 reads the ruling's "operator or admin"
   as that tier), never a viewer's. A
   viewer can see the specimen and its thread but cannot start or re-run a run:
   the refusal is `403`, before anything is queued or a worker started (the
   coordinator's ruling of 03:57Z on 2026-09-29, which corrects the brief's "any
   member who can see the record"). The response is `202` with the specimen
   summary plus `dispatch` (see below).
   Synthetic mode keeps its existing behaviour: it drains the specimen inside the
   request and returns the workspace.
4. The run actions `retry`, `resume` and `reprocess` (`POST /runs/{id}/actions`).
   Their checks are unchanged. The run they leave behind (the same run for
   `retry` and `resume`, a new one for `reprocess`) is made `pending` in the same
   write, and the worker is started.
5. The reviewer corrections that start a new run, `POST /specimens/{id}/regions`
   and `POST /specimens/{id}/classification`, the same way. A decision that
   leaves the run due starts the worker without changing the run.

A new run (`reprocess`) keeps a person's label regions (2026-10-11; specimen
105526321 was refused). A person may correct segmentation (`PRD.md` section 4,
principle 6), so a new run does not replace their regions with a model's. The
active run must have segmented and descend from a proved `review_regions`
decision (`human_field_carry.human_regions`). That holds in two cases:
- It is the run that decision started, and it still holds exactly the
  decision's regions.
- It is a run that kept them. Its `dependencies.preserved_human_regions` names
  the decision and the run and revision it was started from. The proof reads
  the saved history (`_kept_chain`). The save that started the run must be that
  `reprocess`, holding this run, these regions and this marker. The run it
  started from must hold the same regions, and be the decision's own run or a
  kept run naming the same decision. Only the `reprocess` action creates the
  marker on a new run, after proving its source the same way. The pin step and
  a history restore keep it unchanged. So the reads do not grow with the
  lineage.
Equal regions alone are not enough: a restored model run can hold regions a
person later confirmed unchanged, and it is segmented again. A lineage that
does not prove out is refused. The new run starts on a copy of the regions,
with `segment` done (`keep_regions`). Their coverage is what the active run
holds: confirmed by the regions decision, unless a person's coverage decision
withdrew it. It is pinned
and classified afresh, never segmented, and read from those regions, as the run
a regions decision starts is. The pin step keeps the lineage. If an adapter's
pins would replace the lineage or a field carry, the pin step blocks as
`preserved_human_field_provenance_unavailable` before it replaces anything. The
`reprocess` audit event names the kept decision in
`after.preserved_human_regions`. Before this,
the server refused such a new run with
`preserved_human_field_provenance_unavailable` while the summary offered it.
The summary still does not offer `reprocess` while the active run holds a
person's transcript correction, which the server refuses with that code
(`reprocess_hold`). A refusal that only the repository's proofs can show is
still found by the server alone.

The lane never processes a record marked sensitive. Sensitive information is
not sent to an unapproved provider (`PRD.md` section 3, principle 9), and the
worker's membership cannot see sensitive records anyway. Intake creates such a
record `processing_blocked` with the blocker `sensitive_record_not_processed` and
starts no worker. A process request or a run action on it is refused with `409`
and that code. A stored record's sensitivity cannot be lowered, so the image is
processed by uploading or importing it into a batch declared non-sensitive.

If intake cannot queue a specimen because its collection has no resolvable
allowance, the specimen is still created. It is created `processing_blocked`
with the blocker `collection_processing_unconfigured`, and a `retry` queues it
once the allowance is published. Blocked intake starts no worker. A request that
cannot queue a run is refused
with `409` `collection_processing_unconfigured`, and nothing is written.

What `POST /specimens/{id}/process` does depends on the current run:

| Current run | Result |
|---|---|
| `pending`, or started and still due (any processing stage) | unchanged; `202`; worker started again. This is how a request whose start failed is retried |
| never requested (`ingested`, created before this change) | becomes `pending`; `202`; worker started |
| `processing_blocked`, `retry_scheduled`, `paused`, `cancelled` | `409` `run_action_required`; the run actions own these transitions |
| finished (`finalized`, a disposition is set) | `409` `run_action_required`; `reprocess` starts a new run |
| an evidence-pilot run | `409`, as today |

### The collection's allowance

`CollectionProfile` gains an optional `processing` allowance with two fields:

- `run_cost_limit_micros`, the budget of one run.
- `stage_cost_micros`, the existing `StageCostReservations`: per-stage
  reservations set in the profile under PLAN 4.3's coordinator rulings, not
  provider prices. The owner's decisions here are the cumulative ceiling (G9:
  USD 25 when chosen, USD 30 since 2026-10-17) and the production model
  allowance (G30: USD 5 when chosen, USD 28 since 2026-10-17, USD 40 since
  2026-11-20, the owner's "Yes, USD 40"; PLAN 2.1). The USD 40 allowance the owner approved on 2026-11-20 exceeds G9's USD 30 ceiling of 2026-10-17: the owner approved the allowance and was told the research broker's cap moves with it; he has not restated G9. The research broker's
  cap moved to USD 40 with the allowance, the coordinator's necessary
  consequence. From 2026-12-04 the allowance and the cap were USD 50 (PLAN 2.1).
  The coordinator of the collections program asked, in one message,
  "Raise the production allowance from USD 40 to USD 50 before you submit? It would go in as a reviewed pull request. (Yes, USD 50 / a different amount / No)" and
  "For the four photos over 25 MB: will you export smaller copies, or skip them?";
  the owner answered, exactly: "Ok go head". His words name no figure; yes to
  USD 50 is the coordinator's reading, and the second question was not answered.
  Asked again that day,
  "Is the new production allowance USD 50? (Yes, USD 50 / a different amount)",
  he typed, exactly: "Yes, USD 50".
  From 2026-12-05 the allowance and the cap were USD 80 (PLAN 2.1). The
  coordinator of the collections program asked
  "Raise the production allowance from USD 50 to USD 80 before the 219 photos are submitted?";
  the owner answered, exactly: "Yes, USD 80" (as the coordinator recorded and
  relayed it). The cap moving with the allowance is the coordinator's necessary
  consequence, not a separate ruling of the owner's.
  Since 2026-12-19 the allowance and the cap are USD 105 (PLAN 2.1). The
  coordinator of the collections program proposed three items, the third as
  "Option A, raise the allowance by about USD 25, the same small reviewed change as before. No production data is edited. The books still show the USD 25 as held.",
  and asked
  "Which should I build: 'Yes to all three' (with Option A for item 3), 'Only 1 and 2', or something else?";
  the owner answered, exactly: "Yes to all three" (as the coordinator recorded and
  relayed it). The owner's words name no figure: USD 105, USD 80 plus 25, and
  the cap moving with the allowance are the coordinator's reading, not separate
  words of the owner's.

A request copies both into the run's `profile.execution` as
`approved_cost_limit_micros` and `stage_cost_reservations`. The existing workflow
checks enforce them per paid step (`workflow.py` 191-231), and classification
carries `execution` forward unchanged (`collection_runtime.py` 108). A profile
without `processing` serializes exactly as before.

A profile's digest is the canonical digest of its JSON (`storage.digest`, keys
sorted), like every other pinned digest. Data Connect returns a stored snapshot
with its keys reordered, because PostgreSQL's jsonb keeps no key order. The rules a
run pinned at classify are recomputed from that snapshot before `segment`, so a
digest over the dict fields' insertion order blocked every stored run
(`segmentation_profile_rules_unresolved`; the acceptance lab, 2026-09-28). No run
pinned before this change exists: the production data plane is initialized only
at #163, and a reprocess pins its new run afresh.

The allowance comes from the profile the run will use. That is the collection a
reviewer selected, if one did; otherwise it is the intake collection (G14),
found by `CollectionProfileRegistry.resolve`. T4 adds resolution down the
collection tree and publishes the slide pilot's profile. Until then, a production
request fails closed with `collection_processing_unconfigured`, because the only
production profile is a draft (`collection_profiles.py` 227-276).

### Starting the worker

The API starts one execution of the Cloud Run job named by `SPECIMEN_WORKER_JOB`
(`projects/<project>/locations/<region>/jobs/<job>`). It calls the Cloud Run Admin
API v2 `jobs:run` method with no overrides, authenticated as the API's runtime
identity. It does not wait for the execution or read its status; SQL is the only
record of work.

The outcome is reported as `dispatch.status`:

- `requested`: the platform accepted the run.
- `failed`: the call failed. `dispatch.reason` names only the HTTP status or
  the error class. The run stays `pending`, and a later request, or any worker
  that drains the collection, picks it up.
- `unconfigured`: no job is configured. This is local modes, and production
  before the release plane sets the variable.

Starting more than one execution is harmless by design. A worker that finds
another run of the collection in progress exits and leaves the queue to the
worker already draining it (T2).

### Source import in production

`production_app` passes a `SourceRegistry` read from `SPECIMEN_SOURCE_REGISTRY_JSON`
and a `GcsSourceReader` to `create_app`. The value is a JSON list of registered
sources, in the existing `RegisteredSource` shape. An absent value or `[]` means
no sources, which is today's behaviour. An invalid value stops the API at start.
The release plane injects the value from Secret Manager, because it names private
collection identifiers. The routes, their roles and the integrity rules are
unchanged (`CONTRACTS.md` 482-685).

Both new API variables fail closed at start, in `RuntimeConfig`:

- `SPECIMEN_WORKER_JOB` must name a job in the configured project.
- Every source must be a valid `RegisteredSource` with no extra keys, in the
  approved bucket (`SPECIMEN_GCS_BUCKET`), and registered once.

A first capture of `microscopic-slides/` digests about 1,000 objects and took
256 s when measured (`SESSION_LEARNINGS.md`, 2026-09-14 entry). Until capture moves
to the worker plane, `CONTRACTS.md` 540-547 makes it an operator call with a long
deadline, so the API's request timeout is 600 s.

### Tests

- Requesting processing, for each row of the table above, in `emulator` mode with
  a fake dispatcher: the budget and the selection written in one save, the due
  rule, and re-requests that write nothing.
- Upload completion and source import with and without an allowance. Run
  actions leave the run `pending` and start the worker.
- The dispatcher's request shape, and its `failed` and `unconfigured` outcomes.
- Runtime configuration parsing for both new variables, and the production
  wiring of the registry, reader and dispatcher.
- Synthetic-mode tests stay green unchanged.
- A viewer's `/process` is refused with `403`, with no run queued and no
  worker started, and a viewer cannot open a batch; the same request from the
  operator tier is accepted.
