# CI/CD stock workflow (first slice)

`bundled:cicd` handles local CI completion events for one Git working tree. It
diagnoses a failure, may make one small repair, runs the operator's checks, gets
one independent review and then holds the checked patch for a human. This first
slice is hold-only: it never commits, pushes, opens a pull request, observes
remote checks or deploys. It does not replace the CI system that produced the
event, and it does not hand work to LAD.

This document describes the implemented first slice. It is command-only: the
`diagnose`, `repair` and `review` nodes run a configured command executable.
Native harness binding and profile integration for those nodes is not
implemented yet; it is required future source work for the full CI/CD feature,
separate from any later native or provider qualification. External publication
(`authorized` mode, `approve-publish`, effect adapters) is also not part of it.

## Setup

Write a configuration file (`millrace-plus-cicd-config/v1`):

```json
{
  "format": "millrace-plus-cicd-config/v1",
  "target_root": "/abs/repo",
  "repository": "owner/name",
  "repair_paths": ["src"],
  "protected_paths": [],
  "check_commands": [
    {
      "id": "unit",
      "argv": ["python3", "-m", "pytest", "-q", "tests/unit"],
      "cwd": ".",
      "timeout_seconds": 600,
      "expected_exit_code": 0
    }
  ],
  "repair_binding": {"adapter": "command", "executable": "/abs/role-runner"},
  "external_policy": {"mode": "hold", "effects": []}
}
```

- `target_root` must be the canonical root of a Git working tree.
- `repair_paths` are target-relative prefixes. Repairs stay inside them.
- `check_commands` are argv arrays, never shell strings. Each has a finite
  timeout (1 to 3,600 seconds); the batch total is at most 3,600 seconds. Checks
  run repository code, so select them deliberately.
- `repair_binding.executable` runs the `diagnose`, `repair` and `review` role
  nodes as a command adapter, receiving the role name as its only argument.
- Any other `external_policy` refuses. `authorized` refuses with
  `external_mode_unsupported`.

Initialize, then start the run with the printed command:

```sh
millrace-plus cicd init --workflow-home /abs/ci-home --target /abs/repo \
  --config config.json
millrace-plus router --state-home /abs/ci-home/state start --instance INSTANCE_ID
```

The Core store defaults to `<workflow-home>/state`, owned by that home; no
global store, configuration or account setup is involved. `--state-home ABS`
selects another store. It is frozen at the first `init`, and a later `init`
without it reuses the frozen store.

`init` validates everything first. It then creates the home, writes the exact
config bytes, claims the target, creates the intake database, copies the graph
and registers the Core instance with host aliases `cicd_target` and
`cicd_agent`. It starts no run, role or check. Repeating `init` with the same
arguments replays; different config bytes refuse with `initialization_conflict`.

## Events

Events are strict UTF-8 JSON files of at most 65,536 bytes
(`millrace-plus-cicd-event/v1`) with exactly `format`, `source`
(`github-actions` or `generic-ci`), `repository`, `run_id`, `attempt`, `job_id`,
`head_sha`, `conclusion`, `summary`, `log` and `occurred_at`. `log` is null or
`{path, sha256}` relative to the event file's directory, at most 131,072 bytes.

```sh
millrace-plus cicd submit --workflow-home /abs/ci-home --event event.json
millrace-plus cicd status --workflow-home /abs/ci-home [--event EVENT_ID]
```

The event ID is the SHA-256 of `source`, `repository`, `run_id`, `attempt`,
`job_id` and `head_sha`. Submitting identical bytes again returns the original
receipt (`disposition: replayed`). Different bytes or log under the same
identity refuse; a new CI attempt is a new event. Accepted events run in local
acceptance order, one at a time. `submit` and `status` do not need Core.

Summaries and logs are untrusted evidence. Their text never adds commands,
paths, checks or permissions. Redact secrets before submission.

## What the graph does

| Step | Effect |
| --- | --- |
| `reconcile` | Maps the active event's saved facts to one fixed next node, or HOLD. |
| `claim` / `wait_event` | Claims the next queued event, or waits up to 300 seconds polling the local intake. No role runs while idle. |
| `freeze` | `success`, `cancelled` and `skipped` settle as `no_action`. Otherwise it checks `HEAD == head_sha`, snapshots the source, copies the before bytes of repairable files and reserves the single diagnosis. |
| `diagnose` | Role: `SMALL_REPAIR`, `LARGE_ISSUE`, `UNREPRODUCED`, `EXTERNAL_BLOCKER` or `NO_ACTION`. |
| `guard_diagnosis` | Before accepting any classification, checks that HEAD and the source still match the freeze; otherwise it holds `head_changed` or `source_drift` as `uncertain`. Then validates the artifact and Core completion. A small repair must name at most 3 repairable paths. Reserves the single repair. |
| `repair` | Role: edits the target. |
| `guard_patch` | Diffs the actual source against the frozen before-state and writes `patch.diff`. Accepts it only at the frozen HEAD. |
| `checks` | Checks HEAD and the patched source, runs every configured check once, writes receipts, then checks HEAD and source again. |
| `review` | Role: independent review of the patch and check batch. |
| `guard_publication` | Validates the review, patch, batch, current source and frozen HEAD. In hold mode a valid result always holds as `checked_patch`. |
| `hold` | Writes `report.json` and `report.md`, marks the event held and pauses. |
| `settle` | Under the owner lock, rechecks every accepted artifact, patch, check receipt, log and evidence digest and the published report, writes the final report, then releases the active slot. |

A small repair changes at most 3 regular UTF-8 text files and 200 added plus
deleted lines, all inside both `repair_paths` and the diagnosis's proposed
paths. These are fixed first-slice limits. Operator reduction of the thresholds
and an explicitly selected CI-definition exception are full-spec requirements
that this slice does not implement; they are not waived. Deletes, renames, binary edits, mode changes, symlinks and protected
paths hold. Always protected: `.git`, the owner marker, dependency manifests
and lockfiles, migrations, credential-like files and CI definitions
(`.github`, `.gitlab-ci.yml`, `.circleci`, `Jenkinsfile`).

Edits that existed before the claim are part of the frozen before-state. They
stay on disk and never appear in `patch.diff`. A change outside the proposed
paths during repair holds the event.

Checks run inside the `checks` step's Core-owned process group; no new session
or group is created. Core cancellation or timeout of that step therefore stops
the check and anything it started, and Core's writer fact for the step covers
them. A check receipt passes only with the expected exit code of its reaped
root, end of file on both output streams, output under 65,536 bytes per stream
and an unchanged source digest afterward. A root that exits while a descendant
still holds its output is `uncertain`. On a local timeout or overflow only the
check root is stopped; a descendant that keeps the output open makes the receipt
`uncertain`. Root exit alone never claims that every descendant closed.
`__pycache__`, `.pytest_cache`, `.mypy_cache` and `.ruff_cache` are not source.
Checks receive only `PATH` and `HOME`.

## Records

Per event, under `<home>/project/main/events/<event_id>/`: `event.json`,
`log.txt`, `state.json`, `before.json`, `before/`, role directories
(`diagnose/`, `repair/`, `review-N/`) holding `input.json`, the pinned
`prompt.md` and `skill.md`, and `result.json`, plus `checks/N/`, `decisions/`
(operator evidence and published decision records), `patch.diff`,
`report.json` and `report.md`.

Report statuses in this slice are `no_action`, `held_large`,
`held_unreproduced`, `held_external`, `held_repair`, `checked_patch`,
`cancelled` and `uncertain`. `checked_patch` means a local patch passed the
selected checks and one review. It does not mean anything was merged, pushed,
checked remotely or deployed.

## Decisions and recovery

```sh
millrace-plus cicd decide --workflow-home H --event E --decision close \
  --request-id UUID_HEX --evidence note.txt
millrace-plus cicd decide --workflow-home H --event E --decision retry-checks \
  --request-id UUID_HEX --evidence note.txt
millrace-plus cicd cancel --workflow-home H --event E --request-id UUID_HEX
```

`close` and `retry-checks` apply only to a held event and need nonblank
evidence. The same request ID with the same intent replays its receipt; a
changed intent refuses.

Each accepted decision is first recorded in the local intake store (intent and
receipt), then published as `events/<id>/decisions/<request_id>.json`. The
graph reads the event's accepted decisions from the intake store and checks the
published records in both directions:
- a record with no accepted request, or one whose bytes differ from the
  accepted request, refuses and pauses at `reconcile`;
- an accepted request whose record is missing, whether publication was
  interrupted or the file was later lost, also blocks. No new role, review,
  settlement or other decision starts. A `reconcile` holds the event as
  `uncertain` with reason `decision_projection_missing`.

This projection scan covers `decisions/*.json`. Unrelated non-JSON stray files
are not decision records. Accepted decisions still reference
`<request_id>.evidence`, whose bytes are verified against that accepted reference.

Reading never creates or replays a decision. To recover, rerun the same command
with the same request ID (and the same evidence file for `close` or
`retry-checks`). It returns the original receipt and republishes the identical
record. A different evidence file for that request ID refuses.

A terminal result is recomputed from its origin every time, never taken from a
saved field. The origins are an accepted `cancel`, an accepted `close` of the
held report, or `no_action` from a `success`/`cancelled`/`skipped` event or an
accepted `NO_ACTION` diagnosis completion. A saved settlement that disagrees
refuses before any report is rewritten or the slot is released. The frozen
HEAD and configuration digests in the event record must equal the verified
event and frozen configuration.

In CI-v1 (`cicd_runtime.py`), settlement holds the target/home lock, then the
event-state lock, through report verification, terminal Intake CAS and the final
applied-marker write. The terminal receipt remains authoritative if a crash
interrupts that final write. Terminal tasks are excluded from the active event:
the missing marker does not permit reclaim, redispatch or a second settlement
of the old task, and marker repair is unsupported. The interrupted step pauses
at `cicd_hold`; public resume goes through `reconcile` and `claim` to the next
queued event, or `wait_event` when empty. Re-entering `settle` without an active
event refuses `active_event_missing`. The source comment promising same-request
replay before the marker is stale and grants no authority. These limits do not
describe CI-v2, which has separate terminal-projection completion.

After a decision, resume the paused plane with the public Core control
(`millrace-plus router ... resume-plane --plane main`).

- `close` settles the exact held report and lets the next event run. The patch
  stays on disk. Before release, settlement rechecks the bytes of every accepted
  deliverable and the held report; a changed or missing one refuses, keeping the
  event active and the next event queued. `close` records the report as of its
  frozen revision. It does not re-certify the target's current HEAD.
- `retry-checks` runs a new check batch only when HEAD and the source still
  match the frozen revision and scoped patch. It earns one new review. It never
  re-enters diagnosis or repair.
- `cancel` on a queued event is immediate. On an active event it is a
  stage-boundary request: it sends no Core control and stops nothing that is
  already running. The current role or check finishes, no further role is
  reserved, and the next step boundary refuses and pauses at `reconcile`. After
  resume, the event settles as `cancelled` once all writers stopped. To stop
  live work now, use the public Core controls (`millrace-plus router ...
  cancel` or `pause`) as well.
- `approve-publish` refuses with `publication_not_supported`.

Each event gets one diagnosis and one repair attempt. The reservation is saved
before the edge to the role exists, so a crash, even before launch, spends it.
`reconcile` has no edge to `diagnose` or `repair`. A completed role result
re-enters only its deterministic guard, and only as the exact next Core
attempt after the reserving step with a stopped writer. Anything else holds.
Every error or unknown outcome pauses and resumes at `reconcile`. A live or
unknown writer holds the event.

## Limits

- Ownership uses the `.millrace-plus-target-owner.json` marker and lock shared
  with persistent LAD. It excludes LAD and other CI/CD homes only on the same
  exact target root, not ancestors or descendants. The marker is kept for the
  life of the home; this slice has no release or transfer command. A missing
  marker holds instead of being recreated.
- Snapshots cover at most 20,000 entries and 512 MiB; before copies at most
  4,000 files and 64 MiB. Larger targets hold with `source_too_large`.
- Role nodes are command-only. Native binding and profile integration is not
  implemented (required future source work). GitHub, pull-request and
  deployment routes and authorized publication (C3) are not implemented.
- The idle wait polls durable intake and public Core control state once per
  second for up to 300 seconds. It wakes for queued controls and already applied
  run gates or a paused main plane. A normal `WAKE` result is saved while Core
  keeps routing paused; submitting an event does not start work until the
  operator resumes through the corresponding public run or plane control.

## Explicit v2 homes (CI-R1)

V2 uses the separately bundled `cicd-v2` graph and captured v2 config. Existing
v1 homes keep their original schemas, guidance and recovery rules; init refuses
a version conflict and performs no migration.

Prepare bootstrap metadata first:

```text
millrace-plus cicd prepare --workflow-home /owned/ci-home --target /owned/repo --config /owned/config.json
millrace-plus cicd init --workflow-home /owned/ci-home --target /owned/repo --config /owned/config.json --authority /owned/selected-authority.json
```

Prepare starts no Core instance/provider and changes no source or Git index.
It claims the target for the home's lifetime, captures assets and the derived
graph, and emits exact owner/definition refs with an UNAPPROVED authority
suggestion. Select an exact operator authority file explicitly at init; the
suggestion is never selected automatically. Init captures its hash and binds
only the actual create receipt. Replay requires unchanged ownership, settings,
config, graph and assets. Close never transfers or removes the lifetime claim.

`submit --event` retains the exact strict v1 CI event and identity, wrapping it
in typed v2 input with the shared intake's acceptance order. `status` reads;
missing or corrupt state/evidence refuses and does not repair records. `cancel`
records a stage-boundary cancellation, while public Core controls remain the
way to stop live processes. `decide --event ID --request-id ID --decision KIND
--evidence FILE` consumes the exact v2 decision JSON matching those arguments.
Continue requires an actionable changed cause, the exact held report digest and
state version; wording changes do not permit another identical failure attempt.
Close binds the immutable held report. CI v2 supports the explicit standalone
commit approval described below. Rollback approval remains unsupported.

Reproduction runs trusted captured argv before repair. Investigation and review
are read-only; only configured probe IDs execute. Actual changes, protected
paths/classes and the assessment constrain repair. Every configured mandatory,
matching regression and reproduction command runs after the patch; uncertain
selection uses the full configured set. Every ordered reviewer must accept
current evidence with zero unresolved findings. Command-peer checks prove source
behavior; they do not qualify native backends or effective model effort.

V2 role bindings can select captured native profiles. A Droid `droid_exec`
repair selection requires an exact valid Droid 0.247.0 profile with
`permission_mode: "auto_medium"`; `read_only` may investigate/review but refuses
repair. Pure config/graph validation checks the reference structure, not write
authority. Preparation verifies the profile digest and contents before creating
the home or claiming its target. Retained-home loading and repair admission
recheck the captured bytes against that digest and the workflow control copy
before constructing intake or reserving repair work. Missing, changed or invalid
profiles refuse. The adapter uses the same profile parser for both roles.
The bounded 2026-11-03 Linux trial passed with the exact recorded Core/Plus
artifacts, Droid 0.247.0 and the selected existing Factory Pro OAuth/native-default
route: one native repair, trusted deterministic checks, deterministic command-peer
review, normal task close and an applied public main stop. This qualifies only
that recorded artifact/route combination, without packet/release acceptance or
a claim of native AI review. Prior read-only A/B/C evidence retains its original
artifact scope; it does not transfer to other artifacts or modes.

For an existing authenticated route, an operator can use the public
`control.update_instance_config` after init and before the first run to extend
`env_allowlist`, preserving path, host paths and other settings. Only explicitly
allowed names reach the child from the actual controller environment; the
allowlist does not supply values. For the selected Factory OAuth route, the
known names are `HOME`, `DBUS_SESSION_BUS_ADDRESS`, `XDG_RUNTIME_DIR` and
`FACTORY_DROID_AUTO_UPDATE_ENABLED` (set to `false` by the controller).
This requires no account/configuration change and adds no CI environment API.
Investigation, review and trusted checks can retain command bindings while only
repair uses Droid. The repair prompt delegates checks to the trusted stage;
medium native permissions do not widen the selected repair paths or authorize
external effects.

Command deadlines resolve through existing Core defaults, excluding the derived
check node from their own calculation. The reproduce/checks node budgets are
static sums plus operator-captured bookkeeping. Idle wait defaults to a one-second
responsiveness poll, reserving the smaller of one poll and half its effective
invocation timeout for result emission. Both values remain editable through
`node_deadlines.wait_event`; incompatible explicit settings refuse before create.
A spent wait window holds rather than producing a zero-sleep claim/wait cycle.
There is no default overall-run, file, line, attempt or reviewer-count cap.

`cicd_candidates` provides explicit local candidate operations. Each request pins
its source/config/target, authority, actor and materialization version. For the
local CI-R1 operations, authority/approval refs pin the explicitly selected
bootstrap authority; no extra per-run approval is introduced. A command
performs one operation; its following declared guard re-observes the exact public
Core completion before accepting ownership or sealing a candidate. An active
command cannot certify its own closure. A single durable lease spans base,
repair/import, checks and exact reverse restoration. Unknown writers or foreign
third values retain that lease and refuse another target claim. Environment
paths are opaque provenance; they are never exported or restored. Declared check
products require proven absence or earlier owned layers and reverse in order.

The command form is `cicd candidate --workflow-home H --operation OP --request
FILE --result FILE --execution-home E --node NODE --plane main --script SCRIPT`.
It is called from the actual captured command, whose PID/argv/cwd and controls
must bind to public Core observations; manual unbound execution refuses. A Python
command wrapper may call `cicd_cli.main` in its own process, retain the result
JSON/file, then emit its graph-declared json-v1 envelope. Spawning a separate CLI
child does not inherit its parent's invocation identity.
Factory subject projection remains `factory_subject_validator_unavailable` until
F1 supplies its accepted pure validator. Factory source mapping likewise holds
with `factory_source_validator_unavailable`; captured known-binding refs or a
trusted-preparer command ID are not executed authority. Later local F1 validation
may accept only evidence its selected contract supplies. Publication/external
preparer mappings remain unavailable until their actual selected producer exists.
Full standalone CI subjects do not
require factory/LAD/OS services. External delivery, health, rollback, native
qualification, history and publication are outside CI-R1.

V2 reads the unchanged external CI event shape with its captured `input` and
`input.log` byte guards. It does not inherit the v1 64 KiB event, 128 KiB log or
prose-length ceilings. These guard surfaces have no replacement numeric default;
when selected, their existing reason/origin/override remains the provenance.
Supported resource surfaces are `input`, `input.log`, `command.stdout`,
`command.stderr`, `snapshot.bytes` (bytes) and `snapshot.entries` (entries).
Unsupported or dimensionally mismatched guards refuse before preparation.
Original event bytes and the referenced log remain together in a contained
per-input directory, preserving the original record's relative Ref.

A leased CI repair export retains the predecessor's distinct development
`source_target` lineage. Its physical producer is the exact CI
`verification_target`, independently bound by the before manifest and applied
repair operation/public completion. The lease alone never selects this branch:
ordinary development-source export still reads `source_target`, including when a
CI validation base has already been prepared. Missing/stale/foreign producer,
subject, owner or materialization evidence holds; export never fakes a re-import.

A stopped investigation, repair or review with missing/invalid output enters a
hold retaining its actual public completion. Close/cancel can settle that hold
without redispatch. A reserved or unknown writer may also receive a hold report;
that report supplies no completion or closure and cannot authorize settlement.
Completed checks retain their attempt-owned raw evidence before acquiring shared
acceptance locks; following guards still prove closure and accept state.

Standalone product settlement checkpoints each reversed layer, newest first,
and pins the original report, decision and intake CAS basis. Replay accepts exact
before/after partial progress only for the current layer and validates the whole
cumulative boundary before proceeding. Explicit claim/reconcile writers finish
an exact terminal receipt's saved projection; status reads never heal it. A
leftover write temporary or corrupt/partly published immutable record remains
held. This covers logical operation interruptions, without a power-loss or
all-syscall recovery guarantee.

For facade projections, exact terminal/quiescent parent history can prove a
reserved native role never started. That proof retains the original reservation
and does not count as successful repair/review. Explicit restoration may skip
such a repair only while its exact before source/products remain unchanged.
Other interrupted facade operations, including non-import restoration, remain
held for operator disposition; there is no generic automatic rollback/retry.

Terminal close/cancel binds the historical report. Cleanup records the current
source, HEAD and index, and requires them to stay unchanged through reversal and
terminal CAS. It does not requalify the current revision against the old report.
A formerly owned product path now tracked by HEAD/index is preserved and holds
`owned_product_now_tracked`. The original report remains unchanged.

Once settlement has an immutable plan, that plan's original report, decision and
request own replay. A later accepted cancel can be superseded by that settlement.
Status exposes its `superseded_by_settlement` disposition, exact original decision,
winning plan and same terminal receipt; the cancel is not marked applied or called
successful. Only explicit settlement/reconcile writers publish that metadata.

A pre-command lock refusal records the completed prefix and an exact not-started
remainder bound to the captured wrapper, preparation, config and command order.
The following guard accounts it after public closure; an unknown prefix stays
held. No missing PID/file alone proves a command never started. No wait or retry
is added. Standalone reserved/unknown-role cancellation still remains held unless
its already-selected positive proof applies; no generic abandonment is provided.

The facade's never-started proof covers its exact preparer run. A later Factory
consumer must invalidate or guard the active-role pointer and inspect later runs
before reuse. Historical settlement-plan scanning remains home-wide: old evidence
corruption can block new claims. No history index or long-run qualification is
provided here.

## Typed feedback in v2 homes

After the ordinary explicit prepare→init bootstrap, submit local feedback without
another per-report approval:

```sh
millrace-plus cicd submit-report --workflow-home /owned/ci --report report.json
millrace-plus cicd correlate --workflow-home /owned/ci --correlation correlation.json
```

`submit-report` accepts the exact `millrace-plus-cicd-feedback/v1` schema bundled
as `cicd-v2/schemas/feedback.json`. Bug reports and production incidents retain
their own identity, original bytes, origin, affected version/environment, observed
impact, descriptive reproduction steps and hash-pinned evidence. All refs inside
the submitted record are contained regular files relative to that file's parent.
They are retained beside its original bytes; input evidence refs address those
copies from the workflow workspace. Links, hardlinks, escapes, missing files and
changed hashes refuse. Configure `input.evidence` as an optional captured byte
guard for each referenced file when the operator's resource policy needs it;
`input` bounds the submitted record. No numeric default is added.

Feedback requires an explicit redaction attestation, preserving an honest false
value and its notes; that attestation does not
prove the absence of secrets. Do not submit credentials or environment dumps.
The identity is the canonical hash of kind, producer, report_id and repository.
Exact submitted/evidence bytes replay the original receipt. Changed bytes under
that identity conflict. A correction uses a new report_id and retains the original
report through origin_refs. Near-duplicates remain separate FIFO inputs.

Standalone freeze requires an actual affected head matching local HEAD. A stale
head or a release/artifact-only report remains held for source investigation;
there is no automatic checkout or fabricated CI head/log. Matching reports use
the existing reproduce→investigate→repair→checks→review route. Reproduction
steps, impact and severity hints do not supply executable authority. All selected
checks and unresolved findings remain obligations. The stock external-effect
hold remains; a checked patch is not published delivery.

`correlate` retains one exact append-only advisory record using the bundled
`correlation.json` schema. Each input ID must already exist. A changed record
under the same correlation_id conflicts; record a new ID for a later disposition.
Suggested, human_confirmed and rejected dispositions all remain advisory. Status
returns their refs separately from immutable historical reports, so a later
hypothesis cannot rewrite a prior terminal receipt. Correlation never merges,
archives, skips or reprioritizes admitted work.

A held refinement requires `decide --decision continue` with the existing strict
v2 decision record, the held basis digest, an allowed target stage and actionable
changed-cause evidence. Wording changes alone refuse. Existing writer closure,
product restoration/accounting, fresh attempt links, review and scope checks stay
in force. Status and reload validate evidence; reads never reconstruct missing
input projections. CI-F1 adds no LAD handoff, Factory composition, publication,
health observation or rollback.

### Advisory correlation recovery and report scope

An interruption after retaining a correlation record but before publishing its
pointer can make `status` fail with `io_error`. Replay the exact original
`cicd correlate --workflow-home H --correlation FILE` request to publish that
pointer. Preserve the retained files. This status-read failure does not change
runtime execution, intake claims or settlement authority.

The current `report/v2` field `correlation_refs: []` is unpopulated. It makes no
claim that correlations are absent. `cicd status` carries the current advisory
correlations. Corrupt correlation evidence remains a refusal; correlation never
changes FIFO, original input identity, source mapping or command authority.


## Standalone commit intents

V2 retains hold mode by default. An optional authorized policy supports a
`commit` selector in `working_tree` mode. It requires an exact operator authority,
explicit approval/permission and a trusted argv adapter with exact inspection.
The built-in `local_git` backend creates one commit on the selected local branch.
The existing custom adapter contract continues to require the frozen HEAD,
branch and index at completion.

The pre-init selector contains only fixed target facts:

```json
{"kind":"commit","target":{"repository_root":"/owned/repo","branch":"main","mode":"working_tree"}}
```

The policy's `adapters.commit` names trusted configured command IDs for
`prepare`, `execute` and `inspect`. Its `capabilities` contains exactly
`{"id":"exact_inspection","evidence_ref":{"path":"inspection-evidence.json","sha256":"..."}}`.
Each selected command uses the existing command contract, no expected products,
and argv tokens `{request_file}` and `{result_file}` exactly once. Those two
whole arguments expand to owned files. No shell or event/model-provided command
is accepted. The policy captures a nonnull `authority_ref` and null
`wait_policy_ref`. An authorized policy with empty effects still holds.

For a local Git commit, set `external_policy.adapters.commit` before `prepare`.
The capability reference pins the operator's evidence for the selected route.

```json
{
  "backend": "local_git",
  "prepare": "local-git",
  "execute": "local-git",
  "inspect": "local-git",
  "capabilities": [
    {"id":"exact_inspection","evidence_ref":{"path":"local-git-inspection.json","sha256":"..."}}
  ]
}
```

Add `local-git` to `commands`. Use the absolute Python executable from the
environment where `millrace-plus` is installed, `cwd: "."`, exit code `0`, no
expected products and the captured command timeout and path policy. Python's
`-I` option isolates peer imports from the target checkout and `PYTHONPATH`.

```json
["/owned/venv/bin/python", "-I", "-m", "millrace_plus.cicd_git_commit", "{request_file}", "{result_file}"]
```

Use Git 2.30 or later on the system path and an attached branch in a standalone
checkout with a `.git` directory. Set repository-local `user.name` and
`user.email` before submitting the input. Plus checks both keys before it
freezes an input for reproduction. A missing local key holds the input with
`local_git_identity_missing`. A supplied value rejected by Git or normalized
to another value holds with `invalid_local_git_identity`. Close or cancel the
held input, correct both keys as needed in the checkout's local Git config,
and submit a genuine new CI producer attempt or a valid distinct report ID.
Resubmitting the exact input returns its original receipt. CI events with
`success`, `cancelled`, or `skipped` conclusions skip the identity check.

Keep Git tools that refresh the index out of the checkout from input freeze
through settlement. The backend requires
the files ref store, a full index and local objects. Linked worktrees,
sparse or split indexes, in-progress merge or rebase,
and repositories with config includes or custom filters are outside this route.
The peer writes an unsigned commit and runs Git plumbing with hooks disabled.

After the normal checks and every reviewer accept, `status` exposes the immutable
`delivery_basis_ref`. It freezes the exact input, patch, checked source, config,
checks/reviews, target and Git HEAD/branch/index. The realized target adds
`base_head`, `patch_sha256` and `source_after_sha256` to the selector. Detached
HEAD, staged changes or a repaired path containing preexisting user edits holds.
Unchanged foreign dirty files stay preserved and outside the patch.

The local Git target also adds `commit_plan_ref`. Read that evidence before
approval to see the expected commit, tree, parent, identity, timestamp and
changed paths. The plan binds the checked patch and the observed repair delta.
Plus builds the expected tree from retained, checked source bytes in a temporary
index. Approval and permission must include the exact `commit_plan_ref` in the
realized target.

The operator supplies two immutable JSON records. Every listed field is required:

- `millrace-plus-cicd-action-approval/v1`: `format,approval_id,issuer,input_id,
  candidate_id,patch_sha256,source_after_sha256,config_sha256,effects,authority_ref,
  evidence_refs`.
- `millrace-plus-cicd-action-permission/v1`: `format,permission_id,issuer,input_id,
  candidate_id,patch_sha256,source_after_sha256,config_sha256,effects,authority_ref,
  approval_ref`.

Both records name the exact realized `{kind,target}` effect, the same issuer and
unchanged authority. Exactly one subject ID is nonnull; this selected route
requires `input_id` and null `candidate_id`. Permission's `approval_ref` pins the
independent approval record. The approval contains no decision or permission
reference, avoiding a circular digest dependency. These are recorded operator
approvals, with no signature/key setup. Retain these files under the owned
`project/main` evidence root and use exact contained path/SHA-256 references.

Submit the existing v2 `approve_delivery` decision with the permission reference,
held report digest and expected state version:

```text
millrace-plus cicd decide --workflow-home H --event INPUT_ID --request-id REQUEST_ID --decision approve_delivery --evidence DECISION.json
```

Approval queues no subprocess. Resume the existing public graph. It performs one
read-only preparation, returns to the delivery guard, then executes the saved
intent once. Each following guard requires the exact public stopped-writer
completion. All execute requests, permission/target/command digests and the
possible-send reservation are durable before a potential launch. Results and
process evidence are retained before graph advancement.

New operation records use `millrace-plus-cicd-effect-operation/v2`. Their required
`retained_evidence_refs` list contains ordered `{original_ref,retained_ref}`
entries for every result evidence reference. Each retained copy uses the owned
filename `<sha256>.effect-evidence.bin` and the original digest. The original raw
result bytes and result reference remain unchanged, including its original
`evidence_refs`. Reserved records and observations without a usable result carry
an empty mapping.

History validates v2 proof through these required retained copies. Original
adapter files may later change or disappear. Missing or corrupt retained copies
refuse even if the originals remain valid. Reads never reconstruct copies or
fall back to original files. Legacy operation/v1 records keep original-path
validation and are never migrated by a read.

A lost or malformed execute response holds. Public resume, including a new run
after normal old-run closure, inspects that exact saved effect. Applied inspection
settles without executing again. Only a proven `not_applied` inspection permits
the identical saved intent to retry. A different request/effect identity cannot
bypass uncertainty. Pending and unavailable results hold for explicit inspection;
this subpacket adds no automatic poll or wait policy.

The local Git backend compares the old branch tip under Git's ref lock and
holds Git's index lock during the update. Settlement checks the attached branch,
exact commit bytes, tree, parent, staged entries and both reflogs. A Git stat
refresh may change index bytes while leaving the staged entries unchanged.
Inspection requires the original tip, raw index and reflogs to prove absence.

The trusted adapter uses the effect request/result v2 fieldsets from the CI
specification. In the `local_git` route the realized request target includes
the additional required field `commit_plan_ref`. Custom adapters keep the
original six-field `working_tree` target. Applied and absence results include
exact evidence. Their first
`evidence_refs` entry is `millrace-plus-cicd-effect-evidence/v1` with
`format,effect_id,intent_sha256,target_sha256,status,remote_id,observed_head`.
`intent_sha256` hashes the saved execute request, including during inspection.
The target digest and observed identity must match the result. This record binds
adapter evidence; the adapter's actual effect/inspection behavior still requires
route qualification. The test peer records only an owned fake external ledger.

A crash without retained nested-process closure evidence stays held, even when
the outer Core writer stopped. Missing child/group facts never become permission
to inspect, retry or settle. Available inspection remains read-only after source
drift so prior effects can be retained; drift blocks further delivery completion.

Cancellation prevents a new execute. A possible sent effect must be inspected
and every writer closed before cancellation settles. Applied evidence remains
in the cancelled report. Unknown effects keep the active input held and block
the next input. Close refuses unresolved effects. Cancellation never reverses an
effect or removes patches. Published and cancelled terminal receipts remain
replayable after later inputs run.

The graph explicitly declares `prepare_effect`, `execute_effect` and
`inspect_effect`. Each node performs one operation; the graph selects the next
step. `cicd deliver --request FILE --result FILE` and `cicd inspect-delivery` expose
the same operation through the existing exact public invocation binder. Like the
candidate facade, these commands require `--execution-home`, `--node`, `--plane`
and `--script` identifying the actual captured command invocation. An arbitrary
operator shell cannot impersonate that invocation.

The following sections describe retained-tree local delivery and guarded
GitHub delivery for a settled F1 candidate. Factory `approve-delivery` still
refuses with `unsupported_until_factory_f2`. Existing v1 homes retain their
original hold-only behavior, schemas and refusal codes.

### Deliver a settled F1 candidate as a retained-tree commit

This local route turns one settled Software Factory `local_candidate` outcome
into one exact Git commit object. It writes neither workarea. A local
admission sets `hosted`, `wait_policy` and `credential_locator` to `null`. The
separate hosted route in the next section sets all three.

```text
millrace-plus cicd init-delivery --workflow-home H --execution-home E --admission FILE
```

`H` is the F1 CI v2 home (`source_policy.mode: "factory"`). `E` is a new, empty
execution home for the delivery graph. Init verifies the admission and
registers one Core instance in `E` with the bundled delivery graph
(`millrace_plus/cicd_delivery_graph`). It starts no run. Replaying the same
admission returns the same receipt. A different admission for the same
candidate refuses with `candidate_delivery_conflict`. Reusing `E` for another
candidate refuses with `execution_identity_conflict`. Before any public Core lookup,
every use of `E` requires its delivery record and execution descriptor to equal
the execution home, instance and state home captured in `H`. Another unsettled or held
candidate delivery in `H` blocks new admissions.

`H` keeps the delivery state at
`project/main/candidate-delivery/<candidate_id>.state.json`. The state carries
`input_id: null`. The route creates no CI intake item or validation claim.

The admission is `millrace-plus-cicd-candidate-delivery-admission/v1`, and
every field is required:
`format,admission_id,issuer,candidate_id,workflow_home,execution_home,factory,
donor,delivery_ref,identity,message,adapters,outputs,grant,authority,hosted,
wait_policy,credential_locator`.

- `factory` names the Factory home, the settled `job_id` and the exact
  `outcome_ref`.
- `donor` is `validation` or `development`. Git objects are read from that
  checkout's repository, read-only.
- `delivery_ref` is the full `refs/heads/...` ref that is created only in the
  job-owned store.
- `identity` holds author and committer `{name,email,timestamp,offset}`.
  `message` is UTF-8 text that ends with a newline. The commit is unsigned and
  the operator signs off on the recorded identity.
- `adapters.commit` holds the full `prepare`, `execute` and `inspect` command
  objects, using the CI command fieldset with `cwd: "."`, no expected products
  and whole `{request_file}`/`{result_file}` arguments. Candidate commands
  resolve only from the admission. The trusted peer is:

  ```json
  ["/owned/venv/bin/python", "-I", "-m", "millrace_plus.cicd_candidate_delivery", "{request_file}", "{result_file}"]
  ```

- `outputs.repository_root` must equal the job-owned bare store,
  `H/project/main/candidate-delivery/<candidate_id>/store.git`.
- `grant` is `millrace-plus-cicd-workarea-grant/v1` with
  `format,grant_id,issuer,candidate_id,development_root,validation_root,
  factory_home,lad_service_home,covers`, where `covers` is
  `["before_snapshots","retained_tree_commit","after_snapshots"]`.
- `authority` is `millrace-plus-cicd-delivery-authority/v1` with
  `format,issuer,candidate_id,workflow_home,execution_home,operations,
  storage_root,definition_sha256`. `operations` is
  `["freeze_delivery","prepare_effect","execute_effect","inspect_effect"]`,
  `storage_root` is `candidate-delivery/<candidate_id>` and
  `definition_sha256` is the bundled delivery graph's digest.

Init admits only a settled outcome. The checks are:

- The job succeeded, its terminal receipt and disposition match, and
  restoration, synchronization and closure evidence are present.
- The accepted-base chain projects that outcome.
- The candidate's predecessor is the configured F1 anchor. Other bases refuse
  with `candidate_base_not_anchor`.
- The candidate has exactly one verified verification and an accepted review.
- One subject and exact equality hold across the outcome, its disposition, the
  job's final facts, the verification, review, checks, restoration and closure
  records. The outcome and disposition share their candidate, base,
  verification, review, closure and restoration refs. The review names this
  candidate, its delta, the verification's materialization and checks. The
  verification names the review and the observed anchor, and every check
  passed.
- Each accepted check's `subject_ref` is the candidate. Its process receipt
  names the candidate, materialization and anchor, with unchanged observed
  source equal to the verification's. The review's `candidate_sha256` is the
  same observed source.
- The restoration is a `restore` of that materialization. Its plan and its
  completion must be among the job's adopted completions.
- The synchronization proof is accepted for the candidate. Its synchronized
  tree matches the accepted tree outside the original foreign paths, its
  parked-lane closure is closed, and its completion is recorded.
- The restore and synchronization completions are each the stopped Core
  completion of their own recorded producer invocation: the restore
  operation's write intent and the job's synchronization context. A mismatch
  refuses with a `delivery_*_mismatch` or `delivery_restoration_unproven`
  code. These bound refs are pinned as `f1_refs` in the approved basis and
  rechecked before each send.
- The delta and payloads are intact, and the delta does not touch
  `.github/workflows`.

Start the run with public Core controls. The `freeze_delivery` node first
requires parked writers:

- every Factory Core run is terminal or paused, and every one of its
  invocations has a stopped writer;
- no Factory job is active or queued;
- the dedicated LAD lane is parked, its parent joins are retained and no LAD
  task is active;
- the CI materialization is restored.

It then takes both workarea snapshots under the existing nonblocking owner
locks. Under those locks it rechecks the grant roots, the local Factory, LAD
and materialization facts, and the parked LAD parent. It holds Core's
`exclusive_run_snapshot` for the Factory instance while it reads both
workareas. Core exclusion covers Core controls only. The grant and parked
writers cover other actors. Each snapshot records the policy source and
products, HEAD, raw and logical index, refs, reflogs, config and object store. A busy lock holds with
`workarea_lock_unavailable`. A live or queued writer holds, and so does any
change to the exclusion facts. Both live HEADs in the first snapshot must equal
the selected F1 anchor. A later commit holds with `workarea_head_not_anchor`
before any import, even if the anchor is still reachable.

Next, the node imports the anchor parent `P` into the isolated store, which has
no alternates. It verifies every tracked entry of `P` against the prior
accepted manifest, builds `T` from `P` plus only the retained delta, and
freezes the commit plan with the expected commit `C`. After the import it
takes the snapshots again and requires them to be unchanged. Finally, it
records the basis and holds with `delivery_requires_operator`. If a freeze is
interrupted after the store exists but before the basis is recorded, the next
freeze holds with `retained_git_store_exists`. Plus does not remove or reuse
that partial store.

`cicd status --workflow-home H --candidate ID` returns the state, the basis,
`commit_plan_ref`, the realized `retained_tree` target, the hold and any
settlement. The target has exactly
`{repository_root,branch,base_head,mode,candidate_tree_sha256,parent_head}`.

Write the existing approval and permission records with these values:

- `input_id: null` and the candidate's `candidate_id`;
- the basis `patch_sha256` (the retained delta digest) and
  `source_after_sha256`;
- the CI config digest;
- the single `commit` effect with that target;
- the admission ref as `authority_ref`.

The approval's `evidence_refs` must include the basis and commit plan refs.
Then submit a `millrace-plus-cicd-candidate-decision/v1` record. Its fields are
`format,request_id,candidate_id,input_id,kind,expected_state_version,
basis_sha256,permission_ref,evidence_refs`.

```text
millrace-plus cicd decide --workflow-home H --candidate ID --request-id REQUEST_ID --decision approve_delivery --evidence DECISION.json
```

`basis_sha256` is the held report digest. If a crash leaves the decision in
the saved state without its marker file, replaying the exact same request
returns the same receipt and rewrites the marker. A different body under that
request ID conflicts. Approval freezes the exact saved
execute intent and queues no subprocess. Resume `E` with public Core controls.
The graph runs one read-only `prepare_effect`, then one `execute_effect`.
Each effect node calls `cicd deliver` or `cicd inspect-delivery` in its own
captured process, so the CLI binds that node's exact public Core invocation.

Each candidate command runs in its own empty private directory under
`candidate-delivery/<candidate_id>/runs/<invocation_id>`. Plus compares the
kind, mode and content of every entry in `H`'s evidence workspace before and
after the command, including that directory and nested candidate storage.
Only the new declared result and evidence files may appear. Any other added,
changed or deleted entry holds. The store is checked separately: `prepare` and
`inspect` must leave it unchanged, and `execute` may add only the planned
commit object and the create-only ref. A reported `applied` needs a fresh read
of the exact object, ref and closure. For `execute` it also needs the complete
transition, and for `inspect` an unchanged store. A reported `prepared` or
`not_applied` needs the exact approved base store with neither C nor the ref
present. A contradicting report records a fence.

The basis pins the approved store entries, and every observation records the
exact post-operation store. Each later operation, guard and closure requires
the store to equal the last recorded state. The only exception follows an
execute that was reserved without a recorded observation: then the approved
base plus exactly C and its create-only ref is also accepted. Other drift
holds with `retained_store_changed`, and at closure it stays unresolved. An undeclared output or an
invalid store transition records a durable fence. Later read-only inspection
can add evidence, but no resume can settle past the fence. Administrative
closure records `unresolved_effect: true`, which keeps later admissions
blocked. The guard verifies the store ref, the commit bytes, the tree
and the parent. It repeats both workarea snapshots and seals the store
read-only. The settlement receipt then records `local_committed` with `C`.
Effect history uses `effect-operation/v2` retained evidence. History reloads
check the recorded command and argv digests against the admission, and check
completion and writer facts against `E`'s exact public run.

A well-formed `uncertain` result from a closed, passing adapter process with
clean outputs is retained with its evidence. It stays inspect-only and is never
accepted as applied. A missing or malformed reply, a failed or unclosed process,
or an undeclared write keeps only the possible-send reservation. An undeclared
write holds with `undeclared_effect_output`. Its raw result is kept only as
unaccepted process evidence.

A lost or malformed execute reply holds with `effect_inspection_required`.
Resume through the public controls: the graph inspects the same saved intent
and settles an attributable commit without sending again. A `close` or
`cancel` decision refuses with `effect_unresolved` while a possible send is
unresolved. Otherwise it ends the graph with a terminal held receipt and keeps
the hold in `H` as a durable record. A closure before any send, or after a
proven non-application, records no unresolved write. A proven application
clears the active hold and keeps the earlier hold as `resolved_hold_ref`. Only
a settled delivery whose receipt records no unresolved write lets a later
candidate be admitted in the same home. A new run after settlement does
nothing further.

The local commit does not advance the F1 accepted base or create a Factory
parent. Factory `approve-delivery` still refuses. A hosted route for this
candidate needs a separate hosted admission.

### Deliver the retained commit to GitHub (hosted route)

A hosted admission extends the same entrypoint. After the local commit, the
graph pushes `C` to one create-only branch on one configured GitHub
repository, opens or reuses one same-repository pull request, and observes one
configured check on `C`. Each of these three effects is approved separately.
Merge, deployment, check creation, reruns and release publication are outside
this route. Factory `approve-delivery` still refuses, and hosted success does
not advance the F1 accepted base.

Keep `H` writer-quiet during hosted effects. In the installed interleaving test,
`E` stayed paused while a second F1 CI repair finished in `H`. Delivery resumed
after the second Factory holder joined and its writers stopped. That test used
a fake GitHub peer. The installed live GitHub trial used a writer-quiet `H`.

The qualified transport is ordinary Git over HTTPS with the pinned sender-side
`pre-push` guard, using one repository-scoped GitHub App installation. No
forced update or lease flag is used. REST calls go only to `api.github.com`,
with no proxy and no redirects.

A hosted admission registers the separate bundled graph,
`millrace_plus/cicd_hosted_delivery_graph`. The local graph, its digest and
the v1 state are unchanged for local admissions. Init writes the wait node's
deadline from the wait policy, one cadence slice plus bookkeeping, into the
captured graph. The hosted state is
`millrace-plus-cicd-candidate-delivery-state/v2`. It adds
`local_receipt_ref`, `next_basis_ref`, `wait_refs` and `fence_ref` to the v1
fields.

#### Hosted admission fields

The hosted admission differs from the local one in these fields:

- `adapters` has exactly `commit`, `push`, `pull_request` and `remote_checks`.
  Each holds full `prepare`, `execute` and `inspect` command objects with
  unique IDs. The trusted hosted peer is:

  ```json
  ["/owned/venv/bin/python", "-I", "-m", "millrace_plus.cicd_hosted_github", "{request_file}", "{result_file}"]
  ```

- `delivery_ref` is the exact create-only delivery ref, for example
  `refs/heads/p03-installed-delivery`. It must be absent when the push basis is
  frozen.
- `authority.operations` is
  `["freeze_delivery","prepare_effect","execute_effect","inspect_effect","wait_effect"]`
  and `authority.definition_sha256` is the hosted graph template digest.
- `hosted` is `millrace-plus-cicd-hosted-delivery/v1` with
  `format,provider,repository,base_ref,controls,actor,git,pull_request,check`.
  Its sub-fields are below.
- `wait_policy` is `millrace-plus-cicd-effect-wait-policy/v1` with
  `format,cadence_seconds,control_interval_seconds,observation_window_seconds,
  bookkeeping_seconds,provenance`. All four durations are positive integers.
  The control interval is at most the cadence, and the window is at least the
  cadence.
- `credential_locator` is `millrace-plus-cicd-hosted-credential-locator/v1`
  with `format,kind,app_id,installation_id,private_key_path,openssl`.
  - `kind` is `github_app_installation`, and the IDs must equal `hosted.actor`.
  - `openssl` is `{path,sha256}`.
  - The key must be an owner-only regular file, mode 0400 or 0600, with a
    single link. It must lie outside `H`, `E`, the Factory home and both
    workareas.

The `hosted` sub-fields:

- `provider` is `github`.
- `repository` is `{full_name,id,owner_id,origin}`, and `origin` is
  `https://github.com/<full_name>.git`.
- `base_ref` is the fixed base ref, which must differ from the delivery ref.
- `controls` holds the operator-verified, complete active ruleset capture:
  `{ruleset_ids,effective_rules,admin_capture_sha256,rulesets}`.
  - `rulesets` holds the exact admin detail of every active ruleset, sorted by
    ID, with `{id,target,enforcement,conditions,rules,bypass_actors,updated_at}`.
  - `ruleset_ids` lists the same IDs.
  - `admin_capture_sha256` pins the admin capture those details came from.
  - `effective_rules` maps exactly the delivery ref and the base ref to the
    sorted `[ruleset_id, type]` pairs derived from `rulesets`.
  - Init derives the protections from that capture and requires all of these:
    - nobody may update or delete either ref;
    - only the admitted App may create the delivery ref;
    - every bypass on those refs is an `Integration` with `always` mode.
  - Before every hosted read or write, the peer re-reads each ruleset's
    detail. Its ID, target, enforcement, conditions and rules must match.
    `updated_at` must also match, because any settings edit changes it,
    including a bypass change the scoped App cannot see. A visible bypass
    list must also equal the pinned one.
  - A missing `updated_at` is `hosted_controls_unverifiable`, never a match.
- `actor` is `{app_id,installation_id,app_slug,permissions}`. `permissions`
  is exactly `actions` and `checks` read, `contents` write, `metadata` read
  and `pull_requests` write. Workflows permission is not admitted. The first
  profile already refuses a delta under `.github/workflows`.
- `git` is `{path,sha256,version,python,hooks_path,pre_push_sha256}`.
  - `path` is the explicit Git binary. The peer checks its digest and its
    `git --version` output against the pinned values.
  - `hooks_path` must be `H/project/main/candidate-delivery/<candidate_id>/hosted-hooks`.
    Init creates this directory read-only with one `pre-push` file whose bytes
    are `millrace_plus.cicd_hosted_github.hook_bytes(python)`.
  - `pre_push_sha256` is the digest of those bytes.
- `pull_request` is `{title,body,reuse_open}`. `title` is one line. `body`
  carries exactly one stable marker,
  `<!-- millrace-candidate-delivery <candidate_id> -->`. `reuse_open` is the
  explicit authority to reuse a unique exact open PR.
- `check` is
  `{check_id,name,app_id,app_slug,workflow_id,workflow_name,workflow_path,workflow_sha256,event,marker}`.
  `event` is `push`, and `marker` is `verified_checkout=`. The workflow file
  must exist in `C` with the pinned digest.

#### Hosted sequence

1. The local commit runs as above. When it applies, the guard seals the store
   and retains the `local_committed` receipt in `local_receipt_ref`. That
   receipt is not a settlement here.
2. `freeze_delivery` freezes the next basis
   (`millrace-plus-cicd-hosted-basis/v1`) and holds with
   `push_requires_operator`, `pull_request_requires_operator` or
   `remote_checks_requires_operator`.
   - For the push and PR bases, it first runs one read-only observation through
     the kind's admitted `prepare` command. That observation is
     `millrace-plus-cicd-hosted-observe-request/v1`. It reads the repository ID,
     the rulesets and effective rules, the base at `P` and the delivery ref.
     For a PR it also looks up the exact head across all PR states.
   - The push basis requires the ref absent and the base at `P`.
   - The PR basis selects `mode: "create"` when no PR exists. It selects
     `mode: "reuse"` with the PR number when exactly one exact open
     same-repository PR exists and `reuse_open` is true. Otherwise it holds
     with `pull_request_reuse_unauthorized` or `pull_request_exists`.
   - The remote check basis pins the PR identity from the accepted PR segment
     and the retained wait policy.
3. `cicd status --candidate ID` returns `next_basis_ref` and `next_basis`.
   Approve it with the existing approval and permission records. They carry
   the single effect `{kind, target}` from `next_basis` and the same subject,
   digests and `authority_ref` as the commit approval. The approval's
   `evidence_refs` must include `next_basis_ref` and
   `next_basis.predecessor_ref`. For `remote_checks` they must also include
   `next_basis.wait_policy_ref`.
   - Another kind or target refuses with `action_permission_mismatch`.
   - Missing evidence refuses with `delivery_approval_basis_missing`.
   - Resuming without a decision stays held and runs no effect.
4. The approved effect runs `prepare`, then `execute`. The approval pins the
   intent and its predecessor in `prior_effect_refs`.

Hosted targets:

- `push`: `{repository,branch,head_sha,expected_remote_head}`, with
  `expected_remote_head: null`. Null asserts absence and maps to the zero old
  OID.
- `pull_request`:
  `{repository,base_ref,base_sha,head_ref,head_sha,title_sha256,body_sha256,mode,reuse_number}`.
- `remote_checks`: `{repository,head_sha,check_ids}`, with exactly one check
  ID.

#### What each hosted effect proves

The hosted peer runs in its own private directory. It mints a
repository-scoped installation token in memory and passes it to Git only
through its own askpass entry. It records and prints nothing secret.

Git and openssl run as children in the peer's own inherited process group,
so Core's owned-process closure proof covers them. A timed-out child is
killed and reported as a lost status. No sends or inspection start until
the earlier command group has a recorded closure.

Git always receives the admitted HTTPS origin, an explicit `GIT_DIR`, the
allowlisted environment, an empty credential helper, no redirects and the
admitted hooks path. `GIT_DIR` is the sealed read-only store for push and
`ls-remote`. For the hosted readback it is a distinct, empty scratch store
with no alternates. Both the fetch and subsequent object validation use that
scratch store as `GIT_DIR`. The peer requires it to be empty before the fetch
and to hold the received objects after it. It also requires the pinned
workflow blob in `C`, and an unchanged workflow directory between `C` and
`P`. Each run writes one result, one evidence record and one
hosted observation (`millrace-plus-cicd-hosted-observation/v1`). These are
the only declared outputs, and the sealed store must stay unchanged. History
re-derives each status from the retained observation. The fixed classifiers
are in `cicd_hosted_github`.

**Push.** The peer re-reads the repository identity, the controls, the base
at `P` and the absent ref immediately before sending. A drift refuses with no
send. It then records a possible send and pushes exactly `C:<delivery_ref>`,
with no force, using the saved command `hosted_git.push_args`.

The guard allows exactly one update line: local `C`, new `C`, the delivery
ref and an advertised zero old OID. Its receipt is bound to the exact execute
digest, effect ID, admitted origin, ref, new and old OIDs, and the saved
command. Any other receipt counts as no receipt.

| Observation | Result |
| --- | --- |
| A bound guard allow, a per-ref creation acknowledgment (`*` and `[new branch]`), the base still at `P`, and an exact hosted readback of `C` | `applied` |
| `[up to date]` with that exact hosted readback | `uncertain` with `push_up_to_date_unattributed`. A zero exit alone is not a creation acknowledgment |
| A bound guard refusal, or the receiver rejected the exact ref | `not_applied` with `push_ref_displaced` or `push_receiver_rejected`. These hold with no retry |
| A missing receipt, a lost status, a cleanup failure after launch, or an absent ref | `uncertain` with `push_response_unavailable`, then inspection. Absence and transport closure never prove non-application |

Inspection after a possible send never settles `applied`. GitHub activity
can corroborate the ref, but it cannot identify this send. The outcomes are:

- an exact hosted `C` with a fixed base is `push_observed_unattributed`;
- an inexact object is `push_object_mismatch`;
- an absent ref is `push_absent_after_possible_send`;
- another commit is `push_ref_displaced`;
- an unavailable read or moved base is `push_inspection_unavailable`.

All of these hold without another write.

**Pull request.** Create mode re-reads the delivery ref at `C`, the base at
`P` and the all-state head listing. It creates only when no PR exists, with
the admitted title and body, `draft: false` and
`maintainer_can_modify: false`. Only the received `201` acknowledgment can
attribute a creation. `applied` needs three things:

- the returned PR;
- an independent fresh GET of the same number;
- a single all-state listing.

All three must agree. They must be open, with the exact repository IDs, base
`P`, head `C`, refs, canonical URL, title and body digests, and the App
author.

A 422 response, a timeout or another lost reply leads to inspection.
Inspection never attributes a create, so a matching marker body, author and
time are observation only. A unique exact open PR whose fresh GET agrees is
`pull_request_observed_unattributed`. Otherwise the result is one of these:

- `pull_request_inspection_unavailable`;
- `pull_request_mismatch`;
- `pull_request_ambiguous`;
- `pull_request_absent_after_possible_send`.

The reuse choice at freeze time also needs the fresh GET to agree with the
single listed row. Reuse mode writes nothing. It re-reads and re-lists the
approved PR, then returns `applied` with `pull_request_reused`.

**Remote check.** This effect is read-only. Each observation re-reads the
delivery ref at `C`, the base at `P`, the same open PR and the pinned workflow
digest in `C`. It then lists check runs on `C` by name. The outcomes are:

- `applied`: one completed `success` check run from the trusted App, with
  positive check, suite, run and job IDs. The selected Actions attempt must be
  a `push` run of the pinned workflow on the delivery branch. Exactly one job
  of that attempt must match the check's job ID, attempt, head `C`, name and
  check run. That job's log must have a 64-hex digest and contain exactly one
  `verified_checkout=<C>` line. Other jobs in the attempt are allowed.
- `pending`: `remote_check_missing` or `remote_check_running`.
- `uncertain`: `remote_check_failed`, `remote_check_stale`,
  `remote_check_ambiguous`, `remote_check_unavailable` or
  `remote_check_timeout`.

A check result never maps to `not_applied` or to an execute retry.

#### Waits, holds and receipts

A pending check routes to `wait_effect`. Each pending result records one
`millrace-plus-cicd-effect-wait/v1` with these fields:
`delivery_id,effect_id,kind,pending_result_ref,policy_ref,due_at,deadline_at`.
The deadline is fixed by the first accepted check observation plus the
observation window, and it is kept across restarts. The node sleeps in
control-interval slices. It returns early for a Core pause, cancellation or
queued control. When the next cadence is due, it permits only read-only
inspection of that effect. The hosted peer uses the fixed deadline for its
reads. The result qualifies only if the runner records completion before
that deadline. Expiry records an `expired` wait record and holds.
A selected check that is held for re-inspection when its window closes takes
the same terminal path on the next resume: an `expired` record and a `held`
receipt. It never fails as a generic node error.

If authenticated evidence proves push or PR execution refused before any
send, the delivery holds for the operator. After process closure,
`close` or `cancel` settles with `unresolved_effect: false` when there is
no other fence. The home may then admit another delivery.

These outcomes end the graph with a terminal held receipt:

- A failed check (`remote_check_failed`) or an expired wait ends with status
  `held`. The receipt pins the result or expiry record and the observed
  conclusion. The hold stays durable in `H` and blocks new delivery admission.
- An exact observed target with unknown attribution
  (`push_observed_unattributed`, `push_up_to_date_unattributed` or
  `pull_request_observed_unattributed`) allows only a `close` decision. It
  then records `closed` with `unresolved_effect: true` and that `fence`.
- An undeclared write or store change during a pre-approval observation
  records a durable fence in `fence_ref`. It holds, and no later observation
  or send runs. Closure records `unresolved_effect: true`.
- Any other possible send refuses `close` or `cancel` with `effect_unresolved`
  until inspection resolves it. A read-only check may always be closed.

Hosted success is the `hosted_delivered` receipt. It needs the exact branch at
`C`, the open PR, the selected check passing on `C`, and complete effect
evidence. The receipt's `hosted` facts record the following:

- the repository and actor;
- each effect's result and observation refs;
- the PR ID, number, URL and mode;
- the check run, its Actions run and job, and the log digest;
- the wait records.

A new run after any receipt does nothing further. Hosted steps never reopen
either workarea, so F1 may use them after the local commit window.

### Follow a local commit with a guarded push

The standalone `local_git` route can push one approved commit to an existing
branch on a qualified, owned bare Git receiver. The qualification covers the
receiver entry point, guard and Git toolchain for that route.

Append the push selector after the local commit selector in
`external_policy.effects`. Use the full receiver branch ref.

```json
{"kind":"push","target":{"remote":"owned-receiver","branch":"refs/heads/delivery"}}
```

Add `external_policy.adapters.push` and the `local-push` command before
`prepare`. Use the same command contract as `local-git`.

```json
{
  "prepare": "local-push",
  "execute": "local-push",
  "inspect": "local-push",
  "capabilities": [
    {"id":"expected_ref_cas","evidence_ref":{"path":"push-capability.json","sha256":"..."}},
    {"id":"exact_inspection","evidence_ref":{"path":"push-capability.json","sha256":"..."}}
  ]
}
```

```json
["/owned/venv/bin/python", "-I", "-m", "millrace_plus.cicd_git_push", "{request_file}", "{result_file}"]
```

Both capabilities reference the same `millrace-plus-cicd-local-push-capability/v1`
record. Set `qualification_sha256` to the digest of the route's qualification
evidence. Capture `remote` and the receiver's `path`, `device` and `inode`.
Capture `scripts` in the order entry point, guard and receiver code. Capture
`tools` in the order Git, receive-pack and the receiver's Python. Each entry
contains `path`, `resolved_path`, numeric `mode` and `sha256`. The receiver's
read-only `route.json` beside the bare repo pins those same route facts and the
actual `project/main` workspace's path, device and inode. The qualified entry
point is `receive-pack`, with sibling `hooks/pre-receive` and `receiver.py`.
The receiver uses the files ref store, branch reflogs and `receive.autogc=false`.
Keep background maintenance and other uncontrolled writers out of the receiver
while this workflow owns an intent.

Approve and resume the local commit first. After it applies, `status` exposes
the push `delivery_basis_ref` and a `checked_patch` report with
`push_requires_operator`. That report retains the local commit operations.
The push basis pins the exact `remote`, `branch`, `head_sha` and
`expected_remote_head`. The new OID is the accepted commit. The receiver must
still point to its parent when Plus freezes the push basis and branch reflog
prefix.

Create a new approval and permission for just that push target. Include the push
`delivery_basis_ref` in the approval's `evidence_refs`. Submit
`approve_delivery` with the new held report digest and state version. Resume the
graph to send the exact saved OID to the full branch ref. The push request's
`prior_effect_refs` pins the accepted local commit operation.

Inspect `delivery_refs` for both operation segments. Push evidence contains the
receiver tip, guard receipt when present, and the branch reflog prefix and
suffix. A lost response requires read-only inspection on public resume. An
unchanged prefix with the branch still at the old OID permits an identical
retry. An attributable update can settle as `published`. A subsequent branch
transition holds with `push_superseded` and preserves the observed current tip.
A complete record of movement without the approved update holds with
`push_ref_moved`. Close or cancel either hold through the existing controls.
An uncertain push remains inspectable and prevents closure and resend.

### Recover an interrupted local index update

The peer preserves `.git/index.lock` if it could have sent the ref commit
command. A hard kill can leave an empty or partly written index lock. A kill
after Git prepares the ref transaction can also leave `.git/HEAD.lock` and
`.git/refs/heads/<branch>.lock`. Inspection stays read-only and the workflow
holds while any of those locks remain.

1. Stop the workflow run through Core controls. Verify that its outer and
   nested writers have stopped and that every other Git writer is quiescent.
2. Read the saved `commit_plan_ref` for the held input. Verify the checkout,
   `.git` directory identity and config digest against `baseline.repository`.
   Verify the raw `.git/index` hash against `baseline.index_file_sha256`.
3. Verify `git symbolic-ref HEAD` names the approved branch. Read the tip
   with `git rev-parse HEAD`. Compare `.git/logs/HEAD` and the branch reflog
   under `.git/logs/refs/heads/` with the plan's `baseline.reflogs`. Each
   baseline entry gives the byte count and SHA-256 for that log, in that order.
4. If the tip matches `baseline.head` and both complete logs match, identify
   which of the three named locks are stale from this interrupted attempt.
   Use writer-specific evidence, such as observing that attempt create each
   lock. The index lock may be empty or partial. Move only verified stale locks
   into a new owned backup directory outside the checkout on the same
   filesystem. Preserve their paths relative to `.git` and their exact bytes.
5. If the tip matches `commit`, use `git rev-parse HEAD^ HEAD^{tree}` to verify
   the planned parent and tree. Verify each reflog has its exact baseline
   prefix and one appended entry from the parent to `commit`, with the
   plan's identity and UTC timestamp and message `millrace: approved CI repair`.
   Verify the stale `.git/index.lock` belongs to this attempt and its raw hash
   matches the plan's `index_file_sha256`. Back up the verified index lock and
   any verified stale ref locks from that attempt as in the previous step.
   Run `git read-tree <approved-commit>` in the authorized checkout to install
   the approved tree in the index while preserving the working tree. Use the
   commit OID from the plan and leave Git directory and index overrides unset.
6. Start a new run through public Core controls. The workflow inspects the same
   saved intent. Proven absence permits an identical retry. Proven application
   permits settlement without another execute.

Keep repository files and locks in place if writer closure, ownership or the
matching Git state remains uncertain. Move locks individually by verified path.
Each index or lock file used for recovery must be a regular file with a single
hard link.
